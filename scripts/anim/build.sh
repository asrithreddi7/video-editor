#!/usr/bin/env bash
# build.sh — assemble the anim test: PNG frames -> 10s MP4 with real SFX.
#
# Audio stack (v4 — replaces the v2 synth pad + "boings" nobody liked):
#   bed   : Commons PD "Gentle breeze and birds singing" — continuous ambience
#   open  : soft cinematic sub-boom (synth, 60->18 Hz) at t=0
#   accent: Koshi wind chime (CC0) shimmer at ~4.3s
#   all   : mixed flat (normalize=0), gentle fades, -14 LUFS-ish headroom
#
# usage: build.sh <frames_dir> <out_mp4> [sfx_dir]
set -euo pipefail

FRAMES="${1:-/tmp/anim/frames}"
OUT="${2:-/tmp/anim/anim_test.mp4}"
SFX="${3:-$(dirname "$0")/assets/sfx}"
WORK="$(dirname "$OUT")"
mkdir -p "$WORK"
FPS=24
DUR=10

# 1) video from frames + BLOOM (replaces the Blender 5.0 compositor glow —
#    threshold bright pixels, blur, screen-blend back = sun/sky glow)
ffmpeg -y -loglevel error -framerate "$FPS" -i "$FRAMES/f_%04d.png" \
  -filter_complex "[0:v]split=2[a][b];\
[b]lutyuv=y='if(gt(val,155),val,0)'[c];\
[c]gblur=sigma=20[d];\
[a][d]blend=all_mode=screen:all_opacity=0.5[v]" \
  -map "[v]" \
  -c:v libx264 -preset medium -crf 19 -pix_fmt yuv420p -movflags +faststart \
  "$WORK/video.mp4"

# 2) ambience bed: loop the birds/breeze to the full 10s, soft fades, +3 dB
ffmpeg -y -loglevel error -stream_loop -1 -i "$SFX/ambience_birds.ogg" \
  -t "$DUR" \
  -af "volume=3dB,afade=t=in:d=0.8,afade=t=out:st=9.0:d=1.0" \
  -c:a pcm_s16le "$WORK/amb.wav"

# 3) cinematic sub-boom at t=0 (frequency drops 60->~18 Hz, exp decay)
ffmpeg -y -loglevel error -f lavfi \
  -i "aevalsrc='0.4*sin(2*PI*(60*t-14*t*t))*exp(-3.0*t)':d=1.5:s=44100" \
  -c:a pcm_s16le "$WORK/boom.wav"

# 4) wind-chime accent from a verified non-silent window (2.5-6.5s of source)
ffmpeg -y -loglevel error -ss 2.5 -t 4 -i "$SFX/chimes_koshi.ogg" \
  -af "volume=-4dB,afade=t=in:d=0.5,afade=t=out:st=3.0:d=1.0" \
  -c:a pcm_s16le "$WORK/chime.wav"

# 5) mix: bed + boom@0 + chime@4.3s, flat (no auto-normalize), final fade
ffmpeg -y -loglevel error \
  -i "$WORK/amb.wav" -i "$WORK/boom.wav" -i "$WORK/chime.wav" \
  -filter_complex "[1:a]adelay=1:all=1[b];\
[2:a]adelay=4300:all=1[c];\
[0:a][b][c]amix=inputs=3:normalize=0,\
alimiter=limit=0.95,\
afade=t=out:st=9.6:d=0.4[aout]" \
  -map "[aout]" -c:a pcm_s16le "$WORK/mix.wav"

# 6) mux (video 10.0s; -shortest trims the audio tail)
ffmpeg -y -loglevel error -i "$WORK/video.mp4" -i "$WORK/mix.wav" \
  -c:v copy -c:a aac -b:a 160k -shortest -movflags +faststart "$OUT"

echo "built $OUT"
ffprobe -v error -show_entries format=duration,size \
  -of default=noprint_wrappers=1 "$OUT"
