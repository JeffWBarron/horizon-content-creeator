"""Configuration.

Three YAML files live in the config directory (``HCE_CONFIG_DIR``, default ``./config``):

* ``engine.yaml``   - paths, brand, render presets, platforms, publisher choice
* ``games.yaml``    - the Horizon Studio game catalog
* ``calendar.yaml`` - content pillars and posting slots

Secrets never live in YAML; they come from the environment (see ``.env.example``).
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal, Optional

import yaml
from pydantic import BaseModel, Field

SHORT_FORM_PLATFORMS = ("tiktok", "instagram", "youtube", "facebook", "x", "threads")


class Brand(BaseModel):
    studio_name: str = "Horizon Studio"
    handle: str = "@horizonstudio"
    primary_color: str = "#4C1D95"
    accent_color: str = "#FACC15"
    text_color: str = "#FFFFFF"
    font: str = "DejaVu Sans"
    fonts_dir: Optional[str] = None
    logo: Optional[str] = None
    voice: str = (
        "Energetic, playful and confident. Talks like a gamer, not a brand. "
        "Short sentences, one emoji at most per line, never cringe, never clickbait lies."
    )
    default_cta: str = "Play free in Meta Horizon Worlds"
    studio_hashtags: list[str] = Field(default_factory=lambda: ["#MetaHorizon", "#HorizonWorlds"])


class Game(BaseModel):
    id: str
    name: str
    short_name: Optional[str] = None   # for on-screen hooks when the full name is long
    world_url: Optional[str] = None
    tagline: str = ""
    genre: str = ""
    status: Literal["live", "beta", "coming_soon", "unpublished"] = "live"  # unpublished: footage is held
    priority: int = 1
    hooks: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    hashtags: list[str] = Field(default_factory=list)
    key_art: Optional[str] = None
    cta: Optional[str] = None


class RenderPreset(BaseModel):
    width: int
    height: int
    fps: int = 30
    reframe: Literal["blurpad", "crop", "fit"] = "blurpad"


class PlatformConfig(BaseModel):
    enabled: bool = True
    preset: str = "vertical"
    max_seconds: float = 60
    caption_max_chars: int = 2200
    max_hashtags: int = 5
    title_max_chars: int = 0
    postiz_integration_id: Optional[str] = None
    mixpost_account_id: Optional[int] = None
    settings: dict = Field(default_factory=dict)


class Pillar(BaseModel):
    description: str = ""
    weight: int = 1
    platforms: list[str] = Field(default_factory=lambda: ["tiktok", "instagram", "youtube"])
    clip_seconds: tuple[float, float] = (12.0, 28.0)
    cold_open: bool = False


class Calendar(BaseModel):
    timezone: str = "America/New_York"
    min_gap_hours: float = 3.0
    horizon_days: int = 14
    learn_from_analytics: bool = True
    slots: dict[str, list[str]] = Field(default_factory=dict)
    pillars: dict[str, Pillar] = Field(default_factory=lambda: {"highlight": Pillar()})


class StyleProfile(BaseModel):
    """Measurable editing rules applied to every automated render.

    Lives in config/style.yaml. The reav kit asks the agent to rewrite this file from a teardown of
    your best-performing posts, so the renderer copies what already works for your audience.
    """

    hook_seconds: float = Field(3.0, ge=0, le=8)
    cold_open_seconds: float = Field(1.2, ge=0, le=4)
    end_card_seconds: float = Field(2.5, ge=0, le=8)
    caption_words_per_chunk: int = Field(3, ge=1, le=8)
    caption_uppercase: bool = True
    caption_position: float = Field(0.70, ge=0.2, le=0.92)
    target_clip_seconds: Optional[float] = Field(None, ge=5, le=90)
    loudness_lufs: float = Field(-14.0, ge=-30, le=-6)
    source: str = "defaults"
    notes: str = ""


class InstagramConfig(BaseModel):
    username: Optional[str] = None
    session_file: Optional[str] = None
    peers: list[str] = Field(default_factory=list)
    max_posts: int = 30
    request_delay_seconds: float = 2.0


class Settings(BaseModel):
    config_dir: Path
    data_dir: Path
    inbox_dir: Path
    output_dir: Path
    db_path: Path

    transcribe: bool = True
    whisper_model: str = "small"
    whisper_device: str = "auto"
    whisper_compute_type: str = "default"
    language: Optional[str] = None

    clips_per_video: int = 3
    x264_preset: str = "medium"
    motion_graphics: Literal["auto", "hyperframes", "ffmpeg"] = "auto"
    hyperframes_cmd: str = "npx --yes hyperframes"

    publisher: Literal["postiz", "mixpost", "none"] = "postiz"
    publish_mode: Literal["draft", "schedule", "now"] = "draft"
    approval_required: bool = True
    public_base_url: Optional[str] = None

    claude_model: str = "claude-opus-5-5"
    claude_effort: Literal["low", "medium", "high", "xhigh", "max"] = "medium"
    use_claude: bool = True

    postiz_api_base: str = "http://localhost:4007/api/public/v1"
    mixpost_url: str = "http://localhost:9000"
    mixpost_login_path: str = "/mixpost/login"
    chromium_path: Optional[str] = None

    brand: Brand = Field(default_factory=Brand)
    presets: dict[str, RenderPreset] = Field(
        default_factory=lambda: {
            "vertical": RenderPreset(width=1080, height=1920),
            "square": RenderPreset(width=1080, height=1080),
            "landscape": RenderPreset(width=1920, height=1080, reframe="fit"),
        }
    )
    platforms: dict[str, PlatformConfig] = Field(default_factory=dict)
    games: dict[str, Game] = Field(default_factory=dict)
    calendar: Calendar = Field(default_factory=Calendar)
    style: StyleProfile = Field(default_factory=StyleProfile)
    instagram: InstagramConfig = Field(default_factory=InstagramConfig)

    # secrets (environment only)
    postiz_api_key: Optional[str] = None
    mixpost_email: Optional[str] = None
    mixpost_password: Optional[str] = None
    api_token: Optional[str] = None

    def game(self, game_id: str) -> Game:
        try:
            return self.games[game_id]
        except KeyError:
            known = ", ".join(sorted(self.games)) or "(none configured)"
            raise KeyError(f"unknown game '{game_id}'. Known games: {known}") from None

    def platform(self, name: str) -> PlatformConfig:
        return self.platforms.get(name) or PlatformConfig()

    def enabled_platforms(self) -> list[str]:
        return [name for name, cfg in self.platforms.items() if cfg.enabled]

    def ensure_dirs(self) -> None:
        for path in (self.data_dir, self.inbox_dir, self.output_dir, self.db_path.parent):
            path.mkdir(parents=True, exist_ok=True)


def _read_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def _env(name: str) -> Optional[str]:
    value = os.environ.get(name)
    return value if value not in (None, "") else None


ENV_OVERRIDES = {
    "HCE_PUBLISHER": "publisher",
    "HCE_PUBLISH_MODE": "publish_mode",
    "HCE_APPROVAL_REQUIRED": "approval_required",
    "HCE_TRANSCRIBE": "transcribe",
    "HCE_WHISPER_MODEL": "whisper_model",
    "HCE_WHISPER_DEVICE": "whisper_device",
    "HCE_USE_CLAUDE": "use_claude",
    "HCE_CLAUDE_MODEL": "claude_model",
    "HCE_PUBLIC_BASE_URL": "public_base_url",
    "HCE_CHROMIUM_PATH": "chromium_path",
    "POSTIZ_API_BASE": "postiz_api_base",
    "MIXPOST_URL": "mixpost_url",
    "MIXPOST_LOGIN_PATH": "mixpost_login_path",
    "HCE_MOTION_GRAPHICS": "motion_graphics",
    "HYPERFRAMES_CMD": "hyperframes_cmd",
}

SECRET_ENV = {
    "POSTIZ_API_KEY": "postiz_api_key",
    "MIXPOST_EMAIL": "mixpost_email",
    "MIXPOST_PASSWORD": "mixpost_password",
    "HCE_API_TOKEN": "api_token",
}


def load_settings(config_dir: Optional[Path | str] = None, data_dir: Optional[Path | str] = None) -> Settings:
    config_dir = Path(config_dir or _env("HCE_CONFIG_DIR") or "config").resolve()
    engine = _read_yaml(config_dir / "engine.yaml")
    games_raw = _read_yaml(config_dir / "games.yaml").get("games", [])
    calendar_raw = _read_yaml(config_dir / "calendar.yaml")
    style_raw = _read_yaml(config_dir / "style.yaml")
    # legacy keys that now live in the style profile
    for key in ("hook_seconds", "end_card_seconds"):
        if key in engine:
            style_raw.setdefault(key, engine.pop(key))

    from_file = engine.pop("data_dir", None)
    if data_dir or _env("HCE_DATA_DIR"):
        data_dir = Path(data_dir or _env("HCE_DATA_DIR")).resolve()
    else:  # relative paths in engine.yaml are relative to the project folder, not the shell's cwd
        data_dir = Path(from_file or "data")
        data_dir = (data_dir if data_dir.is_absolute() else config_dir.parent / data_dir).resolve()
    paths = {
        "config_dir": config_dir,
        "data_dir": data_dir,
        "inbox_dir": Path(engine.pop("inbox_dir", None) or data_dir / "inbox"),
        "output_dir": Path(engine.pop("output_dir", None) or data_dir / "output"),
        "db_path": Path(engine.pop("db_path", None) or data_dir / "hce.sqlite3"),
    }
    for env_name, key in ENV_OVERRIDES.items():
        value = _env(env_name)
        if value is not None:
            engine[key] = value
    for env_name, key in SECRET_ENV.items():
        engine[key] = _env(env_name)
    if _env("INSTAGRAM_USERNAME"):
        engine.setdefault("instagram", {})["username"] = _env("INSTAGRAM_USERNAME")

    games = {g["id"]: Game(**g) for g in games_raw}
    settings = Settings(
        **paths, **engine, games=games, calendar=Calendar(**calendar_raw), style=StyleProfile(**style_raw)
    )
    return settings


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    settings = load_settings()
    settings.ensure_dirs()
    return settings
