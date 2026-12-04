#!/usr/bin/env bash
# local_api.sh — build (once; cached) and start Telegram's LOCAL Bot API server.
#
# Why: the cloud Bot API caps downloads at 20 MB. In local mode there is
# NO download limit and uploads go up to 2000 MB — that is what lets big
# videos travel in and out. The server proxies to Telegram from this runner.
#
# Required env: TG_API_ID, TG_API_HASH  (from https://my.telegram.org)
# Optional env: TGAPI_PORT (8081), TGAPI_BIN, TGAPI_STORAGE
set -euo pipefail

BIN="${TGAPI_BIN:-$HOME/tgapi-bin/telegram-bot-api}"
PORT="${TGAPI_PORT:-8081}"
STORAGE="${TGAPI_STORAGE:-$HOME/tgapi-storage}"

if [ ! -x "$BIN" ]; then
  echo "::group::build telegram-bot-api (first run / cache miss)"
  NPY="$(command -v python3 || echo python)"
  "$NPY" scripts/tgnotify.py \
    "⚙️ First-time build of the 2 GB file server — you'll get % updates here (~10-25 min)."
  sudo apt-get update -qq
  sudo apt-get install -y -qq gperf zlib1g-dev libssl-dev
  git clone --recursive --depth 1 https://github.com/tdlib/telegram-bot-api.git /tmp/tgapi
  cmake -S /tmp/tgapi -B /tmp/tgapi/build -DCMAKE_BUILD_TYPE=Release
  # stream cmake's [ NN%] lines to Telegram (every 10% + ETA) while logging
  set +e
  cmake --build /tmp/tgapi/build -j"$(nproc)" --target telegram-bot-api 2>&1 \
    | tee /tmp/tgapi-build.log \
    | "$NPY" scripts/tgnotify.py --cmake-progress
  BUILD_RC=${PIPESTATUS[0]}
  set -e
  if [ "$BUILD_RC" -ne 0 ]; then
    echo "::error::telegram-bot-api build failed (rc=$BUILD_RC)"
    "$NPY" scripts/tgnotify.py \
      "❌ Server build FAILED (rc=$BUILD_RC). Last output:
$(tail -c 900 /tmp/tgapi-build.log)"
    exit "$BUILD_RC"
  fi
  mkdir -p "$(dirname "$BIN")"
  cp /tmp/tgapi/build/telegram-bot-api "$BIN"
  echo "::endgroup::"
fi

mkdir -p "$STORAGE"
# NOTE: current telegram-bot-api uses `--dir` for the working/storage dir
# (--storage-dir was removed upstream — passing it prints help and exits 1).
"$BIN" --api-id="$TG_API_ID" --api-hash="$TG_API_HASH" --local \
  --dir="$STORAGE" --http-port="$PORT" \
  > "$HOME/tgapi-server.log" 2>&1 &
SERVER_PID=$!

# fail fast: if the process dies (bad flag / bad credentials) don't wait 30s
for _ in $(seq 1 30); do
  kill -0 "$SERVER_PID" 2>/dev/null || break
  code=$(curl -s -o /dev/null -w "%{http_code}" "http://127.0.0.1:$PORT/" || true)
  if [ -n "$code" ] && [ "$code" != "000" ]; then
    echo "local Bot API server ready on :$PORT (unlimited file downloads)"
    # HTTP being up isn't enough — the proxy must answer real bot calls
    ME=$(curl -s "http://127.0.0.1:$PORT/bot$TG_TOKEN/getMe" 2>/dev/null \
         | python3 -c 'import json,sys; print(json.load(sys.stdin).get("ok"))' \
         2>/dev/null || echo "unreachable")
    if [ "$ME" != "True" ]; then
      echo "::warning::local getMe failed ($ME) — file transfers may fail"
      python3 scripts/tgnotify.py "⚠️ local file server answers HTTP but getMe failed ($ME) — file transfers may fail"
    fi
    exit 0
  fi
  sleep 1
done

echo "::error::local Bot API server did not come up"
echo "--- server process alive: $(kill -0 "$SERVER_PID" 2>/dev/null && echo yes || echo NO) ---"
cat "$HOME/tgapi-server.log" || true
python3 scripts/tgnotify.py \
  "❌ Local file server failed to start (bad credentials or port).
$(tail -c 900 "$HOME/tgapi-server.log" 2>/dev/null)"
exit 1
