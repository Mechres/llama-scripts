#!/usr/bin/env python3
"""Watchdog for the GPU-stuck-at-99%-forever problem.

llama-server's --sleep-idle-seconds puts an idle model into a "sleeping"
state, but on this GPU/driver that does NOT release the GPU/HIP context -
verified directly: a sleeping (0% CPU) model still held gpu_busy_percent at
99% and ~53W draw indefinitely, for 78+ minutes in one observed case, until
the process was outright killed (SIGKILL - SIGTERM was ignored). There is
no llama.cpp flag for a true idle-based unload (only --sleep-idle-seconds,
which doesn't release the GPU, and --models-max, which only evicts on
*capacity*, i.e. when a *different* model needs to load - never on a pure
timeout with nothing else running).

This polls the router's own /v1/models status field. By the time a model
reports "sleeping" it has already been idle for at least sleep-idle-seconds
(that's what put it there) - so once it's stayed "sleeping" continuously for
--idle-grace more seconds, its backend process is killed outright, actually
releasing the GPU. Originally defaulted to 600s, lowered to 180s after this
kept recurring in practice - total worst case from last use to reclaim is
roughly sleep-idle-seconds (120s) + idle-grace + one check-interval, so
~5 minutes now instead of ~13. A short grace period costs a reload-from-disk
(a few hundred ms to a couple seconds for these model sizes) if you come
back mid-session; that's a much smaller cost than the GPU sitting at 99%
for a quarter of an hour.

Usage: python3 watchdog.py [--router http://127.0.0.1:8089] [--check-interval 60] [--idle-grace 180]
"""
import argparse
import json
import subprocess
import time
import urllib.request

API_KEY = "sk-local"


def fetch_models(router: str) -> list[dict]:
    req = urllib.request.Request(router.rstrip("/") + "/v1/models", headers={"Authorization": f"Bearer {API_KEY}"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read()).get("data", [])


def find_pid(alias: str) -> int | None:
    """Find the llama-server child process PID for this model alias (plain substring
    match on the command line, not a regex - avoids escaping issues with names like
    "LFM2.5-2.6B-Q4_K_M" that contain regex metacharacters)."""
    out = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, text=True).stdout
    needle = f"--alias {alias} "
    for line in out.splitlines():
        if needle in line:
            return int(line.strip().split(None, 1)[0])
    return None


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--router", default="http://127.0.0.1:8089")
    p.add_argument("--check-interval", type=float, default=60.0)
    p.add_argument("--idle-grace", type=float, default=180.0, help="seconds a model must stay 'sleeping' before being killed")
    args = p.parse_args()

    sleeping_since: dict[str, float] = {}
    print(f"[watchdog] watching {args.router}, checking every {args.check_interval:.0f}s, "
          f"killing a model after {args.idle_grace:.0f}s continuously sleeping", flush=True)

    while True:
        time.sleep(args.check_interval)
        try:
            models = fetch_models(args.router)
        except Exception as e:
            print(f"[watchdog] couldn't reach router: {e}", flush=True)
            continue

        now = time.monotonic()
        seen = set()
        for m in models:
            name = m.get("id")
            status = (m.get("status") or {}).get("value")
            if status != "sleeping":
                sleeping_since.pop(name, None)
                continue
            seen.add(name)
            since = sleeping_since.setdefault(name, now)
            idle_for = now - since
            if idle_for >= args.idle_grace:
                pid = find_pid(name)
                if pid:
                    print(f"[watchdog] {name} has been sleeping {idle_for:.0f}s (>= {args.idle_grace:.0f}s) - killing PID {pid} to release the GPU", flush=True)
                    subprocess.run(["kill", "-9", str(pid)], check=False)
                else:
                    print(f"[watchdog] {name} reported sleeping but no matching process found", flush=True)
                sleeping_since.pop(name, None)

        for name in list(sleeping_since):
            if name not in seen:
                sleeping_since.pop(name, None)


if __name__ == "__main__":
    main()
