#!/usr/bin/env python3
"""Reverse proxy + orchestrator in front of the llama.cpp router.

The Desifre phone app talks to this instead of hitting the router
(127.0.0.1:8089) directly.

Orchestration: for POST requests that carry an identifiable "model" field
(chat completions, audio transcriptions) work is queued per-model — one job
in flight per model at a time (an asyncio.Lock per model name), matching
each backend's --parallel 1 — and FIFO-ordered. Every accepted job is
retried up to MAX_ATTEMPTS times with backoff before finally giving up.

Cancellation: every job-bearing request must carry an X-Job-Id header (the
app uses one unique id per processLecture() run). The proxy always requests
streaming (stream=true) from upstream internally regardless of what the app
sent, and reassembles the SSE deltas into the exact same JSON shape a plain
non-streaming call would have returned - the app's response parsing needs no
changes. Streaming is what makes real cancellation possible: llama-server
only notices a client disconnect on its next attempted *write* to that
connection (verified empirically - a plain non-streaming request left
running for 8+ seconds after the client was killed with no sign of
stopping, while a streaming one stopped within ~1s of the client dying).
POST /cancel/{job_id} marks that job's cancel flag; the SSE-reading loop
checks it on every line (i.e. about once per token) and, if set, force-closes
the connection to upstream immediately, which is what makes llama-server
actually stop the generation instead of just abandoning the client.

Requests without a resolvable model (GET /v1/models, etc.) pass straight
through once, no queueing/retry/cancellation.

Transcription fallback: every /audio/transcriptions request is tried against
whisper.cpp's server first (see serve-whisper.sh), regardless of the "model"
field the app sent - whisper.cpp's /inference accepts the same file/language/
response_format multipart fields and returns the same {"text": ...} shape the
app already reads, so this is transparent to the app. If whisper isn't
reachable (not started, or briefly restarting), the original request falls
through unchanged to the normal per-model queue against the router
(Qwen3-ASR). Unlike the router's models, whisper isn't known to hang
indefinitely (it's not open-ended autoregressive generation the way a chat
completion is), so this path skips the queueing/retry/cancel machinery -
it's just a fast direct attempt with a short timeout before falling back.

Usage:
    python3 proxy.py [--listen-port 8090] [--upstream http://127.0.0.1:8089]
                      [--whisper http://127.0.0.1:8095]
                      [--attempt-timeout 90] [--max-attempts 3] [--retry-backoff 2]
"""
import argparse
import asyncio
import json
import logging
import re
import time
from pathlib import Path

from aiohttp import web, ClientSession, ClientTimeout, TCPConnector, ClientError

LOG_PATH = Path(__file__).parent / "proxy.log"
API_KEY = "sk-local"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    handlers=[logging.FileHandler(LOG_PATH), logging.StreamHandler()],
)
log = logging.getLogger("proxy")

STRIP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
}


def parse_boundary(content_type: str) -> str | None:
    m = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type or "")
    return (m.group(1) or m.group(2)).strip() if m else None


def extract_model_name(content_type: str, body: bytes) -> str | None:
    """Best-effort extraction of the "model" field from a JSON or multipart/form-data
    request body - just enough to key the per-model queue, not a general-purpose parser."""
    content_type = content_type or ""
    if content_type.startswith("application/json"):
        try:
            return json.loads(body).get("model")
        except Exception:
            return None
    if content_type.startswith("multipart/form-data"):
        boundary = parse_boundary(content_type)
        if not boundary:
            return None
        marker = b"--" + boundary.encode()
        for part in body.split(marker):
            if b'name="model"' in part:
                idx = part.find(b"\r\n\r\n")
                if idx >= 0:
                    value = part[idx + 4:].rstrip(b"\r\n-")
                    return value.decode(errors="replace").strip()
    return None


def force_stream(body: bytes, content_type: str) -> bytes:
    """Rewrites the outgoing body so upstream is always asked to stream, regardless of what
    the app itself requested - see module docstring for why this is required for cancellation."""
    content_type = content_type or ""
    if content_type.startswith("application/json"):
        try:
            data = json.loads(body)
        except Exception:
            return body
        data["stream"] = True
        return json.dumps(data).encode()
    if content_type.startswith("multipart/form-data"):
        boundary = parse_boundary(content_type)
        if not boundary:
            return body
        end_marker = b"--" + boundary.encode() + b"--"
        idx = body.rfind(end_marker)
        if idx < 0:
            return body
        new_part = (
            b"--" + boundary.encode() + b"\r\n"
            b'Content-Disposition: form-data; name="stream"\r\n\r\n'
            b"true\r\n"
        )
        return body[:idx] + new_part + body[idx:]
    return body


class SSECollector:
    """Reassembles a stream of `data: {...}` SSE events into the same JSON shape a plain
    non-streaming call to that endpoint would have returned."""

    def __init__(self, path: str):
        self.is_asr = "/audio/transcriptions" in path
        self.role = "assistant"
        self.content = ""
        self.reasoning = ""
        self.final_asr_event: dict | None = None

    def feed(self, evt: dict):
        if self.is_asr:
            if evt.get("type") == "transcript.text.done":
                self.final_asr_event = evt
            return
        choices = evt.get("choices") or []
        if not choices:
            return
        delta = choices[0].get("delta") or {}
        if delta.get("role"):
            self.role = delta["role"]
        if delta.get("content"):
            self.content += delta["content"]
        if delta.get("reasoning_content"):
            self.reasoning += delta["reasoning_content"]

    def finalize(self) -> dict:
        if self.is_asr:
            return self.final_asr_event if self.final_asr_event is not None else {"text": ""}
        return {"choices": [{"message": {"role": self.role, "content": self.content, "reasoning_content": self.reasoning}}]}


CANCELLED = 499  # de-facto "client closed request" code (nginx convention, not in the HTTP spec)
WHISPER_ATTEMPT_TIMEOUT = 30.0
WHISPER_CONNECT_TIMEOUT = 3.0  # fail fast if whisper-server just isn't running


async def try_whisper(session: ClientSession, whisper_url: str, body: bytes, content_type: str):
    """Attempts the transcription against whisper.cpp's server. Returns (status, headers,
    content) on any real HTTP response from it, or None if it's unreachable/timed out - the
    caller falls back to the router (Qwen3-ASR) on None, exactly as if this were never tried."""
    try:
        async with session.request(
            "POST", whisper_url, headers={"Content-Type": content_type} if content_type else {}, data=body,
            timeout=ClientTimeout(total=WHISPER_ATTEMPT_TIMEOUT, connect=WHISPER_CONNECT_TIMEOUT),
        ) as resp:
            content = await resp.read()
            return resp.status, dict(resp.headers), content
    except (asyncio.TimeoutError, ClientError) as e:
        log.warning("whisper unreachable (%s) - falling back to router", type(e).__name__)
        return None


class Orchestrator:
    """One FIFO queue (via asyncio.Lock) per model name, retry-with-backoff, and a cancel
    flag per job id that the streaming reader checks continuously."""

    def __init__(self, session: ClientSession, upstream: str, attempt_timeout: float, max_attempts: int, retry_backoff: float):
        self.session = session
        self.upstream = upstream.rstrip("/")
        self.attempt_timeout = attempt_timeout
        self.max_attempts = max_attempts
        self.retry_backoff = retry_backoff
        self._locks: dict[str, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()
        # Not cleaned up automatically: the app mints one unique job id per processLecture()
        # run rather than reusing a stable id, so entries are never revisited after that run
        # ends. At personal/local-tool request volumes the memory this holds is negligible.
        self._cancel_events: dict[str, asyncio.Event] = {}

    async def _lock_for(self, model: str) -> asyncio.Lock:
        async with self._locks_guard:
            if model not in self._locks:
                self._locks[model] = asyncio.Lock()
            return self._locks[model]

    def _cancel_event(self, job_id: str) -> asyncio.Event:
        ev = self._cancel_events.get(job_id)
        if ev is None:
            ev = asyncio.Event()
            self._cancel_events[job_id] = ev
        return ev

    def request_cancel(self, job_id: str) -> bool:
        ev = self._cancel_events.get(job_id)
        if ev is None:
            # Job hasn't made its first request yet (or already finished) - still record the
            # cancel so a request that arrives moments later is rejected instead of started.
            ev = asyncio.Event()
            self._cancel_events[job_id] = ev
        ev.set()
        return True

    async def _attempt(self, method: str, url: str, headers: dict, body: bytes, path: str, cancel_event: asyncio.Event):
        stream_body = force_stream(body, headers.get("Content-Type", ""))
        async with self.session.request(
            method, url, headers=headers, data=stream_body, timeout=ClientTimeout(total=self.attempt_timeout),
        ) as resp:
            if resp.status >= 400:
                content = await resp.read()
                return resp.status, dict(resp.headers), content
            collector = SSECollector(path)
            async for raw_line in resp.content:
                if cancel_event.is_set():
                    resp.close()
                    return CANCELLED, {}, b'{"error":"cancelled"}'
                line = raw_line.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[len("data:"):].strip()
                if data == "[DONE]":
                    break
                try:
                    collector.feed(json.loads(data))
                except Exception:
                    pass
            body_json = collector.finalize()
            return 200, {"Content-Type": "application/json"}, json.dumps(body_json, ensure_ascii=False).encode()

    async def run(self, method: str, path: str, model: str, job_id: str, headers: dict, body: bytes):
        url = self.upstream + path
        label = f"{method} {path} [{model}] job={job_id}"
        cancel_event = self._cancel_event(job_id)
        if cancel_event.is_set():
            log.info("%s already cancelled, not starting", label)
            return CANCELLED, {}, b'{"error":"cancelled"}'
        lock = await self._lock_for(model)
        queued_at = time.monotonic()
        async with lock:
            wait = time.monotonic() - queued_at
            if wait > 0.5:
                log.info("%s waited %.1fs in queue behind another %s job", label, wait, model)
            if cancel_event.is_set():
                log.info("%s cancelled while queued, not starting", label)
                return CANCELLED, {}, b'{"error":"cancelled"}'
            last_err = None
            for attempt in range(1, self.max_attempts + 1):
                start = time.monotonic()
                try:
                    status, resp_headers, content = await self._attempt(method, url, headers, body, path, cancel_event)
                    dur = time.monotonic() - start
                    if status == CANCELLED:
                        log.info("%s attempt %d/%d -> CANCELLED (%.1fs, upstream connection closed)", label, attempt, self.max_attempts, dur)
                        return status, resp_headers, content
                    if status >= 500 and attempt < self.max_attempts:
                        log.warning("%s attempt %d/%d -> HTTP %d (%.1fs), retrying", label, attempt, self.max_attempts, status, dur)
                        await asyncio.sleep(self.retry_backoff)
                        continue
                    log.info("%s attempt %d/%d -> HTTP %d (%.1fs)", label, attempt, self.max_attempts, status, dur)
                    return status, resp_headers, content
                except (asyncio.TimeoutError, ClientError) as e:
                    dur = time.monotonic() - start
                    last_err = e
                    log.warning("%s attempt %d/%d -> %s after %.1fs", label, attempt, self.max_attempts, type(e).__name__, dur)
                    if attempt < self.max_attempts:
                        await asyncio.sleep(self.retry_backoff)
            log.error("%s FAILED after %d attempts: %s", label, self.max_attempts, last_err)
            msg = f"Upstream failed after {self.max_attempts} attempts: {last_err}"
            return 504, {}, msg.encode()


def make_app(upstream: str, whisper_url: str, attempt_timeout: float, max_attempts: int, retry_backoff: float) -> web.Application:
    async def cancel_handler(request: web.Request) -> web.Response:
        if request.headers.get("Authorization") != f"Bearer {API_KEY}":
            return web.Response(status=401, text="unauthorized")
        job_id = request.match_info["job_id"]
        orch: Orchestrator = request.app["orch"]
        orch.request_cancel(job_id)
        log.info("cancel requested for job=%s", job_id)
        return web.json_response({"ok": True, "job_id": job_id})

    async def handler(request: web.Request) -> web.Response:
        start = time.monotonic()
        body = await request.read()
        content_type = request.headers.get("Content-Type", "")
        orch: Orchestrator = request.app["orch"]
        session: ClientSession = request.app["session"]

        if request.method == "POST" and request.path.endswith("/audio/transcriptions"):
            result = await try_whisper(session, whisper_url, body, content_type)
            if result is not None:
                status, resp_headers, content = result
                log.info("POST %s -> whisper HTTP %d (%.1fs)", request.path, status, time.monotonic() - start)
                clean = {k: v for k, v in resp_headers.items() if k.lower() not in STRIP_HEADERS}
                return web.Response(status=status, headers=clean, body=content)
            log.info("POST %s -> whisper unavailable, falling back to router (Qwen3-ASR)", request.path)

        model = extract_model_name(content_type, body) if request.method == "POST" else None
        fwd_headers = {k: v for k, v in request.headers.items() if k.lower() not in STRIP_HEADERS}

        if model:
            job_id = request.headers.get("X-Job-Id")
            if not job_id:
                return web.Response(status=400, text="X-Job-Id header required for model-bearing requests")
            status, resp_headers, content = await orch.run(request.method, request.path_qs, model, job_id, fwd_headers, body)
        else:
            # No model to key a queue by (e.g. GET /v1/models) - cheap passthrough, single try.
            try:
                url = upstream.rstrip("/") + request.path_qs
                async with session.request(request.method, url, headers=fwd_headers, data=body, timeout=ClientTimeout(total=30)) as up:
                    content = await up.read()
                    status, resp_headers = up.status, dict(up.headers)
                log.info("%s %s -> %d (%.1fs)", request.method, request.path, status, time.monotonic() - start)
            except Exception as e:
                log.error("%s %s -> ERROR: %s", request.method, request.path, e)
                return web.Response(status=502, text=f"Proxy error: {e}")

        clean_headers = {k: v for k, v in resp_headers.items() if k.lower() not in STRIP_HEADERS}
        return web.Response(status=status, headers=clean_headers, body=content)

    app = web.Application(client_max_size=0)  # audio uploads can be several MB
    app.router.add_post("/v1/cancel/{job_id}", cancel_handler)
    app.router.add_post("/cancel/{job_id}", cancel_handler)
    app.router.add_route("*", "/{path_info:.*}", handler)

    async def on_startup(app):
        session = ClientSession(connector=TCPConnector(limit=0))
        app["session"] = session
        app["orch"] = Orchestrator(session, upstream, attempt_timeout, max_attempts, retry_backoff)

    async def on_cleanup(app):
        await app["session"].close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--listen-port", type=int, default=8090)
    p.add_argument("--upstream", default="http://127.0.0.1:8089")
    p.add_argument("--whisper", default="http://127.0.0.1:8095/inference")
    p.add_argument("--attempt-timeout", type=float, default=90.0, help="seconds per attempt")
    p.add_argument("--max-attempts", type=int, default=3, help="total attempts before giving up")
    p.add_argument("--retry-backoff", type=float, default=2.0, help="seconds between attempts")
    args = p.parse_args()
    worst_case = args.max_attempts * (args.attempt_timeout + args.retry_backoff)
    log.info(
        "Starting proxy on 0.0.0.0:%d -> %s (attempt_timeout=%.0fs, max_attempts=%d, worst case ~%.0fs); "
        "transcriptions try whisper (%s) first, falling back to router",
        args.listen_port, args.upstream, args.attempt_timeout, args.max_attempts, worst_case, args.whisper,
    )
    web.run_app(
        make_app(args.upstream, args.whisper, args.attempt_timeout, args.max_attempts, args.retry_backoff),
        host="0.0.0.0", port=args.listen_port, print=None, access_log=None,
    )


if __name__ == "__main__":
    main()
