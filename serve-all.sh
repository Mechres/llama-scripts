#!/usr/bin/env bash
# Starts the router and the proxy together, in the right order (proxy depends
# on the router being reachable first), and stops both together on Ctrl+C.
# Run this instead of serve-router.sh + serve-proxy.sh separately.
#
# If either is already running, it's left alone (not restarted) and this
# script won't stop it on exit either - only what it started itself.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
ROUTER_PORT=8089
PROXY_PORT=8090
WHISPER_PORT=8095
API_KEY="sk-local"

is_up() {
    curl -s -o /dev/null -m 2 -w "%{http_code}" -H "Authorization: Bearer $API_KEY" \
        "http://127.0.0.1:$1/v1/models" 2>/dev/null | grep -q "^200$"
}

# whisper-server has no auth and no /v1/models - a bare GET / (its upload page) is enough
# to confirm it's accepting connections.
is_up_plain() {
    curl -s -o /dev/null -m 2 -w "%{http_code}" "http://127.0.0.1:$1/" 2>/dev/null | grep -q "^200$"
}

wait_up() {
    local check="$1" port="$2" tries="$3"
    for _ in $(seq 1 "$tries"); do
        "$check" "$port" && return 0
        sleep 1
    done
    return 1
}

ROUTER_PID=""
PROXY_PID=""
WHISPER_PID=""
WATCHDOG_PID=""
cleanup() {
    echo
    echo "Durduruluyor..."
    [[ -n "$WATCHDOG_PID" ]] && kill "$WATCHDOG_PID" 2>/dev/null || true
    [[ -n "$PROXY_PID" ]] && kill "$PROXY_PID" 2>/dev/null || true
    [[ -n "$WHISPER_PID" ]] && kill "$WHISPER_PID" 2>/dev/null || true
    [[ -n "$ROUTER_PID" ]] && kill "$ROUTER_PID" 2>/dev/null || true
    wait 2>/dev/null || true
}
trap cleanup EXIT INT TERM

if is_up "$ROUTER_PORT"; then
    echo "Router zaten calisiyor (port $ROUTER_PORT) - dokunulmuyor."
else
    echo "Router baslatiliyor (port $ROUTER_PORT)..."
    "$DIR/serve-router.sh" &
    ROUTER_PID=$!
    if ! wait_up is_up "$ROUTER_PORT" 30; then
        echo "HATA: Router 30 saniyede ayaga kalkmadi." >&2
        exit 1
    fi
    echo "Router hazir."
fi

if is_up_plain "$WHISPER_PORT"; then
    echo "Whisper zaten calisiyor (port $WHISPER_PORT) - dokunulmuyor."
else
    echo "Whisper baslatiliyor (port $WHISPER_PORT)..."
    "$DIR/serve-whisper.sh" &
    WHISPER_PID=$!
    if ! wait_up is_up_plain "$WHISPER_PORT" 30; then
        echo "UYARI: Whisper 30 saniyede ayaga kalkmadi - proxy otomatik olarak Qwen3-ASR'a dusecek." >&2
    else
        echo "Whisper hazir."
    fi
fi

if is_up "$PROXY_PORT"; then
    echo "Proxy zaten calisiyor (port $PROXY_PORT) - dokunulmuyor."
else
    echo "Proxy baslatiliyor (port $PROXY_PORT)..."
    "$DIR/serve-proxy.sh" &
    PROXY_PID=$!
    if ! wait_up is_up "$PROXY_PORT" 10; then
        echo "HATA: Proxy 10 saniyede ayaga kalkmadi." >&2
        exit 1
    fi
    echo "Proxy hazir."
fi

if pgrep -f "python3.*watchdog\.py" > /dev/null; then
    echo "Watchdog zaten calisiyor - dokunulmuyor."
else
    echo "Watchdog baslatiliyor (sleep modu GPU'yu gercekten serbest birakmadigi icin - bkz. README)..."
    python3 "$DIR/watchdog.py" --router "http://127.0.0.1:$ROUTER_PORT" > "$DIR/watchdog.log" 2>&1 &
    WATCHDOG_PID=$!
fi

echo
echo "Router + whisper + proxy + watchdog calisiyor. Telefon Base URL: http://<PC LAN IP>:$PROXY_PORT/v1"
echo "Durdurmak icin Ctrl+C."
wait
