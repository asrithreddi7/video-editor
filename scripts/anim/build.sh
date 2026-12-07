#!/usr/bin/env bash
# build.sh — assemble the anim test: PNG frames -> 10s MP4 with synthesized
# audio (ambient pad + a "boing" on every landing, frame-synced).
# usage: build.sh <frames_dir> <out_mp4>
set -euo pipefail

FRAMES="${1:-/tmp/anim/frames}"
OUT="${2:-/tmp/anim/anim_test.mp4}"
WORK="$(dirname "$OUT")"
mkdir -p "$WORK"
FPS=24

# 1) video from frames + BLOOM (v2: replaces the Blender 5.0 compositor glow —
#    threshold bright pixels, blur, screen-blend back = sun/sky glow, version-proof)
ffmpeg -y -loglevel error -framerate "$FPS" -i "$FRAMES/f_%04d.png" \
  -filter_complex "[0:v]split=2[a][b];\
[b]lutyuv=y='if(gt(val,155),val,0)'[c];\
[c]gblur=sigma=20[d];\
[a][d]blend=all_mode=screen:all_opacity=0.5[v]" \
  -map "[v]" \
  -c:v libx264 -preset medium -crf 19 -pix_fmt yuv420p -movflags +faststart \
  "$WORK/video.mp4"

# 2) ambient pad — soft chord with slow movement, 10s, gentle fade
ffmpeg -y -loglevel error -f lavfi \
  -i "aevalsrc='0.045*sin(2*PI*196*t)*(1+0.35*sin(2*PI*0.4*t))+0.032*sin(2*PI*247*t)+0.026*sin(2*PI*294.02*t)*(1+0.3*sin(2*PI*0.27*t))':d=10:s=44100" \
  -af "afade=t=out:st=9.3:d=0.7" "$WORK/pad.wav"

# 3) one boing (pitch drops 400->~280 Hz over 0.6s, exponential decay)
ffmpeg -y -loglevel error -f lavfi \
  -i "aevalsrc='0.55*sin(2*PI*(400*t-110*t*t))*exp(-5*t)':d=0.6:s=44100" \
  "$WORK/boing.wav"

# 4) landings at frames 1,49,97,145,193,239 -> t = 0,2,4,6,8,9.917 s
ffmpeg -y -loglevel error \
  -i "$WORK/pad.wav" \
  -i "$WORK/boing.wav" -i "$WORK/boing.wav" -i "$WORK/boing.wav" \
  -i "$WORK/boing.wav" -i "$WORK/boing.wav" -i "$WORK/boing.wav" \
  -filter_complex "[1:a]adelay=1:all=1[b0];\
[2:a]adelay=2000:all=1[b1];\
[3:a]adelay=4000:all=1[b2];\
[4:a]adelay=6000:all=1[b3];\
[5:a]adelay=8000:all=1[b4];\
[6:a]adelay=9917:all=1[b5];\
[0:a][b0][b1][b2][b3][b4][b5]amix=inputs=7:normalize=0,\
afade=t=out:st=9.8:d=0.2[aout]" \
  -map "[aout]" -c:a pcm_s16le "$WORK/mix.wav"

# 5) mux (video 10.0s; -shortest trims the tail of the last boing)
ffmpeg -y -loglevel error -i "$WORK/video.mp4" -i "$WORK/mix.wav" \
  -c:v copy -c:a aac -b:a 160k -shortest -movflags +faststart "$OUT"

echo "built $OUT"
ffprobe -v error -show_entries format=duration,size \
  -of default=noprint_wrappers=1 "$OUT"
