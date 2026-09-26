#!/usr/bin/env bash
# Reverse proxy + orchestrator in front of the router (see proxy.py). The
# phone should point at this port (8090), not the router's port (8089)
# directly. Worst case before giving up on one job: max-attempts *
# (attempt-timeout + retry-backoff) =~ 3 * 92s =~ 276s -- keep this under
# the Android app's OkHttp callTimeout (6 min) or the app gives up first and
# the retry work here is wasted on a client that already disconnected.
set -euo pipefail
exec python3 "$(dirname "$0")/proxy.py" \
  --listen-port 8090 --upstream http://127.0.0.1:8089 \
  --attempt-timeout 90 --max-attempts 3 --retry-backoff 2
