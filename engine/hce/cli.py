"""``hce``: the command line for the Horizon Content Engine."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional

import typer
import yaml

from hce.config import load_settings

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Turn Horizon Worlds gameplay into scheduled social posts.")
style_app = typer.Typer(no_args_is_help=True, help="Show or import the editing style profile.")
app.add_typer(style_app, name="style")

_state: dict = {}


@app.callback()
def main(config: Optional[Path] = typer.Option(None, "--config", envvar="HCE_CONFIG_DIR", help="config folder"),
         data: Optional[Path] = typer.Option(None, "--data", envvar="HCE_DATA_DIR", help="data folder"),
         verbose: bool = typer.Option(False, "-v", "--verbose")) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    _state["config"], _state["data"] = config, data


def settings():
    if "settings" not in _state:
        _state["settings"] = load_settings(_state.get("config"), _state.get("data"))
    return _state["settings"]


def engine():
    if "engine" not in _state:
        from hce.pipeline import Engine

        _state["engine"] = Engine(settings())
    return _state["engine"]


def out(data) -> None:
    typer.echo(json.dumps(data, indent=2, default=str, ensure_ascii=False))


# ---------------------------------------------------------------------------- setup
@app.command()
def doctor() -> None:
    """Check every tool the engine uses and say what is missing."""
    from hce import motion

    s = settings()
    s.ensure_dirs()
    rows = []

    def check(name: str, ok: bool, detail: str) -> None:
        rows.append((name, ok, detail))

    ff = shutil.which(os.environ.get("FFMPEG", "ffmpeg"))
    check("ffmpeg", bool(ff), ff or "install FFmpeg (apt install ffmpeg)")
    try:
        import faster_whisper  # noqa: F401

        check("faster-whisper", True, f"model {s.whisper_model} on {s.whisper_device}" if s.transcribe else "off")
    except ImportError:
        check("faster-whisper", not s.transcribe, "pip install faster-whisper (captions are skipped without it)")
    hf = motion.hyperframes_available(s)
    check("hyperframes", hf or s.motion_graphics == "ffmpeg",
          "animated end cards" if hf else "not found: FFmpeg end cards are used (npm i -g hyperframes, Node 22+)")
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401

        chrome = s.chromium_path or "playwright default"
        check("playwright", True, f"world captures and Mixpost login ({chrome})")
    except ImportError:
        check("playwright", False, "pip install playwright && playwright install chromium")
    try:
        import instaloader  # noqa: F401

        check("instaloader", True, f"account {s.instagram.username or '(set instagram.username)'}, "
                                   f"{len(s.instagram.peers)} peer account(s)")
    except ImportError:
        check("instaloader", False, "pip install instaloader (Instagram analytics are skipped without it)")
    if s.use_claude:
        has_key = bool(os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")
                       or Path.home().joinpath(".config", "anthropic").exists())
        check("claude", has_key, f"{s.claude_model} writes copy" if has_key else
              "no credentials found: run `ant auth login` or set ANTHROPIC_API_KEY (templates are used until then)")
    else:
        check("claude", True, "off: template copy")
    if s.publisher == "postiz":
        check("postiz", bool(s.postiz_api_key), s.postiz_api_base if s.postiz_api_key else "set POSTIZ_API_KEY")
    elif s.publisher == "mixpost":
        check("mixpost", bool(s.mixpost_email and s.mixpost_password),
              s.mixpost_url if s.mixpost_email else "set MIXPOST_EMAIL and MIXPOST_PASSWORD")
    else:
        check("publisher", True, "none: renders wait in the ledger for manual upload")
    placeholder = [g.id for g in s.games.values()
                   if g.world_url and ("example" in g.world_url or "000000000" in g.world_url)]
    missing = [g.id for g in s.games.values() if not g.world_url]
    untagged = [g.id for g in s.games.values() if not g.tagline]

    def _ids(ids: list[str]) -> str:
        return ", ".join(ids[:6]) + (f" and {len(ids) - 6} more" if len(ids) > 6 else "")

    detail = f"{len(s.games)} game(s)"
    if placeholder:
        detail += f"; replace the example world_url for {_ids(placeholder)}"
    if missing:
        detail += f"; no world_url yet for {_ids(missing)}"
    if untagged:
        detail += f"; no tagline for {_ids(untagged)}"
    held = [g.id for g in s.games.values() if g.status == "unpublished"]
    if held:
        detail += f"; unpublished, footage held: {_ids(held)}"
    check("games", bool(s.games) and not placeholder and not missing, detail)
    for name, ok, detail in rows:
        typer.echo(f"{'ok ' if ok else '-- '} {name:15} {detail}")
    typer.echo(f"\ndata: {s.data_dir}   inbox: {s.inbox_dir}   publish: {s.publisher}/{s.publish_mode}"
               f"   approval: {'on' if s.approval_required else 'off'}")
    s.inbox_dir.joinpath("README.txt").write_text(
        "Drop gameplay here as <game_id>/<file>.mp4 or <game_id>/<pillar>/<file>.mp4.\n"
        "Finished films from the agent studio go in <game_id>/hero/.\n"
        f"Games: {', '.join(s.games)}\nPillars: {', '.join(s.calendar.pillars)}\n", encoding="utf-8")
    for gid in s.games:
        (s.inbox_dir / gid).mkdir(exist_ok=True)


# ---------------------------------------------------------------------------- footage
@app.command()
def process(path: Path = typer.Argument(..., exists=True, dir_okay=False), game: str = typer.Option(..., "-g"),
            pillar: Optional[str] = typer.Option(None, "-p"),
            platform: Optional[List[str]] = typer.Option(None, "--platform"),
            clips: Optional[int] = typer.Option(None), force: bool = False) -> None:
    """Cut, caption, write copy for and schedule one recording."""
    out(engine().ingest(path, game, pillar, platform or None, clips, force))


@app.command("scan-inbox")
def scan_inbox(quiet: float = typer.Option(20, help="skip files changed in the last N seconds")) -> None:
    """Process everything waiting in data/inbox/<game>/."""
    out(engine().scan_inbox(quiet))


@app.command()
def highlights(path: Path = typer.Argument(..., exists=True, dir_okay=False), game: Optional[str] = None,
               count: int = 3) -> None:
    """Show which moments the detector would cut, without rendering."""
    from hce.highlights import detect
    from hce.media import probe
    from hce.media import fingerprint as fp
    from hce.transcribe import load_or_transcribe

    s = settings()
    info = probe(path)
    transcript = load_or_transcribe(path, s.data_dir / "transcripts" / f"{fp(path)}.json", s)
    keywords = s.game(game).keywords if game else []
    found = detect(path, info.duration, transcript, keywords, count, s.calendar.pillars["highlight"].clip_seconds
                   if "highlight" in s.calendar.pillars else (12, 28), s.style.target_clip_seconds)
    out([{"start": round(h.start, 2), "end": round(h.end, 2), "peak": round(h.peak, 2), "score": round(h.score, 2),
          "reasons": h.reasons, "text": h.text} for h in found])


# ---------------------------------------------------------------------------- posts
@app.command()
def posts(status: Optional[str] = typer.Option(None, "-s"), limit: int = 50) -> None:
    """List posts (pending_approval, scheduled, failed...)."""
    e = engine()
    for p in e.ledger.posts(status, limit):
        v = e.post_view(p["id"])
        typer.echo(f"#{v['id']:<4} {v['status']:16} {v['platform']:10} {v['game_id']:12} "
                   f"{(v['scheduled_at'] or '')[:16]:16}  {(v['hook'] or v['caption'] or '')[:50]}")


@app.command()
def show(post_id: int) -> None:
    """Everything about one post, including its review link."""
    out(engine().post_view(post_id))


@app.command()
def approve(post_ids: List[int]) -> None:
    """Approve posts and send them to the publisher."""
    for pid in post_ids:
        v = engine().approve(pid)
        typer.echo(f"#{pid}: {v['status']}" + (f" ({v['error']})" if v.get("error") else ""))


@app.command()
def reject(post_ids: List[int]) -> None:
    """Reject posts (they are never published)."""
    for pid in post_ids:
        typer.echo(f"#{pid}: {engine().reject(pid)['status']}")


@app.command()
def channels() -> None:
    """Channels the publisher can post to (copy ids into engine.yaml if names do not match)."""
    out(engine().publisher.list_channels())


# ---------------------------------------------------------------------------- worlds & analytics
@app.command("capture-world")
def capture_world(game: Optional[List[str]] = typer.Option(None, "-g")) -> None:
    """Screenshot each world page, save its key art and record visible stats."""
    out(engine().capture_worlds(game or None))


@app.command()
def record(url: str, out_path: Path = typer.Option(..., "-o"), seconds: float = 15,
           width: int = 1280, height: int = 720) -> None:
    """Record a web page (trailer page, store page) to MP4 with Playwright."""
    from hce.capture import record_page

    typer.echo(record_page(settings(), url, seconds, out_path, width, height))


@app.command("ig-sync")
def ig_sync(account: Optional[List[str]] = typer.Option(None, "-a")) -> None:
    """Pull engagement for your Instagram and peer accounts with instaloader."""
    from hce.analytics.instagram import sync

    out(sync(settings(), engine().ledger, account or None))


@app.command()
def report(markdown: bool = typer.Option(True, "--markdown/--json")) -> None:
    """Weekly report: best hours, hashtags, pillars, top posts, world trends."""
    from hce.analytics.insights import weekly_report

    data = weekly_report(settings(), engine().ledger)
    typer.echo(data["markdown"] if markdown else json.dumps(data, indent=2, default=str))


# ---------------------------------------------------------------------------- agent studio
@app.command()
def kit(kind: str = typer.Argument(..., help="video-use | openmontage | shotcraft | hyperframes | reav"),
        game: str = typer.Option(..., "-g"), goal: Optional[str] = None,
        source: Optional[List[Path]] = typer.Option(None, "-s", help="footage (video-use, openmontage)"),
        preset: str = "vertical",
        pipeline: Optional[str] = typer.Option(None, help="openmontage: trailer|hybrid|clips|animation|demo"),
        reference: Optional[List[str]] = typer.Option(None, "-r", help="reference video (openmontage, reav)"),
        url: Optional[List[str]] = typer.Option(None, help="extra pages to capture (shotcraft)"),
        seconds: Optional[float] = None) -> None:
    """Prepare a production kit and print the prompt to paste into Claude Code."""
    from hce.kits import make_kit

    opts: dict = {}
    if kind == "openmontage":
        opts = {"pipeline": pipeline, "reference": reference[0] if reference else None}
        if seconds:
            opts["seconds"] = seconds
    elif kind == "video-use" and seconds:
        opts["target_seconds"] = seconds
    elif kind == "shotcraft":
        opts["urls"] = url or []
    elif kind == "hyperframes" and seconds:
        opts["seconds"] = seconds
    elif kind == "reav":
        opts["references"] = reference or []
    result = make_kit(settings(), engine().ledger, kind, game, goal, source or [], preset, **opts)
    typer.echo(f"Kit ready: {result['dir']}\n")
    for n in result["notes"]:
        typer.echo(f"note: {n}")
    typer.echo("\nOpen that folder in Claude Code and paste:\n")
    typer.echo(result["prompt"])


@style_app.command("show")
def style_show() -> None:
    typer.echo(yaml.safe_dump(settings().style.model_dump(), sort_keys=False))


@style_app.command("import")
def style_import(path: Path = typer.Argument(..., exists=True, dir_okay=False)) -> None:
    """Validate a style file (e.g. from the reav kit) and make it the active style."""
    from hce.kits import import_style

    style, target = import_style(settings(), path)
    typer.echo(f"Wrote {target} (previous version backed up next to it):\n")
    typer.echo(yaml.safe_dump(style.model_dump(), sort_keys=False))


# ---------------------------------------------------------------------------- server
@app.command()
def serve(host: str = "0.0.0.0", port: int = 8787) -> None:
    """Run the HTTP API that n8n and the review pages use."""
    import uvicorn

    from hce.api import create_app

    uvicorn.run(create_app(settings(), engine()), host=host, port=port)


@app.command(hidden=True)
def version() -> None:
    from hce import __version__

    typer.echo(__version__)
    if shutil.which("ffmpeg"):
        typer.echo(subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True).stdout.splitlines()[0])


if __name__ == "__main__":
    app()
