# LLM Systems Manager — Architecture

## What Is This System?

LLM Systems Manager is a monitoring and control dashboard for an AI lab. It watches over
multiple servers running AI models — tracking temperatures, memory usage, processing speeds, and
whether models are responding — and displays everything in a live web dashboard accessible from a
browser on the local network.

When something goes wrong, the system can automatically send an alert by email, a chat webhook, or Discord. Operators can also use the
dashboard to load and unload AI models, run benchmarks, and review recent performance history.

The system is built around four core services: a central control server (the Manager), lightweight
monitoring programs installed on each machine being watched (Agents), a dedicated alert-processing
service (the Alarm Engine), and a time-series database that stores all the historical numbers
(InfluxDB). Everything communicates over the local network using encrypted connections.

The Manager itself is more than a proxy in front of the other services — it also hosts a growing set
of feature subsystems in its own right: an OpenAI-compatible inference gateway, a Model Autopilot
placement engine, energy/cost accounting, an interactive Discord bot, and a standardized cross-provider
GPU Report Card. See "Manager Feature Subsystems" below.

---

## System Overview

| Component | What It Does |
|---|---|
| **Manager** | The central hub. Hosts the web dashboard that operators use in their browser. Keeps track of which Agents are registered and approved. Forwards metric history requests to the Alarm Engine and proxies LLM control commands to Agents. Also hosts its own feature subsystems — an inference gateway, Model Autopilot, energy/cost accounting, a Discord bot, and the GPU Report Card (see below). Runs on ports 5000 (HTTP) and 5443 (HTTPS), plus a small standalone WebSocket proxy on port 5444 (`ws_proxy_tls_port` 5446 for wss) that bridges two paths — `/ws/alarm` for live alert streaming and `/ws/openclaw` for the OpenClaw control UI. |
| **Agent** | A lightweight program installed on each monitored computer. Reads hardware sensors (CPU, GPU, RAM, temperatures, fans, power) every 5 seconds and ships those readings to the Alarm Engine and the Manager. Also exposes controls so operators can start, stop, and configure AI models (llama.cpp, LM Studio, or vLLM) on that machine. Runs on port 8082 (HTTPS only). |
| **Alarm Engine** | Receives all incoming metric batches, stores them in InfluxDB, and checks every reading against configured alarm rules. When a threshold is crossed, it creates an alert, sends notifications (email, webhook, Discord), and streams the event live to the dashboard. Runs on port 8081 (HTTPS). |
| **Time-Series Database** | InfluxDB stores every metric reading over time so the dashboard can display history charts. It keeps two copies of the data: full-resolution readings (one every 5 seconds) and a compressed summary for longer time windows that records both the average and the peak of each minute, so a long-range chart can show real bursts instead of flattening them. Runs on port 8086. |

---

## Network Topology

```
  ┌─────────┐                ┌───────────────────────────────────────────────────────┐
  │         │  :5000 / 5443  │                    Manager Server                     │
  │         │───────────────►│  ┌──────────────┐  :8081   ┌──────────────┐           │
  │ Browser │                │  │   Manager    │─────────►│ Alarm Engine │           │
  │         │                │  │  (Flask)     │◄─────────│  (FastAPI)   │           │
  │         │  :5444 (WS)    │  └──────┬───────┘  proxy/  └──────┬───────┘           │
  │         │───────────────►│  WS proxy thread    push          │ :8086             │
  │         │  :5447 / 5448  │  Tools listener ──► proxy/ ──► agent hosts            │
  └─────────┘                │  (standalone)                     ▼                   │
                             │         │                 ┌────────────────┐          │
                             │         │                 │    InfluxDB    │          │
                             │         │                 │   (port 8086)  │          │
                             └─────────┼─────────────────┴────────────────┴──────────┘
                                       │
                     ┌─────────────────┴──────────────────┐
                     │  :8082 (control calls)             │
                     ▼                                    ▼
           ┌──────────────────┐               ┌──────────────────┐
           │   Agent Host A   │               │   Agent Host B   │
           │   (FastAPI)      │               │   (FastAPI)      │
           └────────┬─────────┘               └────────┬─────────┘
                    │                                  │
                    │  :8081 metric batches            │  :8081 metric batches
                    └──────────────────┐  ┌────────────┘
                                       ▼  ▼
                                  Alarm Engine (above)

  Note: all Agent ↔ Manager and Agent ↔ Alarm Engine connections use TLS. The WS proxy on
  :5444 is a separate `websockets` server running in its own daemon thread inside the Manager
  process — Cheroot (serving :5000/:5443) cannot speak WebSocket, so alert events reach the
  browser through this dedicated port instead, which bridges to the Alarm Engine's own /ws.
  The Tools tab pages are served on `[manager].tools_port` / `tools_tls_port` by two more listeners in the manager. They serve only the tool pages and sign in through the dashboard, so the pages run on their own origin.
```

---

## How Data Flows

1. **Collection** — On a configurable interval, an Agent reads the hardware sensors on its host machine: CPU
   load, RAM usage, GPU temperature and memory, fan speeds, power draw, and network activity. If an
   AI model server is running on that machine, the Agent also reads its current state (which model is
   loaded, how fast it is generating tokens, how much context is in use).

2. **Buffered forwarding to the Alarm Engine** — The Agent queues those readings in memory. Every
   15 seconds it sends the accumulated batch to the Alarm Engine over an encrypted connection. If the
   Alarm Engine is temporarily unreachable, the readings are saved to disk so nothing is lost.

3. **Live state push to the Manager** — Simultaneously, the Agent sends the most recent snapshot
   directly to the Manager every 5 seconds. The Manager holds this in memory (not written to disk) so
   the dashboard always shows the freshest possible numbers.

4. **Storage** — The Alarm Engine writes each incoming batch to InfluxDB. A background task also
   compresses older data down to one-minute averages to keep storage manageable over longer periods.

5. **Alert evaluation** — As each reading arrives, the Alarm Engine checks it against every active
   alarm rule. If a value crosses a threshold (e.g., GPU temperature above 85 °C), the engine opens
   an alert, writes it to its local database, and immediately sends notifications to all configured
   channels (email, Discord, webhook).

6. **Dashboard display** — The web dashboard polls the Manager every 2 to 30 seconds (faster when a
   model is actively running). For live numbers it reads from the Manager's in-memory snapshot; for
   history charts it asks the Manager, which forwards the query to the Alarm Engine, which reads from
   InfluxDB. Alert events are also pushed to the dashboard in real time over a persistent WebSocket
   connection — a standalone bridge running inside the Manager process (its main HTTP/HTTPS server
   can't speak WebSocket) that pipes frames between the browser and the Alarm Engine's own WS endpoint.

---

## Data Flow Diagram

```
 ┌─────────────────────────────────────────────────────────────────────┐
 │  AGENT (runs on each monitored machine)                             │
 │                                                                     │
 │  Hardware sensors → collector_loop (every 5s)                       │
 │         │                                                           │
 │         ├─► BufferedMetricClient ──► POST /api/alarm/metrics/batch  │
 │         │        (flush every 15s)          │                       │
 │         │                                   │                       │
 │         └─► POST /api/remote/provider-state (every 5s, in-memory)   │
 │                        │                    │                       │
 └────────────────────────┼────────────────────┼───────────────────────┘
                          │                    │
                          ▼                    ▼
              ┌───────────────┐   ┌────────────────────────────────────┐
              │    Manager    │   │         Alarm Engine               │
              │  (in-memory   │   │                                    │
              │   snapshot)   │   │  write to InfluxDB                 │
              │               │   │       │                            │
              │  /api/metrics │   │  evaluate alarm rules              │
              │  /api/history─┼───┤       │                            │
              │  (proxy)      │   │  if threshold crossed:             │
              └───────┬───────┘   │    ├─ open alert (SQLite)          │
                      │           │    ├─ send email / webhook /       │
                      │           │    │  Discord notification         │
                      │           │    └─ push WebSocket event         │
                      │           └──────────────────┬─────────────────┘
                      │                              │
                      ▼                              ▼
              ┌───────────────┐           ┌──────────────────┐
              │    Browser    │◄──────────│  Live WS stream  │
              │  (Dashboard)  │  alerts   │  to dashboard    │
              │               │           └──────────────────┘
              │  polls every  │
              │  2–30 seconds │
              └───────────────┘
```

---

## Manager Feature Subsystems

Beyond forwarding metrics and proxying model control, the Manager backend hosts several self-contained
subsystems, each in its own module:

| Subsystem | Module | What it does |
|---|---|---|
| **Inference gateway** | `gateway.py` | OpenAI-compatible endpoints (`/api/gateway/v1/...`) that front every approved agent across all providers — llama.cpp, LM Studio, and vLLM. Resolves each request to the provider that owns the model, then routes within that provider's pool. |
| **Model Autopilot** | `autopilot.py`, `autopilot_planner.py` | Lets operators declare which models must stay available; a periodic reconciler places them across llama.cpp, LM Studio, and vLLM agents by capability and memory fit, re-places on agent failure, and scales replicas on saturation. |
| **Energy & cost accounting** | `energy.py` | Attributes measured PSU/GPU power draw and token counts to hourly per-agent rows, producing measured $/Mtok, idle/active split, and cloud-savings estimates across llama.cpp, LM Studio, and vLLM. |
| **GPU Report Card** | `report_card.py` | Runs a standardized benchmark preset across llama.cpp, vLLM, and LM Studio, producing a shareable card (TTFT, tok/s, VRAM, watts, tokens/joule, $/Mtok) with local trending. |
| **Tool run tracking** | `tool_activity.py` | Records a tool run against the agent the proxy resolved to, confirms or expires it from a background probe of that agent's tools-state endpoint, and serves the merged fleet-wide view backing the Tools launcher's run ledger. |
| **Discord bot** | `discord_bot.py` | Opt-in interactive slash commands (status queries and, behind a separate confirmation gate, model load/unload) driven over the inference gateway. |
| **PWA companion** | `companion.py` | Serves the installable phone app (`/companion`, manifest, service worker), stores web-push subscriptions, fans alarm-engine alerts out to devices via VAPID web push, and runs the opt-in release-availability check. |
| **Job service** | `jobs.py` | One ledger and dispatcher for scheduled and queued manager work (Tower timers, autotune batches); exclusive keys, boot recovery, alarm-engine alert on failure, Tower and Admin › System Health surfaces |

### How the manager talks to LM Studio

The manager never dials LM Studio itself: every call goes to the agent on the LM Studio host, which forwards it to the LM Studio server on that host (`LMS_API_URL`, port 1234 by default). Two LM Studio APIs are in use:

| API | Agent route | Used for |
|---|---|---|
| OpenAI-compatible `/v1/chat/completions`, `/v1/completions`, `/v1/models` | `/lms/openai/<sub>`, `/lms/models` | The inference gateway's client-facing contract, Tower's conversation loop (system prompt, history and client-side tools), the Tower tool check, benchmarks and the report card |
| Native `/api/v1/chat`, `/api/v1/models` (LM Studio 0.4.0 or newer) | `/lms/native/chat`, `/lms/native/models` | Forecast's single-turn direct calls, and the per-model capability list (`reasoning.allowed_options`, quantization, context length, loaded instances) behind the Thinking chip in Admin › Settings › Tower. Model load, unload and download already use the native `/api/v1/models/*` routes |
| Native `/api/v1/models/load` + `/unload`, the OpenAI `/v1/chat/completions` | `/lms/bench/live/*`, `/lms/bench/stream`, `/lms/autotune/*` | The Benchmark tool's Live mode and Autotune on an LM Studio host (#916): the agent runs the same pinned `speed-bench` script against LM Studio's OpenAI endpoint, and the tuner reloads the model through the native load API with candidate options (context length, flash attention, batch size, KV cache placement, speculative decoding, parallel slots), reading the effective settings back from `loaded_instances[].config`. LM Studio's API cannot store per-model defaults, so an applied tune lives in the manager's load preferences (`data/lms_load_prefs.json`) and is merged into every `/api/lmstudio/load` for that model |

The native chat API takes one `input` turn plus a `system_prompt`, chains history only through a server-stored `previous_response_id`, has no client-declared tools (only server-run plugin integrations), and validates `reasoning` against the model's own `allowed_options` — `off`/`on` for the Qwen, Gemma and Nemotron class models, the effort levels only for models whose chat template takes one. Tower's tool loop therefore stays on the OpenAI-compatible path. The Thinking levels are enforced there by the manager: Tower counts the reasoning tokens as they stream, stops at the level's budget (1k / 2k / 6k) when no answer has started, and makes one more call with thinking off that carries the notes so far; llama.cpp gets the same budget as a server-side stop instead. An LM Studio without the native API (404 on `/lms/native/models`) keeps every caller on the OpenAI-compatible path; the capability list is cached for five minutes per agent.

### How the agent finds inference servers

Each agent host has stdlib detectors in `agent/install/`, used by the install script, the .deb/.rpm packages and the running agent: `detect_llama.py` (llama.cpp), `detect_lms.py` (LM Studio) and `detect_vllm.py` (vLLM). The vLLM detector matches server processes and service start commands by their arguments, recognizes containers, and counts a port only when it answers as vLLM.

---

## Security Model

Service-to-service traffic — Manager ↔ Agent and Agent ↔ Alarm Engine — is encrypted with TLS.
The Manager generates its own internal Certificate Authority on first startup — essentially
acting as its own trusted signing authority for the private network. It uses this CA to issue
certificates for each approved Agent and for the Alarm Engine, so those connections can be verified
end-to-end without relying on public internet certificate authorities.

Agents must be explicitly approved by an administrator before they can send data or receive commands.
Approval issues the Agent a signed certificate and a bearer token; both must be present for the
Manager and Alarm Engine to accept requests from that Agent. Short-lived tokens are used for live
dashboard streams (SSE) because browser APIs for those connections cannot send custom headers.
Current agents additionally present a hardware fingerprint on the approval-status poll and on
re-registration; records last written by an older agent keep the previous behaviour until that
agent upgrades.

Every certificate the internal CA issues names what it belongs to — the Manager, the Alarm Engine
or one specific Agent — and each side that checks a certificate requires the name it expects once it
has seen it, so a certificate issued to one agent cannot be presented by another. An agent that has
checked the Manager's name stays on HTTPS from then on. New machines reach the registration route
only while enrollment is open (a window after each Manager start, or opened by an administrator),
must send the enrollment secret when one is set, and can verify the Manager's certificate
fingerprint before sending anything, so an agent installed with the fingerprint never speaks plain
HTTP. Registration requests are size-limited, rate-limited per source address and capped while
waiting for approval, and the routes that need no login or token share a per-minute request budget
(`[manager.security].anon_request_budget_per_min`) that System Health and the audit log report.

### Two exceptions worth knowing about

The dashboard itself is served over plain HTTP on port 5000 unless you enable
`[manager].tls_port` (5443), and the browser is what you point at it. The HTTPS port serves an
internal-CA certificate by default; setting `[manager].tls_cert_file`/`tls_key_file` adds an
operator-provided certificate selected by SNI for the hostnames it covers, giving browsers a
publicly trusted origin (required for the PWA companion and web push) without changing what
CA-pinned agents see. `[manager].hsts_max_age_s` (default `0`) can emit `Strict-Transport-Security`
on the TLS listener; it is off by default because HSTS preserves the port and the plain-HTTP
listener shares the same hostname. Every response also carries the baseline `X-Content-Type-Options: nosniff`, `X-Frame-Options: SAMEORIGIN`, `Referrer-Policy: strict-origin-when-cross-origin` and `Content-Security-Policy: frame-ancestors 'self'` headers (a route-set header wins, so the proxies' `proxy_html_csp` is untouched; that policy pins WebSocket connections to the manager's own hostname, allows frames only from the manager and sandboxes the embedded pages so they cannot navigate the dashboard away).

The alert WebSocket bridge on `[manager].ws_proxy_port` (5444) is **served as plain `ws://`, and
requires a short-lived ticket on every handshake.** The browser first calls
`GET /api/alarm-ws-ticket` — an ordinary dashboard route, so it is covered by whatever login mode
you have configured — and receives an HMAC-signed ticket valid for `[manager.security]
stream_token_ttl_s` (300 seconds by default). It then connects to
`ws://<host>:5444/ws/alarm?ticket=…`. The bridge verifies the signature and expiry before opening
anything upstream; a handshake with a missing, expired, tampered, or already-used ticket is closed
with code `1008` and never reaches the Alarm Engine. Each ticket carries a signed random nonce and is
spent on its first accepted handshake, so a captured ticket cannot be replayed within its TTL. A fresh ticket is fetched on every connect and
reconnect.

The same bridge also serves `/ws/openclaw`, ticketed by a separate `GET /api/openclaw-ws-ticket`
route. Tickets are path-bound — one issued for `/ws/alarm` cannot be replayed against
`/ws/openclaw` or vice versa — so the two ticket routes cannot be swapped. On the OpenClaw path the
bridge forwards the browser's real `Origin` header upstream, so the OpenClaw gateway's own
allowed-origins check still applies.

The plaintext part is deliberate: the Manager's certificate is signed by the internal CA, so
terminating `wss://` there would just move the trust problem into the browser, which is the thing
the bridge exists to avoid. Its upstream hop to the Alarm Engine *is* verified TLS when Alarm
Engine TLS is on. Because the ticket travels in the URL of a plaintext connection, treat port 5444
as a trusted-network service: on an untrusted network, front it with a reverse proxy holding a
real CA certificate (nginx, Caddy, Traefik).

The Alarm Engine's own `/ws` endpoint is a separate surface with two checks on the handshake.
First the `Origin` header is validated (CORS middleware does not apply to WebSocket handshakes),
so a browser page on another origin is rejected before the connection is accepted. Second, the
handshake must carry `Authorization: Bearer <token>` satisfying the same gate as the Alarm
Engine's management routes — `[alarm_engine].management_token`, falling back to `ingest_token`;
when **neither** is configured the stream is open, matching the fail-open convention of every
other token gate on port 8081. The Manager's WS bridge presents this bearer automatically on its
upstream hop, so the dashboard path is unaffected. Two consequences of enabling a token: a
non-browser client (`curl`, a script) must now send the bearer to subscribe, and browsers can no
longer dial port 8081 directly (they cannot attach an `Authorization` header to a WebSocket
handshake) — the Manager stops advertising a direct-dial URL in that configuration, so live
toasts require the bridge. The Alarm Engine's own standalone dashboard then has no live stream
either: its Alerts tab still refreshes on its 15-second poll (and the Metrics sub-tab on its
60-second poll), but the overview and rules views only update on page load. A rejected
handshake surfaces to non-browser clients as a plain HTTP 403 on the upgrade request. Two
operational notes: the Manager reads the bearer at startup, so restart it after provisioning a
token, and on a fleet with no tokens configured behaviour is unchanged — keep port 8081 on a
trusted network.

Setting `[manager].ws_proxy_port = 0` disables the bridge entirely. The dashboard keeps working —
the Events and Admin status dots refresh on their own 30-second poll — but live alert toasts stop
arriving, since those are pushed over this connection and have no polling fallback.

The web dashboard requires a username and password. Passwords are stored as one-way hashes (scrypt)
and are never written in plain text anywhere. There are two access levels: **Admin** users can manage
agents, users, and system configuration, and delete alarm rules; **Operator** users can monitor the
lab, control AI models, and add, edit, or turn off alarm rules, but cannot delete them, change
security settings, or manage other users. The system also enforces
automatic lockout after repeated failed login attempts to resist brute-force attacks.

A session created over the HTTPS listener is stored in a separate `__Secure-session` cookie with
its own signing salt; plain-HTTP sessions keep the `session` cookie. The two are independent — a
cookie minted on one scheme is not accepted on the other, and upgrading from an earlier release that served
HTTPS invalidates any existing HTTPS sessions. Separately, an account still holding a
temporary password is held on a mandatory change-password form — derived server-side on every
request — until it sets a new one; every other API returns 403 in the meantime.

---

## Storage

| What | Where | Purpose |
|---|---|---|
| **Performance metric history** | InfluxDB — two buckets: raw (5 s resolution) and rollup, which holds parallel 1-min mean and 1-min max measurements | Feeds all dashboard history charts and alarm rule evaluation; a history request selects mean or max per chart |
| **Active alerts and alert history** | SQLite — `ae_alarms.db` (owned by Alarm Engine) | Records when alerts triggered, were acknowledged, and were resolved |
| **Alarm rules, notification channels, delivery log** | SQLite — `ae_notif_rules.db` (owned by Alarm Engine) | Defines what triggers an alert and where notifications are sent |
| **User accounts and roles** | JSON file — `data/manager_users.json` (access-restricted) | Stores scrypt-hashed passwords and Admin/Operator role assignments |
| **Dashboard layout preferences** | JSON files — `data/layouts/<username>.json`, plus `data/layout.json` for bypass sessions | Remembers card order, hidden panels, colour theme, the layout engine (Grid or Flow), density, per-page role preset, tools view, LLM Control section order/open state, log heights, HF trending filter, model view, and edit layout — one document per signed-in user (seeded from the installation-wide file on first sign-in, removed when the account is deleted), with the installation-wide file serving `disabled` / `trusted_cidr` auth modes |
| **AI model configuration profiles** | JSON file — `data/model_profiles.json` (access-restricted) | Stores named sets of model-server parameters that operators can apply in one click |
| **Benchmark results** | SQLite — `data/manager.db` (owned by Manager; was `metrics.db`, renamed on first boot) | Stores average generation and processing speeds per model for comparison |
| **GPU Report Card runs** | SQLite — `report_cards` table in `data/manager.db` (owned by Manager) | One row per completed standardized bench run, backing the card view and local trending |
| **Tool run ledger** | SQLite — `tool_runs` table in `data/manager.db` (owned by Manager) | One row per completed Report Card, Benchmark, or Autotune run, deduped on run id; pruned per tool at 200 rows |
| **Admin action audit log** | SQLite — `audit_log` table in its own `data/audit.db` (owned by Manager; moved out of the main file on first boot) | Append-only record of admin actions (actor, role, path, outcome, an `auth` kind, a catalog `event` key, and a secrets-masked `detail` blob) for the Admin tab's audit sub-tab; purged every 24 h at `retention_days` (60 default) with a 100,000-row backstop |
| **Hourly energy + token accounting** | SQLite — `energy_hourly` table in its own `data/energy.db` (owned by Manager; moved out of the main file on first boot) | One row per agent per hour (observed/active seconds, Wh, tokens); backs the Energy tab and the companion tiles; pruned at `[manager.energy].retention_days` |

---

## Project Layout

```
llm-systems-manager/        Flask manager — backend/ (auth, multi-user management, agent registry, terminal, reverse proxies, OpenClaw analytics, tool run tracking, shared app context, internal CA, archive) and frontend/ (single-page UI)
agent/                      Cross-platform telemetry + control agent (+ install/)
llm-systems-alarm-engine/   Standalone alarm engine (FastAPI)
config/                     Unified TOML config + typed loader
tools/                      Universal installer (tools/installer/), smoke tests, benchmark harness
docs/                       Deployment, architecture, components, API reference, features, screenshots
```
