#!/usr/bin/env bash
# Synthetic 40 s "gameplay" recording for trying the engine without real footage:
# a moving test pattern with two action bursts (loud audio + strobing) at ~12 s and ~28 s.
set -euo pipefail
out="${1:-demo_gameplay.mp4}"
ffmpeg -y -v error \
  -f lavfi -i "testsrc2=size=1280x720:rate=30:duration=40" \
  -f lavfi -i "aevalsrc='0.04*sin(2*PI*220*t)+(between(t,11,13.5)+between(t,27,29.5))*0.7*sin(2*PI*660*t)*sin(2*PI*3*t)':s=48000:d=40" \
  -filter_complex "[0:v]negate=enable='(between(t,11,13.5)+between(t,27,29.5))*lt(mod(t,0.4),0.2)'[v]" \
  -map "[v]" -map 1:a -ac 2 -c:v libx264 -preset veryfast -crf 23 -pix_fmt yuv420p -c:a aac -shortest "$out"
echo "wrote $out"
