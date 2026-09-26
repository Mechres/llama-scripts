# llama-scripts

Local `llama.cpp` model server setup for my computer: a multi-model router
plus a small reverse-proxy/orchestrator in front of it, with `whisper.cpp`
as the preferred transcription backend. Clients on the LAN (e.g. the
Deşifre Android note-taking app) talk to the proxy over
an OpenAI-compatible API instead of hitting any of these directly.

## Layout

- **`serve-router.sh`** — starts `llama-server` in router mode, exposing
  every model in `~/models` (selected per-request via the `model` field) on
  `0.0.0.0:8089`. Models load on demand and sleep after `sleep-idle-seconds`
  of inactivity (see `~/models/models-preset.ini`).
- **`proxy.py`** / **`serve-proxy.sh`** — a reverse proxy + orchestrator in
  front of the router, on `0.0.0.0:8090`. Adds:
  - a per-model FIFO queue — one job in flight per model at a time, matching
    each backend's `--parallel 1`, so concurrent callers hitting the same
    model serialize safely instead of racing its single slot;
  - transparent retries (default: 3 attempts, 90s each, 2s backoff) before a
    job is finally given up on — absorbs transient failures/timeouts without
    the caller ever seeing them, and every accepted job gets a real final
    outcome instead of silently vanishing;
  - real cancellation: every model-bearing request must carry an `X-Job-Id`
    header, and `POST /cancel/{job_id}` actually stops that job's generation
    server-side (not just abandons the client) — see "Why forced streaming"
    below for how;
  - transcription fallback: every `/audio/transcriptions` request is tried
    against `whisper.cpp`'s server first (see below), regardless of the
    `model` field the app sent, falling back to the normal per-model queue
    against the router (Qwen3-ASR) if whisper isn't reachable;
  - request logging to `proxy.log` (method/path/model/status/duration per
    attempt).

  The queue and cancel flags are in-memory only — they don't persist across
  a proxy restart (jobs are tied to the caller's live HTTP connection
  anyway, so there's nothing meaningful to persist).
- **`whisper.cpp`** (`~/whisper.cpp`, separate repo) / **`serve-whisper.sh`**
  — `whisper-server` (GPU/ROCm build) on `0.0.0.0:8095`, model
  `large-v3-turbo-q8_0`. Preferred over Qwen3-ASR: it natively produces
  punctuation/capitalization and is purpose-built for ASR rather than a
  generalist multimodal LLM with audio bolted on, which measurably confused
  words and dropped punctuation at the 1.7B size Qwen3-ASR runs at. Its
  `/inference` endpoint happens to accept the same `file`/`language`/
  `response_format` fields and return the same `{"text": ...}` shape the
  app already sends/expects, so no app-side changes were needed to add it.
- **`watchdog.py`** — kills a model backend once the router reports it
  `sleeping` continuously for `--idle-grace` (default 600s). Needed because
  `--sleep-idle-seconds` does **not** actually release the GPU/HIP context
  on this machine — verified directly: a sleeping (0% CPU) model held
  `gpu_busy_percent` at 99% and ~53W draw for 78+ minutes until the process
  was outright killed (`SIGTERM` was even ignored — needed `SIGKILL`). There
  is no llama.cpp flag for a real idle-based unload, only this sleep state
  (doesn't release the GPU) and `--models-max` LRU eviction (only triggers
  when a *different* model needs to load, never on a pure timeout) — see git
  history for the investigation. Logs to `watchdog.log`.
- **`serve-all.sh`** — starts router, whisper, proxy, and the watchdog
  together, in that order (each waits for the previous to be reachable —
  whisper failing to start is a warning, not fatal, since the proxy just
  falls back to Qwen3-ASR), and on Ctrl+C stops only what *that run* started
  (anything already running when it started is left alone). This is the one
  to run normally.
- **`serve-rvn.sh`** — standalone launcher for the RVN model outside router
  mode.

## Usage

```
./serve-all.sh
```

Leave it running in a terminal; Ctrl+C to stop. Point clients at the
**proxy** (`:8090`), never the router (`:8089`) directly.

## Why a proxy in front of the router

`llama-server`'s OpenAI-compatible endpoints — including
`/v1/audio/transcriptions`, which is internally converted into a chat
completion (`convert_transcriptions_to_chatcmpl` in llama.cpp's
`tools/server/server-chat.cpp`) — have no built-in queueing or retry:

- Two concurrent requests against the same model race that model's single
  `--parallel 1` slot.
- A request that hangs (e.g. a model looping without ever emitting an EOS
  token) just hangs. On a non-streaming response the server has no way to
  notice the client gave up and disconnected, so it keeps generating —
  closing the connection client-side does not stop it.

The proxy exists so a client doesn't have to reimplement per-model
queueing/retry itself to work around either of those.

**This does not replace capping generation length at the request level**
(e.g. `max_tokens` on a `/v1/audio/transcriptions` call, which llama.cpp
forwards straight through as `n_predict` — see `server-schema.cpp`) — that's
still the caller's job, and is the real fix for a model that loops
indefinitely. The proxy's retry/timeout is a second line of defense for
"it's slow or unreachable right now," not a substitute for bounding worst-case
generation time in the first place.

## Why forced streaming (how cancel actually stops the model)

`llama-server` only notices a client disconnected on its *next attempted
write* to that connection. Verified directly: a plain non-streaming request
kept its backend generating for 8+ seconds after the client was killed with
no sign of stopping, while an otherwise-identical *streaming* request had
its backend drop to idle within ~1 second of the same kill. So the proxy
always requests `stream=true` from upstream internally — regardless of what
the caller asked for — and reassembles the SSE deltas into the exact JSON
shape a plain non-streaming call would have returned, so callers need no
changes to their response parsing. `POST /cancel/{job_id}` force-closes that
job's streaming connection to upstream, which is what makes the model
backend actually stop generating rather than just abandoning a client that
keeps running server-side.
