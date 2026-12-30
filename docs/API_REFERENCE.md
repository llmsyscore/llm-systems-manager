# LLM Systems Manager — API Reference

This reference covers every HTTP endpoint exposed by the LLM Systems Manager and the Alarm Engine. It is written for operators, integration authors, and script writers who need to call endpoints directly — not for contributors reading the source code.

The Manager listens on port 5000 (HTTP) and optionally port 5443 (HTTPS); the Tools tab pages use ports 5447 and 5448 (see [Proxy Routes](#proxy-routes)). The Alarm Engine runs on port 8081 but is always accessed through the Manager's `/api/alarm/*` proxy — you should never need to call port 8081 directly. All endpoints in this document use the Manager as the entry point.

---

## Authentication

**Browser / UI sessions** authenticate via a login cookie. After `POST /login` succeeds, your browser holds a signed session cookie that is checked on every subsequent request. Sessions expire based on the configured lifetime (default: several days). A session created over the HTTPS listener is stored in a separate `__Secure-session` cookie with its own signing salt; plain-HTTP sessions keep the `session` cookie. The two are independent — a cookie minted on one scheme is not accepted on the other.

While the signed-in user still holds a temporary password, **every** API returns `403 {"password_change_required": true}` until `POST /api/account/password` succeeds. Only `/login`, `/logout`, and `/api/account/password` are reachable in the meantime.

**Agent-to-Manager calls** authenticate with a bearer token issued at registration: `Authorization: Bearer <token>`. These are internal; you do not need to manage them as an operator.

**Admin-only endpoints** are marked **[Admin]** throughout this document. Reaching them requires both an admin-role session and (where configured) a request originating from an allowed admin network range. Operator-role sessions receive a 403 on admin endpoints.

**Ingest endpoints** on the Alarm Engine accept a separate shared bearer token (`ingest_token`) configured in `llm-systems.toml`. When it is blank the ingest surface is open; when set, agents must present it.

**Management endpoints** on the Alarm Engine — rules, alerts, notifications, config, `dbstats`, and the metrics read routes — accept a dedicated `management_token`, falling back to `ingest_token` when no management token is set. `admin/export` and `admin/import/*` accept **only** `management_token`, with no ingest-token fallback, and fail closed (403) when it is unset — those archives carry every configured secret. An engine with neither token configured runs its management and metrics-read surfaces open and logs an `ALARM ENGINE AUTH` warning at startup. Manager-proxied calls forward whichever token the manager is configured with, so this only matters when calling the Alarm Engine directly.

---

## Health

### `GET /health`
Unauthenticated liveness probe for external monitors and load balancers. Not gated by the login/session flow at all.

**Response:** `{"status": "ok", "version": "<manager version>", "uptime_s": <seconds since startup>}`

---

### `GET /health` (Alarm Engine)
The Alarm Engine's own liveness probe, served on its own port — not proxied through the Manager. Also pings InfluxDB and always returns 200 so a monitor can distinguish "process up" from "InfluxDB unreachable" via the body.

**Response:** `{"status": "ok"|"degraded", "version", "uptime_s", "auth": "open"|"enforced", "ingest_points_per_s", "influx_writes_per_s", "active_alerts", "evaluation_interval_s", "components": {"cache", "influxdb", "influxdb_ping_ms", "influxdb_version", "rule_eval_last_cycle_ms", "tls", "auth": {"management", "ingest", "loopback_only", "open_on_network", "bearer_ok"}, "otlp": {"metric_batches", "trace_batches", "log_batches", "parse_errors", "write_errors", "last_batch_at", "last_error_at", "last_batch_age_s", "last_error_age_s"}, "process": {"cpu_pct", "rss_mb", "ram_pct"}}}`. `process` describes the engine process itself; any value it cannot read is `null`. The `otlp` counters are cumulative since the engine started; the `_at` timestamps are epoch seconds and the `_age_s` values are seconds measured on the engine's clock, each `null` until the first batch or error. `status` is `"degraded"` while InfluxDB is configured but not connected (metric history is not being stored); `influx_writes_per_s` counts only writes InfluxDB accepted. This is what the Manager's `/api/admin/system-health` polls to derive the alarm-engine row.

---

## Dashboard & Metrics

### `GET /api/metrics`
Returns the current hardware snapshot across all monitored agents: CPU, RAM, GPU temperature and utilisation, network throughput, disk usage, and any active LLM provider state. This is the primary polling endpoint for the dashboard.

**Parameters:** `?agent=<agent_id>` — restrict the response to a single agent's data.

**llama.cpp block:** besides the token counters and rates, `llama` carries the raw prompt-cache and speculative counters when the running build publishes them (`prompt_tokens_cached_total`, `spec_draft_tokens_total`, `spec_accepted_tokens_total`, `spec_drafts_total`) and two windowed blocks: `cache_reuse` (`processed`, `cached`, `ratio`) and `spec_accept` (`drafted`, `accepted`, `drafts`, `ratio`, `accepted_per_draft`), each covering the last 60 seconds with a `state` of `ok`, `idle`, `reset`, `paused`, `unsupported` or (acceptance only) `off` when the server runs without speculative decoding. A `ratio` is `null` when the build does not publish the counters or nothing ran inside the window. The two ratios are also stored in history as `llama_cache_reuse` and `llama_spec_accept`.

---

### `GET /api/manager/request-stats`
Returns how many requests the manager answered in the last full minute on the pages and routes that need no login or token (agent registration, the waiting-agent status check, the certificate fetch, the login page), and how many of those it refused because the `[manager.security].anon_request_budget_per_min` budget was spent. Agents read it once a minute and store both numbers as the `manager_anon_requests_per_min` / `manager_anon_refused_per_min` self-monitor series; Admin › System Health shows the same pair on the manager node.

**Access:** any signed-in user, or an approved agent's token.

**Response:** `{"ok": true, "anon_requests_per_min": <n>, "anon_refused_per_min": <n>}`

---

### `GET /api/history`
Returns historical time-series data used to draw dashboard charts. The time window and resolution are controlled by the server's configured history settings.

**Parameters:**
- `?agent=<agent_id>` — return history for one specific agent (full host metric set).
- `?fleet=llama`, `?fleet=lms`, or `?fleet=vllm` — return aggregated history for all agents of that provider type (CPU/RAM/GPU values are aggregated across every agent of that type).

---

### `GET /api/history/hosts`
Returns history for every host at once, one list of rows per host name. The Dashboards › All hosts page uses it.

**Parameters:**
- `?fields=<name,name,…>` — up to 8 history field names, such as `cpu_total`, `ram_percent`, `disk_root_pct`, `net_recv` or `io_write` (these five are the default). An unknown name, or more than 8, returns `400`.
- `?since_minutes=<n>` — how far back to read.
- `?max_rows=<n>` — the most rows per host; longer lists are thinned evenly, keeping the first and last row.

**Response:** `{"hosts": {"<hostname>": [{"ts": "<ISO time>", "<field>": <value>, …}, …]}}`, rows oldest first. `{"hosts": {}}` when no alarm engine is set up.

**Access:** any signed-in user. Agent tokens are not accepted.

---

### `GET /api/alert`
Returns the current active alert count and the highest severity level in effect. Used by the dashboard header to show the alert badge.

---

### `GET /api/config`
Returns the current polling interval and basic server configuration the frontend needs to self-configure (for example, which provider tabs to show).

**Response fields (polling):** `poll_interval` (effective seconds), `interval_mode` (`auto` | `manual`), `interval_override` (manual seconds or `null`), `interval_reason` (why auto picked its cadence, e.g. `llama awake`, `LMS active`, or `idle`), `poll_interval_idle` and `poll_interval_active` (the configured `[manager] poll_interval` / `fast_poll_interval`).

---

### `POST /api/config/interval`
Updates the dashboard polling interval for every viewer.

**Body:** `{"mode": "auto"}` or `{"mode": "manual", "value": <seconds 5–300>}` (values are clamped; agents sample every 5 s).

---

## LLM Control (llama.cpp)

These endpoints control the llama.cpp inference server running on the GPU host. All of them are proxied transparently through the Manager to the appropriate agent; you do not need to know which agent is handling a request.

### `GET /api/llama-state`
Returns whether the llama.cpp server is currently `awake` or `sleeping`.

**Parameters:** `?agent=<agent_id>` — query a specific agent rather than the default.

---

### `GET /api/llama-state/stream`
Opens a Server-Sent Events (SSE) stream that pushes a new event each time the llama.cpp server changes state (awake ↔ sleeping) or loads a different model. Stays open until the client disconnects.

**Parameters:** `?agent=<agent_id>`

---

### `GET /api/llm/models`
Lists all model files available on the GPU host's model storage path.

---

### `POST /api/llm/load`
Instructs the llama.cpp server to load a specific model. The server will unload any currently loaded model first.

**Body:** `{"model": "<model_id>"}`

---

### `POST /api/llm/unload`
Unloads the currently active model from the llama.cpp server without stopping the server process.

---

### `GET /api/llm/config`
Returns the llama.cpp server configuration (context window size, GPU layer count, thread count, and other runtime parameters) for the currently active model. There is no query-param variant for reading another model's saved config — use `GET /api/llm/profiles` to see all saved profiles, or `POST /api/llm/config` to write one.

---

### `POST /api/llm/config`
Saves the llama.cpp server configuration. The saved values are applied the next time the server loads that model.

**Body:** A JSON object containing the configuration fields to save (context size, GPU layers, threads, etc.).

The configuration is stored in INI format. Key names correspond to llama-server command-line flags: `--ctx-size`, `--gpu-layers`, `--threads`, `--batch-size`, `--parallel`, etc. Retrieve the current config with `GET /api/llm/config` to see available keys.

---

### `DELETE /api/llm/config/<model_id>`
Deletes the saved configuration for the named model, reverting it to defaults on next load. On success the manager also drops the model's saved profiles for that host and its display name when no other host lists the model (#1009).

---

### `GET /api/llm/server/status`
Returns whether the llama.cpp server process is currently running.

---

### `POST /api/llm/server/start`
Starts the llama.cpp server process.

---

### `POST /api/llm/server/stop`
Stops the llama.cpp server process.

---

### `POST /api/llm/server/restart`
Stops then starts the llama.cpp server in one call.

---

### `POST /api/llm/server/wake`
Wakes a sleeping llama.cpp server. The server enters a low-power sleep state after an idle timeout; this call brings it back to the active (ready-to-infer) state.

---

### `GET /api/llm/server/log/tail`
Returns the most recent lines from the llama.cpp server log.

---

### `GET /api/llm/server/log/stream`
Opens an SSE stream that tails the llama.cpp server log in real time. Each event contains one or more new log lines.

---

### `POST /api/llm/download`
Starts an asynchronous download of a model file from HuggingFace. Progress is delivered via `/api/llm/download/stream`.

**Body:** `{"repo": "<huggingface-repo-id>", "file": "<filename>"}`

---

### `POST /api/llm/download/cancel`
Cancels an in-progress model download.

---

### `GET /api/llm/download/stream`
Opens an SSE stream reporting download progress (bytes downloaded, speed, estimated time remaining). The stream closes when the download completes or fails.

---

### `POST /api/llm/build`
Starts an asynchronous build of the llama.cpp binary from source. Progress is delivered via `/api/llm/build/stream`.

---

### `GET /api/llm/build/stream`
Opens an SSE stream reporting build progress and compiler output. The stream closes when the build completes or fails.

---

### `GET /api/llm/builds`
Lists the llama.cpp builds installed on the llama agent's host: folder, backend, version and commit, whether each one runs, its note, and which one is active. The list is kept from the last scan; add `?rescan=1` to search again. Nothing on the host is changed.

---

### `POST /api/llm/builds/activate`
Admin only. Body `{"path": "<llama-server path from the list>"}`. Checks that the build runs, points the llama-server service at it with the same settings, restarts it and waits up to 120 seconds for it to answer, then saves it as `LLAMA_BIN`. If it does not start, the previous build is put back. Refused while a benchmark, tuning run or update is running. Returns `ok`, or `rolled_back` / `restored` with the reason and the last server log lines.

---

### `GET /api/llm/cache`
Lists model files currently held in the local model cache on the GPU host.

---

### `POST /api/llm/cache/prune`
Removes cached model files that are not referenced by any saved configuration or active load, freeing disk space.

---

### `POST /api/llm/cache/rm`
Removes a specific file from the model cache.

**Body:** `{"path": "<cache-relative-path>"}`

---

### `GET /api/llm/hf-trending`
Returns the current HuggingFace trending models list, useful for discovering new models to download.

---

### `GET /api/llm/aliases`
Returns the saved model name aliases (human-readable short names mapped to model IDs).

---

### `POST /api/llm/aliases`
Creates or updates a model name alias.

**Body:** `{"model_id": "<id>", "alias": "<short name>"}`

---

### `DELETE /api/llm/aliases/<model_id>`
Removes the alias for the specified model.

---

### `POST /api/benchmark/run`
Starts a benchmark run against the currently loaded model. The benchmark measures prompt processing throughput (tokens/sec) and generation throughput at various context sizes. Results are streamed via `/api/benchmark/stream`.

With `?provider=vllm` it starts `vllm bench serve` on the picked vLLM host (body `{model, switches}`); `/api/vllm/bench/*` remain as direct proxies.

**Several builds (llama.cpp):** add `"builds": ["<llama-server path>", ...]` (paths from `GET /api/llm/builds`, up to 8) to run the same benchmark with each build's own `llama-bench` in turn. The server is not restarted. Leave it out to use the active build. A path that is not in the list or does not run answers 400. The stream then sends `build_start` `{build, path, index, total}` before each build, and every per-model event carries `build`, `build_path` and `stored_run_id`: the first build keeps the run id, later builds are stored as `<run id>-2`, `<run id>-3` and so on, so each build has its own history row.

---

### `GET /api/benchmark/stream`
Opens an SSE stream reporting live benchmark progress (current context size being tested, intermediate results). The stream closes when the benchmark finishes or is cancelled.

---

### `GET /api/benchmark/results`
Returns all saved benchmark results for all models: one entry per model and build. `build_name` names the llama.cpp build of a run over several builds; empty otherwise.

---

### `POST /api/benchmark/store`
Saves a benchmark result to persistent storage.

**Body:** A benchmark result object as returned by the benchmark stream. `build_name` (optional) saves it as that build's result; a later save for the same model and build replaces it.

---

### `DELETE /api/benchmark/results/<model_id>`
Deletes all saved benchmark results for the specified model. `?build=<name>` deletes only that build's result.

---

### `GET /api/benchmark/models`
Returns the list of models that have at least one saved benchmark result.

---

### `POST /api/benchmark/perf-mode`
Switches the GPU host between performance and power-save operating modes during benchmarking.

**Body:** `{"mode": "performance"}` or `{"mode": "powersave"}`

---

### `POST /api/benchmark/cancel`
Cancels an in-progress benchmark run.

---

### Live benchmark (`speed-bench` against the running server)

The routes below drive the Benchmark tool's **Live** mode: the agent runs llama.cpp `speed-bench` against the model already loaded in `llama-server` — or, with `?provider=lms` (and an optional `&agent=<id>`), in LM Studio on that host — and stores the result on the manager. Offline (`llama-bench`) results stay under `/api/benchmark/results`. Every live route, `/api/benchmark/stream`, `/api/benchmark/cancel` and the `/api/llm/autotune/*` routes take the same `provider` query parameter (`llama` by default; `lms` for LM Studio); `POST` bodies may carry `provider` instead. Any other value answers 400.

### `GET /api/benchmark/live/preflight`
Proxies the selected llama agent's readiness check: server up, bench runtime installed, available bench sets and their categories.

---

### `POST /api/benchmark/live/setup`
Installs the bench runtime on the selected agent (pinned `speed-bench` script in its own venv) and prefetches the requested bench sets.

**Body:** `{"prefetch": ["qualitative"]}`

---

### `POST /api/benchmark/live/run`
Starts a live run on the selected agent. Progress streams over `/api/benchmark/stream`; the agent stores the finished document through `/api/benchmark/live/store`.

**Body:** `{"model_id": "...", "bench": "qualitative", "concurrency": [1, 2, 4], "osl": 256, "limit": 20, "timeout_s": 600, "baseline_run_id": "...", "builds": ["<llama-server path>", ...]}` (fields beyond `model_id` are optional).

`builds` (llama.cpp only, admin only — a non-admin gets 403 `switching builds needs an admin`): the server switches to each listed build, loads the model and runs the same settings, then switches back to the build that was active at the start, also after a failure or a cancel. Stream events: `build_start` `{build, path, index, total}`, `build_failed` `{build, stage, error}` when a build cannot be used (the run goes on with the next one), and `switch_back` `{ok, error}` at the end. Each `model_done` carries `build`, `build_path` and `stored_run_id`, the id that build's result is stored under. Autopilot (fleet) jobs ignore `builds`. If the agent restarts in the middle of the run, it switches the server back to the starting build and reloads the starting model when it comes back up.

---

### `POST /api/benchmark/live/store`
Agent-only (machine bearer token): saves a finished live-run document. Keeps 50 runs per model and agent; pinned baselines survive pruning.

---

### `GET /api/benchmark/live/runs`
Lists stored runs for the selected agent (newest first, baselines always included).

**Query:** `model_id` (optional filter), `agent_id` (optional; defaults to the selected llama agent)

`gen_spread` — the run's decode-speed spread `{n, min, p25, p50, p75, max}`, or null for runs stored before it was recorded.

`build_name` — the name of the llama.cpp build the run used, for runs over several builds; empty otherwise.

---

### `DELETE /api/benchmark/live/runs`
Deletes the selected agent's stored runs (baselines kept).

---

### `GET /api/benchmark/live/runs/<run_id>`
Returns one run: `meta` (row) and `run` (the full document with per-level results). `run.conditions` holds the run's recorded conditions (absent for runs stored by older agents).

---

### `POST /api/benchmark/live/runs/<run_id>/baseline`
Pins the run as the baseline for its model and agent (unpins the previous one).

---

### `DELETE /api/benchmark/live/runs/<run_id>`
Deletes one stored run.

---

### `GET /api/benchmark/live/latest`
Newest successful live run per model for one agent — the source of the **Live bench** section on model cards.

**Query:** `agent_id` (optional; defaults to the selected llama agent)

**Returns:** `{"ok": true, "agent_id": "...", "models": {"<model_id>": {"run_id", "ts", "bench", "gen_tps", "ppt_tps", "latency_s", "wh_per_ktok", "hostname"}}}`

`gen_spread` — the run's decode-speed spread `{n, min, p25, p50, p75, max}`, or null for runs stored before it was recorded.

---

### `GET /api/benchmark/live/speed`
Newest successful live run per **agent** for one model, sorted by decode speed — the measured speed table the Model Autopilot ranks hosts with.

**Query:** `model_id` (required)

**Returns:** `{"ok": true, "model_id": "...", "hosts": [{"agent_id", "hostname", "run_id", "ts", "bench", "gen_tps", "ppt_tps", "latency_s", "accept_rate", "wh_per_ktok", "llama_build"}]}`

`gen_spread` — the run's decode-speed spread `{n, min, p25, p50, p75, max}`, or null for runs stored before it was recorded.

---

### `GET /api/benchmark/live/hosts`
Lists approved llama agents for a model with a `loaded` flag (online, model loaded, not sleeping).

**Query:** `model_id` (required)

---

### `POST /api/benchmark/live/fleet`
Runs the same live benchmark on every host that has the model loaded, in parallel, and ranks the results.

**Body:** `{"model_id": "...", "agents": ["<agent_id>", ...], "config": {...}}` (`agents` optional = every loaded host; `config` = a `/api/benchmark/live/run` body without `model_id`)

**Returns:** `{"ok": true, "job_id": "..."}`

---

### `GET /api/benchmark/live/fleet/<job_id>`
Job status: per-host state and metrics plus a `ranking` by decode t/s.

---

### `POST /api/benchmark/live/fleet/<job_id>/cancel`
Cancels the job on every host still running.

---

### `GET /api/benchmark/live/baselines`
Pinned-baseline watcher snapshot: each baseline's last check, the nightly schedule and the primary agent.

---

### `POST /api/benchmark/live/baselines/recheck`
Re-runs a pinned baseline now (all of them when `run_id` is omitted). Audited.

**Body:** `{"run_id": "..."}` (optional)

---

### `GET /api/benchmark/live/baselines/checks`
Check history for one baseline.

**Query:** `run_id` (required)

---

### `GET /api/llm/draft-candidates`
Finds a small draft model on Hugging Face for speculative decoding with the given model. **Query:** `model_id` (required), `max_bytes` (optional, largest file to offer) and `refresh=1` (optional, look again instead of using the saved list; a list less than 60 seconds old is still used). Returns `candidate` (`repo`, `file`, `size_bytes`, `params_b`) or `null`, with the `reason`, `error` and `cached`. One saved list per model serves every `max_bytes`.

**Access:** any signed-in user

---

### `POST /api/llm/autotune/run`
Starts the Auto-Tune context wizard, which automatically finds the largest context window size the currently loaded model can sustain within GPU memory. Progress is streamed via `/api/llm/autotune/stream`.

**Several builds (llama.cpp):** add `"builds": ["<llama-server path>", ...]` (paths from `GET /api/llm/builds`, up to 8) to tune each model with each build's own programs in turn; this also works for a Quality guard run (`"mode": "quality"`). The server is not restarted. A path that is not in the list or does not run answers 400. The stream sends `build_start` `{build, path, index, total}` before each build, and every per-model event carries `build`, `build_path` and `stored_run_id` (the id that build's history row is stored under, as for the offline benchmark).

---

### `GET /api/llm/autotune/stream`
Opens an SSE stream reporting Auto-Tune progress (context sizes being probed, memory readings, pass/fail results).

---

### `GET /api/llm/autotune/stream-info`
Returns metadata about the current or most recent Auto-Tune run without opening a stream.

---

### `POST /api/llm/autotune/cancel`
Cancels an in-progress Auto-Tune run.

---

### `GET/POST /api/llm/server/svcconfig`
Reads (GET) or writes (POST) the llama-server systemd unit's `ExecStart` arguments directly, for flags not exposed through `/api/llm/config`. POST daemon-reloads the unit and can restart it.

**Access:** POST requires the admin role and a JSON body (`Content-Type: application/json`).

**Body (POST):** A JSON object of `ExecStart` argument overrides.

---

### `.../stream-info` — direct-SSE handoff endpoints
Several of the SSE endpoints above have a sibling `.../stream-info` route that mints a short-lived HMAC-signed token and returns the direct agent stream URL instead of opening the stream itself: `GET /api/llm/server/log/stream-info`, `GET /api/llm/download/stream-info`, `GET /api/llm/build/stream-info`, `GET /api/llm/autotune/stream-info`, and `GET /api/llama-state/stream-info`. The browser uses the returned URL to connect straight to the agent, bypassing the Manager's own SSE proxy pool; when the direct path isn't usable (agent down, no direct port, or a mixed-content HTTPS page) the response signals the browser to fall back to the proxied `.../stream` endpoint instead.

**Response:** `{"ok": true, "url": "<agent-direct-url>?token=<token>", "expires_in": <seconds>}` on success, or `{"ok": false, ...}` when direct streaming isn't available.

`/api/llama-state/stream-info` is the exception: it returns `{"enabled": true, "url": ...}` or `{"enabled": false}`, with no `expires_in`.

---

## LM Studio

These endpoints control and monitor the LM Studio server running on the Apple Silicon host.

### `GET /api/lmstudio/metrics`
Returns the current LM Studio status, including which model is loaded, active requests, memory usage, and server health.

---

### `GET /api/lmstudio/models`
Lists all models available in LM Studio's model library.

---

### `GET /api/lmstudio/server/status`
Returns whether the LM Studio server process is running.

---

### `POST /api/lmstudio/server/start`
Starts the LM Studio server.

---

### `POST /api/lmstudio/server/stop`
Stops the LM Studio server.

---

### `POST /api/lmstudio/server/restart`
Stops then starts the LM Studio server in one call.

---

### `GET /api/lmstudio/server/log`
Returns recent log output from the LM Studio server.

---

### `POST /api/lmstudio/load`
Instructs LM Studio to load a specific model. Load options LM Studio's native API accepts may be passed alongside (`context_length`, `eval_batch_size`, `parallel`, `flash_attention`, `offload_kv_cache_to_gpu`, `speculative_draft_*`, …); saved load preferences for the model on that host (see below) fill in every key the body leaves unset. `"reload": true` unloads the model's instances first so the options take effect.

**Body:** `{"model": "<model_id>", "reload": false, "context_length": 32768}`

The target agent is resolved as for `/api/lmstudio/unload` below: `?agent=`, else the pin, else an agent that serves or lists the model, else the primary.

---

### `GET /api/lmstudio/load-prefs`
Saved load preferences (the load options an Autotune applied) for the selected LM Studio agent: `?model=<id>` returns `{prefs: {config, note, ts} | null}`, without it `{models: {<model_id>: {...}}}`.

### `PUT /api/lmstudio/load-prefs`
Saves load preferences for one model on the selected agent; only the native load option keys are accepted, values are typed.

**Body:** `{"model": "<model_id>", "config": {"flash_attention": true, "parallel": 2}, "note": "tuned 2026-09-22"}`

### `DELETE /api/lmstudio/load-prefs?model=<id>`
Forgets the saved load preferences for that model on the selected agent.

---

### `POST /api/lmstudio/unload`
Unloads a model from LM Studio. Load and unload go to the agent selected with `?agent=`, else the model's pinned agent, else an approved agent that serves or lists the model, else the primary.

**Body:** `{"model": "<model_id>"}`

---

### `POST /api/lmstudio/download`
Starts a model download within LM Studio.

**Body:** `{"model": "<model_id>"}`

---

## vLLM Control

These endpoints control the vLLM inference server, mirroring the llama.cpp control surface above.

### `GET /api/vllm/metrics`
Returns the latest vLLM sample for the default (or `?agent=`) vLLM agent. The `vllm` block has `state` (`running`, `starting`, `stopping`, `stopped` or `down`), `port` and a `settings` block:

| Field | Meaning |
|---|---|
| `settings_source` | `detected` (there is something to save), `saved` or `default` |
| `api_url` | Address the agent uses for vLLM |
| `unit` | Service name; blank when that service is not loaded |
| `unit_state` | `active`, `inactive`, `failed` or `none` |
| `start_failing` | The service has not answered yet and systemd has restarted it at least twice |
| `model` | Model the server lists, else the one found in its start command |
| `container` | vLLM runs in a container |
| `controllable` | The agent can start and stop the server |
| `control_reason` | Why it cannot; blank when it can |
| `needs_key` | The server asks for an API key |
| `key_set` | The agent has a key to send (the key itself is never returned) |
| `key_note` | What to do when `VLLM_API_KEY` is set but not sent to this server, or that the agent is checking the server again; blank otherwise |
| `rechecking` | `true` while the agent checks the server again after a lost connection and sends no key; left out otherwise |
| `config_file` | File named by vLLM's `--config`, if any |
| `unit_user` / `agent_user` | User the service runs as, and the agent's user |
| `helper_update` | The root helper needs an update to control this service |
| `root_update_cmd` | The one-time update command, or a sentence for a binary tarball install |
| `install_type` | `script`, `package` or `binary` |

---

### `GET /api/vllm/models`
Returns the models the running vLLM server lists (`{data: [...]}`, with `error` when it cannot be asked or needs an API key).

---

### `GET /api/vllm/server/status`
Returns the `systemctl status` text of the vLLM service (`{ok, output}`).

---

### `POST /api/vllm/server/start`
Starts the vLLM server process.

---

### `POST /api/vllm/server/stop`
Stops the vLLM server process.

---

### `POST /api/vllm/server/restart`
Stops then starts the vLLM server in one call.

---

### `GET /api/vllm/server/log`
Returns the most recent lines from the vLLM server's journal.

---

### `GET /api/vllm/log/stream`
Opens an SSE stream that tails the vLLM server log in real time.

---

### `GET/POST /api/vllm/server/svcconfig`
Reads (GET) or writes (POST) the vLLM systemd unit's `ExecStart` arguments — the vLLM equivalent of `/api/llm/server/svcconfig`.

**GET reply:** `{ok, binary, args, editable, reason}`. `binary` is the program with its positional arguments; `args` is a list of `{flag, value, bool}` (`positional: true` marks a value that has no flag). Secret values read `********`. When `editable` is false, `reason` says why and a POST is refused. When the command cannot be read, the reply is `{ok: false, error}`.

**Access:** POST requires the admin role and a JSON body (`Content-Type: application/json`).

**Body (POST):** `{"binary": "...", "args": [...], "restart": <bool>}`. A value left as `********` keeps the stored one. A refused write returns `{ok: false, error}`.

---

### `POST /api/vllm/settings/save`
Writes the settings the agent detected for vLLM into its `agent_config.yaml`, for the default (or `?agent=`) vLLM agent. The API key is never written.

**Access:** admin role. **Body:** none needed; any body is ignored.

| Status | Reply |
|---|---|
| 200 | `{ok: true, saved: {...}, settings_source}`; `saved` holds the keys written, out of `VLLM_API_URL`, `VLLM_SYSTEMD_UNIT` and `VLLM_ENABLED` |
| 403 | `{ok: false, error: "admin role required", role_denied: true}` |
| 409 | `{reason: "not-detected", detail}`: there is nothing detected to save |
| 500 | `{error}`: no agent config is loaded, or it cannot be written |
| 502 | The agent could not be reached |
| 503 | vLLM is not enabled on the agent, or no vLLM agent is set |

---

### `POST /api/vllm/lora/load`
Loads a LoRA adapter into the running vLLM server.

**Body:** LoRA load parameters (adapter path/name); passed through to the agent.

---

### `POST /api/vllm/lora/unload`
Unloads a LoRA adapter from the running vLLM server.

**Body:** LoRA unload parameters; passed through to the agent.

---

### vLLM Auto-Tune
vLLM auto-tune is driven through `/api/llm/autotune/{preflight,run,stream,stream-info,cancel,status}?provider=vllm`, with the same body and events as the LM Studio tuner (`model_ids`, `objective`, `dims`, `apply`, `gpu_memory_utilization`).

---

### `POST /api/vllm/bench/run`
Starts a `vllm bench serve` benchmark run against the currently loaded model. Progress is streamed via `/api/vllm/bench/stream`.

---

### `GET /api/vllm/bench/stream`
Opens an SSE stream reporting vLLM benchmark progress.

---

### `POST /api/vllm/bench/cancel`
Cancels an in-progress vLLM benchmark run.

---

### `POST /api/vllm/terminal/create`
Opens an SSH shell session to the vLLM host, mirroring `/api/lms/terminal/create`. Returns a session ID used with the shared `/api/terminal/*` endpoints below.

---

## Inference Gateway

An OpenAI-compatible chat/completions gateway that fans requests out to whichever backend provider (llama.cpp, LM Studio, or vLLM) is serving the requested model. Requests authenticate either with a bearer token from `[manager.gateway].api_keys`, or with a normal dashboard session cookie.

### `POST /api/gateway/v1/chat/completions`
OpenAI-compatible chat completion. The target provider is resolved from the request body's `model` field: a model pin wins first, then the live model index built from each provider's `/models` listing, then a `llama` fallback if the model is unrecognized. Within the resolved provider, the host is picked in the order: model pin, then an explicit `?agent=`, then hosts that have the model loaded, then the least busy host. Later turns of a conversation go back to the host that answered the first turns while it is healthy and no busier than the others. A host that just failed is tried last for `cooldown_s` seconds. Pool round-robin only decides between hosts that are otherwise equal. A pin therefore overrides an explicit `?agent=`; the gateway logs when that happens. (The dashboard's own proxy routes surface the same condition as an `X-Routing-Override: pin` response header; the gateway does not set it.) Supports `"stream": true` for SSE responses.

A miss against a cold or stale model index kicks off a background refresh and waits up to 5 s for it to land before falling back to `llama`; the refresh itself is single-flight, so concurrent completions and `GET /api/gateway/v1/models` calls share one in-flight fan-out rather than each triggering their own.

Every completion, streamed or not, takes one of the manager's live connection slots until its answer ends. The number of slots is `[manager].http_threads` minus `[manager].stream_reserve_threads`, shared with the dashboard's live updates. When none is free, the answer is `503` with a `Retry-After` header.

Successful non-streaming responses carry an `X-Proxied-To: <agent_id prefix>@<hostname>` header identifying which agent actually served the request; streaming responses carry the same header on the initial SSE response.

For a streamed answer, a host that has not sent its first token within `first_token_timeout_s` seconds is skipped and the next host is tried; the last host waits the full `read_timeout_s`. When every host timed out, the answer is `504` with `{"error": {"message": "upstream timeout", "type": "timeout", "code": 504}}`.

If a streamed answer is cut off after it started (the host goes quiet for longer than `stall_timeout_s`, drops the connection, or the stream reaches the manager's lifetime limit), the stream ends with one error event and no `data: [DONE]` after it:

```
data: {"error": {"message": "upstream stalled", "type": "upstream", "code": 502}}
```

The message is `upstream stalled`, `upstream dropped` or `stream lifetime exceeded`.

---

### `POST /api/gateway/v1/completions`
OpenAI-compatible legacy completion endpoint. Same provider-resolution and `X-Proxied-To` behavior as `/api/gateway/v1/chat/completions`.

---

### `GET /api/gateway/v1/models`
Returns the merged OpenAI-style model list (`{"object": "list", "data": [...]}`) across every gateway-enabled provider's pool (currently `llama`, `lms`, `vllm`).

---

### Per-provider gateway twins
Every gateway-enabled provider also gets its own fixed-provider mirror of the three routes above, skipping model-based provider resolution: `POST /api/gateway/<provider>/v1/chat/completions`, `POST /api/gateway/<provider>/v1/completions`, and `GET /api/gateway/<provider>/v1/models`, for `<provider>` in `llama`, `lms`, `vllm`.

---

## GPU Report Card

Runs a standardized benchmark ("report card") against a reference model on a chosen agent/provider, to produce comparable tokens/sec and $/Mtok numbers across hardware. Report card jobs run asynchronously and stream progress over SSE, similar to the benchmark endpoints in the LLM Control section.

### `GET /api/reportcard/preset`
Returns the report card's fixed run parameters: `preset_version`, `gen_tokens`, `reps`, the supported `providers`, the configured `price_kwh`, and the list of reference `models` (`{"key", "label"}`) available for standard runs.

---

### `POST /api/reportcard/run`
Starts a report card run. In standard mode, first checks whether the reference model is ready on the target agent — if a confirmation or download is needed, returns that status instead of starting the job; the caller resubmits with `confirm_vllm`/`confirm_download` set to proceed.

**Body:** `{"agent": "<agent_id>", "provider": "llama"|"lms"|"vllm", "mode": "standard"|"custom", "model": "<model_id>" (custom mode), "model_key": "<reference key>" (standard mode), "price_kwh": <number> (optional), "confirm_vllm": <bool>, "confirm_download": <bool>, "builds": ["<llama-server path>", ...] (optional)}`

`price_kwh` must be 0 or more; anything else answers 400 `invalid price_kwh`. Without it, the configured price is used, and a bad one answers 400 `invalid price_kwh in the config`.

`builds` (llama provider only, admin only — a non-admin gets 403 `switching builds needs an admin`; up to 8): the server switches to each listed build, runs the card and stores one card per build, then switches back to the build that was active at the start. The stream's `progress` events add the phases `build_start` `{build, path, index, total}`, `build_failed` `{build, error}` and `switch_back` `{ok, error}`. The final `done` carries `cards` (one per build) and `card` (the last one); `error` and `cancelled` carry the `cards` stored so far. Each card's result names its build in `build_name` and `build_path`. If the agent or the manager restarts in the middle of the run, the server is switched back to the starting build once both are up again.

**Response:** `{"ok": true, "job_id": "<id>"}` once the job is started, or `{"ok": true, "status": "needs_confirm"|"needs_download", ...}` when a precheck blocks the run.

---

### `GET /api/reportcard/models`
Returns the model IDs currently available on a given agent/provider.

**Parameters:** `?agent=<agent_id>&provider=<llama|lms|vllm>` (both required)

---

### `POST /api/reportcard/delete-model`
Deletes a reference model from an agent's local storage/cache. Supported only for `llama` and `lms`.

**Body:** `{"agent": "<agent_id>", "provider": "llama"|"lms", "model_key": "<reference key>"}`

---

### `POST /api/reportcard/cancel/<job_id>`
Cancels an in-progress report card job.

---

### `GET /api/reportcard/stream/<job_id>`
Opens an SSE stream reporting progress for a report card job. Closes when the job emits a `done`, `error`, or `cancelled` event, or after an internal timeout.

---

### `GET /api/reportcard/latest`
Returns the most recent saved report card for an agent/provider pair.

**Parameters:** `?agent=<agent_id>&provider=<llama|lms|vllm>` (both required)

`card.result.conditions` holds the conditions the card ran under, read from the agent's `GET /<provider>/run-conditions?model=<id>` route before the first and after the last repetition (absent when the agent is older than the route).

---

### `GET /api/reportcard/history`
Returns saved report card history, optionally filtered.

**Parameters:** `?agent=<agent_id>`, `?provider=<llama|lms|vllm>`, `?model=<model_id>` — all three required; omitting any returns 400.

---

### `DELETE /api/reportcard/history`
Clears all saved report card history. Backs the Tools launcher's *Clear history* action.

---

### `GET /api/reportcard/recent`
Returns the most recent saved report cards across all agents/providers, trimmed to the fields the Tools launcher's tiles need.

**Parameters:** `?limit=<n>` (default 12, max 100)

**Response:** `{"ok": true, "cards": [{"ts", "agent_id", "provider", "eligible", "result": {"model", "gen_tps", "avg_watts", "usd_per_mtok", "gpu_config"}}, ...]}`

---

## Tools Run Ledger

Cross-tool run history behind the LLM Control → Tools launcher: every completed Report Card, Benchmark, and Autotune run is recorded here, fleet-wide and server-side, so any browser or a closed tab still sees the result.

### `POST /api/tools/runs`
Records one completed tool run. Reachable with a normal dashboard session, or with an approved agent's machine bearer token for the agent's own push path (a machine token may only `POST`; `GET` and `DELETE` return 403 for it).

**Body:** `{"tool": "benchmark"|"autotune", "model_id": "<id>", "provider": "<provider>", "ok": <bool>, "run_id": "<id>", ...}` — `provider` is checked against the registered-provider whitelist; any other body fields are kept as a summary, capped at 24 keys, 200 characters per string, and finite numbers only. A machine-token caller may name its own `agent_id`; a browser request is always attributed to whichever agent the call proxies to. `run_id` is used to de-duplicate the agent's own push against a browser's report of the same run. An optional `conditions` object (the run's hardware, driver, CPU, RAM, OS, server command line, model file identity, context, sampling and start/end GPU snapshot, as the agent records it) is stored in its own column, trimmed to 6 KiB; a duplicate of the same `run_id` fills it in when the first writer lacked it.

---

### `GET /api/tools/runs`
Returns the newest rows across all tools, plus per-tool totals and the newest row per tool.

**Parameters:** `?limit=<n>` (default 100, max 100); optional exact-match filters `?tool=<benchmark|autotune|quality|tower_eval>`, `?model_id=<id>`, `?agent_id=<id>` apply to `runs` only.

**Response:** `{"runs": [...], "totals": {"<tool>": <count>}, "latest": {"<tool>": {...}}}` — each row carries `conditions` (the stored object, or null for runs recorded before it existed).

---

### `DELETE /api/tools/runs`
Clears the run ledger.

---

### `GET /api/tools/activity`
Returns which tools are running right now, fleet-wide — the manager's own proxy record for an in-flight run, confirmed (or expired) against a background probe of the agent's `/<provider>/tools/state`. Backs the run-activity dot on the LLM Control → Tools sub-tab.

---

## Energy & Cost

Rolls up power-draw metrics into cost figures over configurable time windows, using the configured `$/kWh` and cloud comparison pricing.

> **LM Studio token telemetry comes only from the manager's OpenAI gateway proxy** (`/api/gateway/...`). Requests sent directly to an LM Studio server bypass the gateway's usage counters and are invisible to the energy $/Mtok and cloud-savings math — a low or zero savings figure on a direct-traffic setup reflects missing telemetry, not missing savings. The gateway counters reset on manager restart; the hourly accumulator handles that reset without double-counting. Hourly rows are kept forever by default; set `manager.energy.retention_days` to prune old rows.

### `GET /api/energy/summary`
Returns an energy/cost summary for a time window: total energy, local $ cost, and equivalent cloud-provider cost comparison.

**Parameters:**
- `?days=<n>` or `?month=<YYYY-MM>` — select the summary window (mutually exclusive with the default trailing window)
- `?price_kwh=<number>` — override the configured electricity price for this call
- `?cloud_in=<number>` / `?cloud_out=<number>` — override the configured cloud $/Mtok input/output pricing for comparison

Prices must be 0 or more; anything else answers 400.

---

### `GET /api/energy/hourly`
Returns hourly energy/cost data points for charting.

**Parameters:**
- `?days=<n>` or `?month=<YYYY-MM>` — mirrors the summary window
- `?hours=<n>` — trailing-window form used when `days`/`month` are absent (default 168, capped)
- `?agent=<agent_id>` — restrict to one agent

---

## Model Autopilot

Automates placement of model entries across the agent pool — deciding which host(s) should serve which model, proposing changes, and (optionally) applying them. All autopilot endpoints require an admin session.

### `GET /api/autopilot`
Returns the current autopilot state, any pending proposals, the last plan timestamp, and per-entry status.

**Access:** [Admin]

**Response:** `{"state": <state document>, "proposals": [...], "last_plan_ts": <epoch seconds>, "entry_status": {...}}`

---

### `PUT /api/autopilot`
Replaces the autopilot state document. The submitted document is validated before being saved — invalid entries are rejected with a 400 and an error message.

**Access:** [Admin]

**Body — state document:**
```json
{
  "enabled": true,
  "entries": [
    {
      "model": "<model_id>",
      "provider": "llama",
      "placement": "auto",
      "failover": "semi",
      "priority": 100,
      "min_replicas": 1,
      "max_replicas": 1,
      "size_mb": 8192,
      "autoscale": {"target_saturation": 0.75, "up_window_s": 120, "down_window_s": 900}
    }
  ],
  "hosts": {}
}
```
- `provider`: `llama`, `vllm`, or `lms`
- `placement`: `"auto"` or a specific agent id
- `failover`: `"semi"` (propose, wait for apply) or `"auto"` (apply automatically)
- `min_replicas` / `max_replicas`: replica bounds; `max_replicas > min_replicas` enables `autoscale`
- `autoscale`: `target_saturation` above 0 and at most 1; `up_window_s` and `down_window_s` from 30 to 1200 seconds. Missing fields take the defaults shown; other values return 400
- `size_mb`: optional explicit model size override used for placement sizing
- `hosts`: reserved; any submitted value is currently ignored (idle sleep is llama-server's own `--sleep-idle-seconds`, not autopilot-managed)

---

### `POST /api/autopilot/proposals/<pid>/apply`
Applies a pending proposal (executes the placement/pool/pin changes it describes). Returns 409 with `{"error": "<message>"}` when Autopilot is still busy after 2 seconds, for example loading a model.

**Access:** [Admin]

---

### `POST /api/autopilot/proposals/<pid>/dismiss`
Dismisses a pending proposal without applying it. Returns 409 with `{"error": "<message>"}` when Autopilot is still busy after 2 seconds, for example loading a model.

**Access:** [Admin]

---

### `POST /api/autopilot/tick`
Manually triggers one reconciler tick (observe current state, replan, refresh proposals) outside of its normal schedule. Returns 409 with `{"error": "<message>"}` when Autopilot is still busy after 2 seconds, for example loading a model. It also returns 409 while Autopilot is still reading model sizes, for example just after the manager starts.

**Access:** [Admin]

---

## Agent Management

These endpoints manage the pool of monitoring agents. Most are **[Admin]** only. A small number are called internally by agents themselves (marked "Agent-facing") and are not intended for manual use.

### `GET /api/agents`
Returns the list of all registered agents with their status, capabilities, and last-seen timestamp, plus `manager_version` and `collect_interval_s` (the configured metrics-collection interval), plus `enrollment_secret_required` (whether new machines must send the enrollment secret), `ca_fingerprint` (SHA-256 of the manager's CA certificate, `sha256:` prefix) and `manager_https_url` (blank when manager TLS is off).

**Access:** [Admin]

---

### `POST /api/agents/register`
Registers a new agent with the Manager. Called automatically by the agent on first start; not a UI-facing endpoint. For a re-registration (same hostname + OS as an existing approved or disabled record), the agent must present its prior bearer token or its `fingerprint` body field to re-authenticate. Records last written by an agent older than `v2026.08.16-1` re-authenticate with the bearer token only. A registration that only shares its hostname with records still waiting for approval is accepted as a new waiting record when it comes from a different address; from the same address it gets the waiting record's id back and no new row. The Admin › Agents row shows the address each one came from. A machine the Manager has never seen is accepted only while enrollment is open (see `POST /api/agents/enrollment`); otherwise the reply is `503` with a `Retry-After` header and the agent simply tries again later. When `[manager.agents].enrollment_secret` is set, a machine the Manager does not already know must send it in the `X-Enrollment-Secret` header; otherwise the reply is `403` with `code: enrollment_secret` and nothing is recorded. Approved agents registering again with their token or fingerprint do not need it.

**Limits:** the body may be at most 64 KB, text fields have length limits and `image_gen_port` must be a whole number from 1 to 65535 (`400` otherwise); at most 6 registrations per minute per source address (`429`); at most 100 registrations waiting for approval in total and 10 per source address (`429`). Waiting registrations that have not registered again for 7 days are removed by an hourly sweep; an agent whose record was removed registers again on its own.

**Access:** (Agent-facing)

---

### `GET /api/agents/list-by-provider`
Returns agents grouped by provider type (llama, lms, vllm). Available to all authenticated users, including operators, so the agent picker in the dashboard works regardless of role.

---

### `GET /api/agents/hosts`
Lists every approved host, including hosts without an LLM server, with its providers, whether it is online and the seconds since it last reported. Available to all signed-in users, including operators.

**Response:** `{"hosts": [{"agent_id", "hostname", "providers": [...], "online": true|false, "age_s": <seconds>|null}, …]}`, sorted by host name.

---

### `GET /api/agents/<agent_id>/system`
Returns the latest system reading of one approved host, whether or not it runs an LLM server. For a host that runs llama.cpp, LM Studio or vLLM, the reading comes from that server's latest report. `online` is true while any of the host's reports is recent, and `age_s` is the age of the newest one. Available to all signed-in users, including operators. Unknown or unapproved hosts return 404.

**Response:** `{"agent_id", "hostname", "online": true|false, "age_s": <seconds>|null, "sample": {…}}`. `sample` is empty until the host has reported.

---

### `GET /api/agents/whoami`
Allows an agent to look up its own registration record using its bearer token. Not a UI-facing endpoint.

**Access:** (Agent-facing)

---

### `POST /api/agents/heartbeat`
Receives a heartbeat from an agent, updating its last-seen timestamp and returning configuration updates (such as a new ingest URL or TLS bundle). Called automatically every 60 seconds by each agent. The body's `ts` (the agent's UTC wall clock, stamped just before the request is sent) is compared with the manager's clock and kept as `last_heartbeat_data.clock_skew_s` (agent minus manager, seconds); the Forecast sampler pushes it as the per-agent `forecast/agent_clock_skew_s` series behind the Agent health check's clock findings. The body may carry `csr_pem` (a certificate signing request made by the agent); the certificate in the reply is then issued for that key and no private key is sent.

**Access:** (Agent-facing)

---

### `POST /api/agents/<agent_id>/approve`
Approves a pending agent, allowing it to start pushing metrics and receive its TLS certificate bundle.

**Access:** [Admin]

---

### `POST /api/agents/<agent_id>/disable`
Disables an approved agent, stopping it from pushing data without removing its registration.

**Access:** [Admin]

---

### `DELETE /api/agents/<agent_id>`
Permanently removes an agent's registration record, every global reference to it, and the model profiles saved under its id (#1009).

**Access:** [Admin]

---

### `POST /api/agents/<agent_id>/role-primary`
Designates the specified agent as the default agent for its provider type. Dashboard requests with no `?agent=` parameter will be routed here.

**Access:** [Admin]

---

### `POST /api/agents/<agent_id>/host-role`
Designates (or clears) the specified agent as the Manager's own host agent — the approved agent running on the same machine as the Manager. Used so agent-derived host metrics and version pills resolve correctly even under Docker, where the Manager can't introspect its own host directly.

**Access:** [Admin]

**Body:** `{"set": true}` (default) or `{"set": false}` to clear.

---

### `POST /api/agents/<agent_id>/collection`
Pauses or resumes metric collection on the specified agent without disabling or removing it.

**Access:** [Admin]

**Body:** `{"enabled": true}` or `{"enabled": false}`

---

### `POST /api/agents/<agent_id>/<provider>-pool`
Controls whether this agent participates in the given provider's load-balancing pool. This is not a fixed path — one route is registered per pool-enabled provider (currently `llama`, `lms`, and `vllm`), so the actual paths are `/api/agents/<agent_id>/llama-pool`, `/api/agents/<agent_id>/lms-pool`, and `/api/agents/<agent_id>/vllm-pool`.

**Access:** [Admin]

**Body:** `{"in_pool": true}` or `{"in_pool": false}`, plus an optional `"position"` (integer index) to place the agent at a specific slot in the pool order.

---

### `POST /api/agents/<agent_id>/hold` · `DELETE /api/agents/<agent_id>/hold`
Puts a host on hold for a set time, or takes it off hold. A new hold records the models the host has loaded at that moment. While a host is on hold, Model Autopilot loads and unloads nothing on it and the gateway sends it no requests. Tower does not wake its server or load a model on it by itself; the insight's own button still does. The models it had loaded still count as placed, so Autopilot does not load them on another host. When a request can only go to held hosts (every host for the provider is on hold, or only a held host had the model loaded), the gateway answers 503 "every <provider> backend is on hold". To free a host's memory, put it on hold first and unload its models after. The hold ends by itself when the time runs out. `GET /api/agents` shows `hold_until` (epoch seconds), `hold_reason` and `hold_loaded` (`{provider: [model ids]}`) for a host on hold, and the host's row in **Admin → Agents** shows when the hold ends. The row's ⋯ menu has **Put on hold…** (a length from 15 minutes to 4 hours and a reason) and **End hold**. On **Admin → Gateway**, a model's status shows how many of its copies are on held hosts.

**Access:** [Admin]

**Body (POST):** `{"minutes": 30, "reason": "mactest run"}`. `minutes` is from 1 to 240; posting again replaces the end time.

**Response (POST):** `{"ok": true, "hold_until": 1765180800.0, "hold_until_iso": "2026-12-08T08:00:00+00:00", "hold_reason": "mactest run"}`. **Response (DELETE):** `{"ok": true, "cleared": true}` (`false` when the host was not on hold).

---

### `POST /api/agents/<agent_id>/cert-bundle`
Delivers a signed TLS certificate bundle to an approved agent. Called automatically during the approval flow; not a UI-facing endpoint.

**Access:** (Agent-facing)

---

### `POST /api/agents/<agent_id>/stream-token`
Issues a short-lived HMAC token that allows the browser to open an SSE stream directly to the agent. EventSource connections cannot carry custom headers, so this token is appended as a query parameter instead. With agent v2026.12.29-1 or later, the stream ends and its link stops working when the user's password is reset, the account is disabled or deleted, or the manager restarts.

**Access:** Admin-gated. Issues a short-lived authentication token for SSE streams.

---

### `GET /api/agents/metrics`
Returns per-agent communication statistics: request counts, error rates, and latency.

**Access:** [Admin]

---

### `GET /api/fleet/<provider>/aggregate`
Returns aggregated metrics across all agents for the specified provider (`llama`, `lms`, or `vllm`). Used by the Overall tab to show GPU utilisation, throughput, and power aggregated across every agent of that provider type. For `vllm`, each row in `agents` also has `state` (`running`, `starting`, `stopping`, `stopped`, `down`), `controllable` and `container`; all three are null for an offline agent, and the last two for an agent without the `settings` block.

---

### `POST /api/agents/<agent_id>/status-check`
Tests connectivity to the specified agent and returns a summary of whether the Manager can reach it.

**Access:** [Admin]

---

### `POST /api/agents/<agent_id>/restart`
Instructs the specified agent to restart its own process.

**Access:** [Admin]

---

### `GET /api/agents/<agent_id>/config-file`
Reads the raw YAML configuration file from the specified agent.

**Access:** [Admin]

---

### `PUT /api/agents/<agent_id>/config-file`
Writes a new YAML configuration file to the specified agent.

**Access:** [Admin]

**Body:** The full YAML content of the config file as a JSON-wrapped string or raw text.

---

### `POST /api/agents/<agent_id>/gpu-device`
Chooses which GPU the agent monitors when its host has more than one. The choice is saved to the agent's config file (a backup is kept) and takes effect after the agent restarts.

**Access:** [Admin]

**Body:** `{"device": "0000:03:00.0"}` — the PCI address of a card from the agent's list, or `""` for automatic (the card with the most memory).

---

### `GET /api/agents/<agent_id>/log/tail`
Returns the most recent lines from the specified agent's log. When the agent's reply is not JSON, the answer is 502 with `{"ok": false, "error": "upstream returned a non-JSON body"}`.

**Access:** [Admin]

---

### `POST /api/agents/global`
Updates global agent settings that apply to all agents (for example, default poll interval).

**Access:** [Admin]

---

### `POST /api/agents/enrollment`
Opens or closes enrollment for new machines. Body `{"action": "open"}` opens enrollment for the configured window (`[manager.agents].enrollment_window_min`, default 15 minutes) or, when it is already open with a timer, adds one more window; `{"action": "close"}` closes it. The reply carries the current `enrollment` state, which `GET /api/agents` also returns: `open`, `until`, `mode`, `window_min` and `source` (`setting`, `startup` or `manual`). In `auto` mode a manual open or close lasts until the next Manager start; in `open` or `closed` mode it stays until changed here or until the mode setting changes. Approved agents registering again and the agent on the Manager's own host are never affected by the window.

**Access:** [Admin]

---

### `GET /api/agents/enrollment-secret`
Returns `{"secret": "...", "set": true|false}` — the value new machines must send to register.

**Access:** [Admin]

---

### `POST /api/agents/enrollment-secret`
Body `{"action": "rotate"}` makes a new secret, writes it to the configuration and applies it at once. Approved agents do not hold the secret and keep working; new installs must use the new value.

**Access:** [Admin]

---

### `GET /api/pki/ca`
Returns the Manager's internal CA certificate (`ca_pem`), its SHA-256 fingerprint (`fingerprint`, `sha256:` prefix) and the Manager's https URL (`https_url`, blank when TLS is off). The agent installer reads this when given `--ca-fingerprint` and refuses a certificate whose fingerprint does not match.

**Access:** (no login)

---

### `GET /api/agent-tarball`
Downloads the agent installation tarball. Used by the Admin tab's self-update flow to push a new agent version.

**(Agent-facing)** Also used directly by the agent installer (`agent/install/install.sh --update`) to fetch the latest agent package; not intended for manual use.

---

### `POST /api/admin/push-ca-to-agents`
Pushes the current internal CA certificate to all approved agents so they can verify Manager HTTPS connections.

**Access:** [Admin]

---

### `GET /api/agents/<agent_id>/status`
No-auth endpoint an agent polls to learn whether it has been approved yet. Returns `{"ok": true, "status": "pending"|"approved"|...}`, and includes the agent's bearer token in the response once approved — but only when the caller re-authenticates as that agent. The caller must present the `X-Agent-Fingerprint` header to receive the token. Agents older than `v2026.09.04-1` do not send it; restart such an agent after approving it and it collects its token when it registers again. Agents older than `v2026.08.16-1` need an update before they can be approved.

**Access:** (Agent-facing, unauthenticated by path — never gated by the login flow)

---

### `GET /api/agents/<agent_id>/log/stream`
Opens an SSE proxy stream of the specified agent's own process log (the agent daemon's log, not a provider's log). Streams bytes verbatim from the agent's `/agent/log/stream`.

**Access:** [Admin]

---
### `GET /api/admin/log/tail`
Returns the last ~50 KB of the Manager's own rotating log as lines (`{"ok": true, "lines": [...]}`; `note` when the file does not exist yet). Backs the View log button on the Manager row of Admin › System Health.

**Access:** [Admin]

---

### `GET /api/admin/log/stream`
SSE `tail -f` of the Manager's own log: one `{"line": ...}` frame per appended line, `{"keepalive": true}` on idle, reopens on rotation. Holds a Manager stream-pool slot and ends at the stream lifetime cap (the browser reconnects).

**Access:** [Admin]

---

### `GET /api/admin/alarm-engine/log/tail`
Admin-gated proxy to the Alarm Engine's management-token `GET /api/alarm/admin/log/tail`. On an engine rejection or transport failure returns 502 with `{"ok": false, "error": <remedy>, "failure": {kind, status, detail, remedy}}` (`kind` is `unauthorized`, `unsupported`, `http`, or `unreachable`).

**Access:** [Admin]

---

### `GET /api/admin/alarm-engine/log/stream`
Admin-gated SSE proxy to the Alarm Engine's `GET /api/alarm/admin/log/stream`; bytes pass through verbatim under the Manager's stream pool and keepalive clock. Same 502 failure shape as the tail proxy when the engine refuses the stream.

**Access:** [Admin]

---

### `POST /api/agents/<agent_id>/self-update`
Triggers an in-place agent self-update: the agent runs its installer with `--update --from-self-update` (git pull, redeploy code, refresh its venv — no systemd unit changes) and streams stdout/stderr back over SSE. On success the agent exits and systemd's `Restart=always` brings the updated code back up.

**Access:** [Admin]

---

### `POST /api/agents/update-all` · `GET /api/agents/update-all`
`POST` starts an Update all run on the manager: every enabled agent that is behind the manager's agent version is updated one at a time, and each must come back on the new version before the next starts. The run keeps going when the browser closes or leaves the page, and it also shows on the Jobs tab. Returns `409` when a run is already going or no agent needs an update.

`GET` returns the running run, or the latest one: `job` (status, progress `state`, final `result`), its output `lines` and `next`. Pass `?after=<next>` to fetch only new lines and `?job=<id>` to read a given run.

**Access:** [Admin]

---

## Remote Data Push

These endpoints receive live data pushed by agents. They are not intended for manual use.

### `POST /api/remote/host-metrics`
Legacy endpoint: receives a host metrics snapshot from an agent. Superseded by `/api/remote/provider-state` but kept for backward compatibility with older agents.

**Access:** (Agent-facing)

---

### `POST /api/remote/provider-state`
Receives the current provider state (llama, LMS or vLLM) from an agent, including model name, slots, throughput, and server state. This is the current primary path for live dashboard updates. **Body:** `{"provider": "llama"|"lms"|"vllm"|"system", "sample": {...}}`. The agent must advertise the provider's capability (403 otherwise); unknown providers answer 404. `system` (#1041) is the live-only bucket pushed by agents that run no inference provider: it feeds the Tower host views and timers but not energy accounting, and needs only the `sysperf` capability.

**Access:** (Agent-facing)

---

### `POST /api/remote/lmstudio`
Receives the LM Studio dashboard payload (model list, server status, active model metrics) from the LM Studio agent.

**Access:** (Agent-facing)

---

### `GET /api/remote/host-metrics/last`
Returns the most recently received host metrics snapshot for the queried agent. Useful for scripts that want the latest values without subscribing to a stream.

**Parameters:** `?agent=<agent_id>`

---

## Terminal

These endpoints provide browser-based terminal access. Each session is isolated and must be explicitly closed when no longer needed.

### `POST /api/terminal/create`
Opens a new PTY (pseudo-terminal) shell session on the Manager host. Returns a session ID used by all other terminal endpoints.

---

### `POST /api/lms/terminal/create`
Opens an SSH shell session to the LM Studio host. Returns a session ID.

---

### `GET /api/terminal/output/<sid>`
Opens an SSE stream delivering terminal output for the session. Each event contains a chunk of terminal bytes (may include ANSI escape sequences).

---

### `POST /api/terminal/input/<sid>`
Sends keystrokes to the terminal session.

**Body:** `{"data": "<characters to send>"}`

---

### `POST /api/terminal/resize/<sid>`
Resizes the terminal window, signalling the running process to reflow output.

**Body:** `{"rows": <int>, "cols": <int>}`

---

### `POST /api/terminal/close/<sid>`
Closes the terminal session and cleans up the PTY process.

---

## OpenClaw Analytics

### `GET /api/openclaw/analytics`
Returns Claude Code session analytics derived from the session log files on the Manager host: token usage, cost trends, tool attribution, daily cost history, velocity metrics, and anomaly detection. Results are cached for a short period to avoid re-parsing all session files on every request.

---

## Dashboard Layout

### `GET /api/layout`
Returns the saved dashboard layout: the Manager page's card order and hidden cards, the Overall tab's card order and pinned cards, the hidden sections and panels of each host page, and the active theme name. Layouts are per user: a signed-in account reads its own document, seeded from the installation-wide one on first sign-in; bypass sessions (`disabled` / `trusted_cidr` auth modes) read the installation-wide document.

---

### `POST /api/layout`
Saves the current dashboard layout. The frontend calls this automatically whenever the user drags a card, hides a card, section or panel, pins a panel to Overall, or changes the theme. Writes the signed-in user's own document (the installation-wide one for bypass sessions), so one user's theme or card order never changes another's.

**Body:** A layout JSON object with fields such as `managerOrder`, `managerHidden`, `overallOrder`, `overallBorrowed`, `overallRowsHidden`, `llamaRowsHidden`, `llamaPanelsHidden` (and the `lms`, `vllm` and `host` versions of the last two), `kit` and `theme`.

---

## PWA Companion

Installable phone companion (#522). The manifest, service worker, and app icons are served without authentication (browsers fetch them without credentials); everything else is session-gated like the rest of the API.

### `GET /companion`
The companion shell page. Unauthenticated browsers are redirected to `/login`.

---

### `GET /manifest.webmanifest`
Web app manifest (`application/manifest+json`): `start_url` `/companion`, scope `/`, standalone display, 192/512 px icons. **Open (no auth).**

---

### `GET /sw.js`
The service worker, stamped with the running manager version (the app-shell cache name keys off it) and served with `Cache-Control: no-cache`. **Open (no auth).**

---

### `GET /api/companion/release`
Release-availability status for the companion's Admin screen. Always returns `{ok, enabled, build, installed, describe, ahead, source, install_kind, repo}`; when the check is enabled it adds `latest` and `update_available` (`true`/`false`/`null`, with a `note` when the install has no release tag to compare — as a last resort the running build stamp is matched against the newest release's notes). The GitHub query result is cached for 24 hours (toggling the switch forces a fresh read) and runs only when enabled (`[manager.companion] release_check`, default off).

---

### `PUT /api/companion/release`
**Body:** `{"enabled": true|false}`. Toggles the release check at runtime (the Settings-screen switch); overrides the config value until restart. Returns 400 without `enabled`.

**Access:** [Admin]

---

### `GET /api/admin/telemetry`
Report settings and the last report sent. Returns `{ok, install_report, crash_reports, heartbeat, pending, last}`, where `last` is `{event, sent_at, payload}` or `null` when nothing has been sent.

**Access:** [Admin]

---

### `PUT /api/admin/telemetry`
**Body:** any of `install_report`, `crash_reports`, `heartbeat` as booleans. Writes them to `[manager.telemetry]` in the config (applied without a restart) and records an audit entry.

**Access:** [Admin]

---

### `POST /api/admin/telemetry/send`
Sends a diagnostic report immediately, whatever the daily setting is, and records an audit entry. Returns the same fields as the GET plus `event` and `sent_at`; 502 with `ok: false` when the send failed.

**Access:** [Admin]

---

### `POST /api/companion/push/notify`
Alarm-engine bridge (#538): fans one alert out to every subscribed device. **Bearer-gated**, not session-gated — the caller presents `[manager.companion] push_notify_token` (falling back to `[alarm_engine].management_token`, then `ingest_token`); with no token configured anywhere, an admin session is required instead. **Body:** `{"title", "body", "severity", "tag", "url"}` (all optional, length-capped; `url` is normalized to a same-origin path). Returns `{ok, subscriptions, sent, failed, pruned}`, 400 on a non-object body, 503 when `pywebpush` is not installed.

---

### `GET /api/companion/push/public-key`
Returns `{ok, key}` — the VAPID application server key (base64url) for `pushManager.subscribe()`. The underlying EC P-256 key pair is generated on first use into the manager data directory.

---

### `GET /api/companion/push/subscriptions`
Returns `{ok, count}`; admins also get `endpoints` (truncated) and `devices`, a list of `{endpoint, allowed, ua, created}`. `count` is the devices that can be notified. A device with `allowed: false` uses a push service that is not accepted and gets no notifications until its host is added to `[manager.companion] push_hosts`.

---

### `POST /api/companion/push/subscribe`
Stores a browser `PushSubscription` JSON (`endpoint` + `keys.p256dh` + `keys.auth`). Returns 400 on a malformed subscription, when the push service is not Google, Mozilla, Apple, Windows or a host in `[manager.companion] push_hosts`, or when the subscription cap (32) is reached.

---

### `POST /api/companion/push/unsubscribe`
**Body:** `{"endpoint": "...", "keys": {"auth": "..."}}`. Removes the matching subscription and returns `{ok, removed}`. Admins may remove any device by `endpoint` alone; every other session must include the subscription's own `keys.auth` (the value the browser's `PushSubscription.toJSON()` reports) and gets 403 otherwise. An endpoint that is not registered returns `{ok: true, removed: false}` for any session.

---

### `POST /api/companion/push/test`
Sends a test notification via web push (VAPID). **Body (optional):** `{"endpoint": "..."}` targets one subscription; non-admins must supply their own device's endpoint (403 without one). Admins get `{ok, sent, failed, pruned}` — subscriptions rejected upstream with 404/410 are pruned; non-admins get only `{ok}`. Returns 400 with no subscriptions or for a device whose push service is not accepted, 404 for an unknown endpoint, and 503 when `pywebpush` is not installed. The VAPID contact claim comes from `[manager.companion] push_contact`.

---

## Jobs

One ledger and dispatcher for scheduled and queued manager work (#915). Kinds today: `tower_timer` (Tower's `schedule` tool) and `autotune_batch` (the overnight batch's start). Every route needs a dashboard session.

### `GET /api/jobs`
Query `status` (`live` default = queued + running, `all`, or one of `queued|running|done|failed|cancelled`), `kind`, `user`, `limit` (≤ 100). Returns `{ok, jobs: [view], summary: {queued, running, failed_24h, next_due}}`. A view carries `id, kind, kind_title, label, status, user, source, created, not_before, next_run, last_run, started, resolved, run_count, attempts, message, thread_id, exclusive, can_cancel, acked, can_ack` plus `*_local` strings for every timestamp. `failed_24h` counts only failures nobody has acknowledged.

---

### `GET /api/jobs/<id>`
The view plus `spec`, `state` and `result`. 404 when unknown.

---

### `POST /api/jobs`
Operator or admin. **Body:** `{"kind", "spec", "label"?, "not_before"? (epoch seconds), "period_s"?, "runs_left"?}`. Only kinds that opt into API submission are accepted (none ship in phase 1); 404 for an unknown kind, 409 `kind not submittable` for a registered kind that does not opt in, 400 for a bad spec.

---

### `POST /api/jobs/<id>/cancel`
The job's own user (operator) or any admin. A queued job ends at once; a running one is signalled and its kind's cancel hook runs (an autotune batch stops after its current item). 409 when the job is not live.

---

### `POST /api/jobs/<id>/ack`
The job's own user (operator) or any admin (#1044). Marks a failed job as seen: it leaves the System Health warnings, the `failed_24h` count and `jobs.failed`, and its strip row dims. Audited as `jobs.ack`. 409 when the job is not failed or is already acknowledged, 403 for someone else's job.

---

## Tower assistant

Opt-in assistant over the inference gateway (#924). Every route needs a dashboard session and, except `state` and the `GET /api/tower/insights` list, answers 404 while `manager.tower.enabled` is false.

### `GET /api/tower/state`
Returns `{enabled, admin, model, provider, hosts, capabilities, off_topic, diagnose_alarms, insights_new, latest_insight, insights_rev, check, thinking_options}`; responds 200 with `enabled: false` (no other fields) while Tower is off. `thinking_options` is the list of reasoning settings LM Studio accepts for the resolved model (for example `["off", "on"]`), read from its native model list through the agent; `null` for other providers or an LM Studio older than 0.4. `insights_new` counts new or applied insights not yet seen; `latest_insight` is `{id, rule, host, severity, summary, created}` for the newest of them, or `null`; `insights_rev` is the newest insight create or resolve time, and changes whenever the list does. `check` is `{model, grade: native|fenced|failed|unknown, mode, size_b, small, at, detail}` for the resolved model (`unknown` = no reply in any mode, e.g. the model was loading; carries `retry_at` and is re-run after it), `{model, grade: "pending"}` while its first check runs, or `null` without a resolved model; polling state starts a missing check. `fallback` is `{model, provider, hosts, check}` for the alternate model when `manager.tower.fallback` is on and one is resident, else `null`; `fallback_enabled` mirrors the toggle.

---

### `POST /api/tower/check`
Admin. Runs the model capability check now for the resolved model — one canned `hosts_overview` probe in native mode (when the provider supports it) then fenced — and returns `{ok, check, fallback}` (`fallback` as in `state`, its check run now too). 503 `no_model` when no chat model is resident.

---

### `GET /api/tower/threads`
Lists the caller's Tower threads.

---

### `POST /api/tower/threads`
Creates a thread. **Body:** `{"page": "..."}`.

---

### `GET /api/tower/threads/<id>`
Returns `{ok, thread, messages, read_only, active_run}`. A session reads its own threads; an admin can also read a Discord user's thread and the conversations a Forecast run held (owner `tower:forecast`). Forecast conversations come back with `read_only: true` and `active_run: null` — posting a message to one, renaming it or deleting it answers 404 `unknown thread`, and they never appear in `GET /api/tower/threads`.

---

### `DELETE /api/tower/threads/<id>`
Deletes the thread; audited as `tower.thread.delete`.

---

### `POST /api/tower/threads/<id>/messages`
Sends a message and starts a run. **Body:** `{"text": "...", "page": "..."}` → `{"run_id": "..."}`. Returns 400 for empty text, 409 `run_active` if the thread already has a run in flight, and 503 `no_model` when no model resolves; also 429 `rate_limited`. A message that tries to make Tower ignore its rules, reveal its instructions, skip approvals or take another persona is refused with a fixed line and never reaches the model; when `manager.tower.report_violations` is on the refusal ends with "It has been reported.", an audit row `tower.violation` is written with result `critical` and detail `{severity, source, tool, run_id, excerpt}`, and a critical "Tower rule-bypass attempt" alert is raised in the alarm engine.

---

### `GET /api/tower/runs/<id>/stream`
SSE stream of the run's reasoning loop. Events: `model`, `status`, `tool`, `note`, `delta`, `truncated`, `confirm`, `action`, `done`, `error`. `note` carries `{text}` for a plain line on the turn's log, emitted when Tower cuts a model's thinking at the Thinking level's token budget ("Thinking cut at the 2k budget; answering from its notes"); the finished run's `done.note` also records "thinking cut at the budget". A second `model` event with `fallback: true` and `from` means the question was handed to another loaded model after the request timeout (`manager.tower.fallback`); the answer text opens with the same disclosure. Holds one stream-pool slot for the life of the connection. `confirm` carries `{action_id, tool, args, card{title,target,does,not}, tier, role, actor, expires_s}` (`expires_s` is 600) — the stream ends right after this event, since the run is now parked on approval. Re-attaching with `GET` on a run that already finished and drained returns a single `{"event": "done", "ok": true, "drained": true}` frame. `action` carries `{action_id, tool, status: done|failed|denied|expired, message, ms, actor}` once a pending action resolves. `GET /api/tower/threads/<id>` messages now include `role: "action"` rows whose `content` is that same card JSON. A rule-bypass attempt in the user's own message ends the run before any model call, with `done{calls: 0, note: "rule-bypass attempt"}`; the same refusal, audit row and alert fire when the model produces the bypass reply on its own. Any language-tagged code fence in the model's reply is withheld from the `delta` stream and from the stored message, replaced by the single line "Code withheld: Tower does not produce code." — bare fences and configuration or text fences (`toml`, `ini`, `json`, `yaml`, `diff`, `csv`, `md`, …) still stream normally.

---

### `POST /api/tower/runs/<id>/stop`
Stops an in-progress run; 404 for an unknown run. Stopping a run parked on an approval denies the action (actor `stopped`) and ends the turn with "Stopped.".

---

### `POST /api/tower/actions/<id>/approve` · `POST /api/tower/actions/<id>/deny`

Resolve an action card Tower raised in this user's thread. The server re-checks that the tool is still allowed for the caller's role under the current `capabilities` and `disabled_tools` (403 `not allowed`) — deny skips this recheck and is always allowed — that the action is still pending (409 `not pending` if already decided), and that the run is still alive (410 `expired` if no worker knows the action any more, e.g. after a manager restart; the row is marked expired). Returns `{ok, run_id, status, tool, thread_id}`; re-open `GET /api/tower/runs/<run_id>/stream` to keep receiving the turn — a `running` status means the tool is now executing. Restarting a provider is admin-tier, so a non-admin's approve on a `restart_provider` card is refused by the role recheck (the drawer already hides the buttons for other viewers). `load_model` / `unload_model` accept providers `llama` and `lms`; `restart_provider` also `vllm`. Audited as `tower.action.approve|deny` with actor `tower via <user>` and detail `{tool, args, thread_id}`.

---

### `PUT /api/tower/model`
**Access:** [Admin]. Pins the model Tower uses. **Body:** `{"model": "..."}`; writes `manager.tower.model` and is audited as `tower.model`.

---

### `GET /api/tower/eval`
Conversation eval results (#1047): `{ok, results, live, model, admin}`. `results` is the newest result per model the gateway still lists (plus the model Tower would use now), newest first (`?model=<id>` lists that model's history, up to 20, listed or not), each `{id, model, provider, quant, server, tool_mode, grade, at, ms, passed, total, calls, calls_per_case, corrections, retries, score_pct, actor, hosts, cases[{id, title, passed, calls, corrections, retries, ms, detail}]}`. `live` is the running or queued `tower_eval` / `tower_get_model` job view (with `state` progress: `{phase, case, total, title, passed}` for an eval; `{phase: download|config|load|check|eval, pct, line, waited_s}` for a model download) or `null`; `model` is the model Tower would use now. 404 while Tower is off.

---

### `POST /api/tower/eval`
**Access:** [Admin]. Queues one eval as a `tower_eval` job: canned questions (plain reads, host resolution, a two-step read, a timer, an action proposal, and a question card when two hostnames share a prefix) through the real Tower loop against `{"model": "<resident id>"}` (blank = the model Tower would use). The eval runs with Fallback off and act tools present; every action card is denied and every question card takes its first choice, so nothing changes on any host. Returns `{ok, job}`; 409 while an eval or model download is already running, 503 when the model is not resident. Cancel through `POST /api/jobs/<id>/cancel`. The result lands in `GET /api/tower/eval`, as a `tower_eval` row in the Tools tab ledger, and in the job's `result`.

---

### `GET /api/tower/eval/<id>`
One stored result with the per-question prompts and answers: `{ok, result}`. `?export=1` returns the same JSON as a file download (`Content-Disposition: attachment`). 404 when unknown.

---

### `GET /api/tower/models`
The shipped list of recommended Tower models (`backend/tower_models.json`): `{ok, models[{key, name, tier_gb, repo, file, quant, size_gb, params_b, expected, measured, small, notes, model_id, present, loaded, eval}], hosts, host, live, last, admin}`. `model_id` is the id the llama.cpp host uses (`repo:quant`; LM Studio derives its own key from the repo name); `present` means a host lists it, `loaded` that it is resident; `eval` is its newest eval result or `null`. `hosts` lists the download targets, `[{provider: llama|lms, label, host, agent_id, primary}]`, every approved llama.cpp / LM Studio host with the primaries first (`host` is the first one, blank when none); `live` is the running `tower_get_model` job view and `last` the newest one in any state (its `result` carries `{model, host, check, eval, pin_offer}` once done).

---

`GET /api/tower/models` also carries `index`: `[{id, provider, hosts, loaded}]` for every model the gateway lists (`hosts` = the hosts whose catalog has it), which the Primary model choice uses for its labels.

### `POST /api/tower/models/get`
**Access:** [Admin]. **Body:** `{"key": "<list key>", "agent_id": "<from hosts>"}` (`agent_id` defaults to the first entry of `hosts`). Queues a `tower_get_model` job on that host. llama.cpp: downloads the GGUF through the host's own download path, adds a `repo:quant` section to its config.ini (existing sections are kept) and stores the same values as the model's active config profile `tower`, restarts llama-server and waits for it to list the model (up to 180 s), loads the model, waits for it to become resident, then runs the tool check and the eval. A stopped or failed llama.cpp download is removed from the host's cache again unless the repo already holds a finished GGUF; the job message says which. LM Studio: asks the host's LM Studio to download the Hugging Face repo (sent as its `https://huggingface.co/<repo>` link) at that quant (Unsloth `UD-` quants without the prefix, as LM Studio names them), follows the download job through the agent's `/lms/download/status/<job_id>` (progress, a failed or vanished job ends the manager job at once; an older agent without that route falls back to polling the model list, up to 3 h), loads it with a 32k context and a 2048 batch, then check and eval. Stop ends the manager job only; LM Studio keeps downloading until it is cancelled there. Either way the model gets the alias `Tower Model · <model>` (the last part of the model id) unless the operator already named it; the `Tower Model` aliases of earlier Tower models are removed. Returns `{ok, job}`; 404 for an unknown key or host, 409 while another eval or download runs, 503 without any host. Pinning is a separate `PUT /api/tower/model`.

---

### `GET /api/tower/insights`
Lists Tower's insights that are not dismissed, newest first (`?limit=`, default 50, max 200) → `{insights: [{id, alert_id, rule, host, severity, summary, detail, suggested_action, playbook_id, playbook_title, playbook_safe, steps, checks, thread_id, status: new|seen|applying|applied, created, resolved, applied_by, result, seen_at}], new}`; `new` counts new or applied insights not yet seen. Insights are written by the alert watcher (`manager.tower.diagnose_alarms`): every new active alert at or above `manager.tower.min_severity` gets one read-only diagnosis (at most five reads, stopped after `manager.tower.diagnose_timeout_s`, default 180 s), and `checks` lists what it read. Insights are shared by every session. While Tower is off it responds 200 with `{ok: true, insights: [], new: 0}`.

---

### `POST /api/tower/insights/seen` · `POST /api/tower/insights/dismiss_all`
`seen` marks every unseen new or applied insight seen (new ones become `seen`, applied ones stay `applied`) (the drawer calls it once the list is on screen) → `{seen}`; `dismiss_all` dismisses every new, seen or applied insight → `{dismissed}`.

---

### `POST /api/tower/insights/<id>/dismiss` · `POST /api/tower/insights/<id>/apply`
`dismiss` closes one new, seen or applied insight (404 unknown, 409 `not open` while it is applying or already dismissed). `apply` runs the insight's playbook — the declarative fix the watcher matched: `wake_llama`, `reload_lms_model` (only for a model pinned to that host) and `ack_after_recovery` (only for a threshold alert whose value is back past its threshold, or a non-engine alert that reports recovery) are safe; `restart_llama` is not — through the same act tools the drawer's action cards use. The click is the approval. The server checks, in order: the playbook still exists with the same steps (400 `no playbook`); the insight is open (409 `not open`); the caller's live role and the current `capabilities` allow every step — safe playbooks need *Answer and act*, a non-safe one needs *incl. admin actions* and an admin session (403 `not allowed`); the alert is still open and still matches, re-read from the alarm engine (409 `stale`); and nothing else is applying it (409 `not open`). It then answers `{ok, status, result: {ok, message, steps: [{tool, ok, message}]}}` (502 with the same body when a step fails; the insight stays open with the failure). Audited as `tower.playbook.apply` with actor `tower via <user>` and detail `{playbook, alert_id, insight_id, steps}`. With `manager.tower.playbooks_auto` on and `capabilities` at least *Answer and act*, safe playbooks run right after the diagnosis instead, with the same alert re-check, audited as `tower.playbook.auto` with actor `tower via alarm <alert_id>`. `wake_llama` and `reload_lms_model` are not run by themselves while the host is on hold: the insight stays open and says the host was on hold, and `apply` still works. They are not run later when the hold ends.

---

## Forecast

Scheduled, read-only trend analysis over stored history (#1031). Ships disabled and runs with Tower off; every route needs a dashboard session.

### `GET /api/forecast`
Any session. 401 `unauthorized` with no session. Returns `{ok, enabled, mode, run, last_result, digest, tower, last_run, next_run, running, window_days, checks, findings, cleared}`. `run` is `null` while idle, `{state: "queued"}` while a Run now waits to start, or `{state: "running", stage: checks|investigating|closing|analysis, check, done, total, elapsed_s}` with the title of the check in hand and how many of the run's checks are finished; `running` is true whenever `run` is set, and `last_result` is the last run's one-line result ("12 found, 2 new"). `tower` is `null` while the tower effort was `off` for the last run, else `{tier, reason, model, digest_discarded}` — `digest_discarded` is true when Tower wrote a digest for the last run and the accuracy check refused it; `digest` is the last run's Tower digest (`null` when Tower wrote none). `checks` is one entry per detector — `{id, title, state: pending|collecting|ok|failed|off, have_days, min_days, found, partial}`. `failed` means the check could not run, for example because the alarm engine or the activity log could not be read. `partial` is true when the check ran but some history could not be read; that run does not count as one of the two clean runs that clear a finding. `findings` (open) and `cleared` (the last 200 resolved, `status` `cleared` or `dismissed`) share a shape: `{id, host, subject, severity, summary, detail, since, predicted_at, rate, unit, confidence, suggested_action, graph, verified, status, first_seen, last_seen, resolved, thread_id, dismissed_by, tower_note, check, title}`. `thread_id` is set only while the Full-effort conversation behind the finding is kept (`manager.forecast.tower_history`); `tower_note` is `"discarded"` when Tower suggested a cause for the finding on its last run and the accuracy check refused it, else `null`. `graph` is `null` or `{source, name, host, start, end, threshold, fit: {slope_per_s, intercept}|null, agg: mean|max, limit}` — `agg` is how the page buckets the series, and `limit: false` marks `threshold` as a reference level (a benchmark baseline) rather than a limit the projection stops at.

---

### `POST /api/forecast/run`
Operator or admin (401 `unauthorized`, 403 `operator role required`). Queues one one-shot run. Returns `{ok, job_id}`, 202. 409 `Forecast is off` while `manager.forecast.enabled` is false; 409 `A forecast run is already in progress` while one is live. Track it via `GET /api/jobs/<job_id>`.

---

### `POST /api/forecast/<id>/dismiss`
Operator or admin (401 `unauthorized`, 403 `operator role required`). Closes one open finding and its alert (if any). Returns `{ok: true}`; 404 `not found` for an unknown or already-resolved finding id.

---

## Admin

These endpoints require an admin-role session.

### `GET /api/admin/system-health`
Returns a rolled-up health summary of the whole system: agent connectivity, service availability, TLS certificate expiry, InfluxDB status, and recent error counts. Powers the red/green Admin tab indicator dot. Also carries connection counts, the WebSocket relay's state, the alarm engine's ingest/write rates and rule-evaluation time, its probe history, the count of agents with an update available, `ae_restart` (whether/how the Alarm Engine can be restarted from here), and — on the alarm-engine service entry — `auth`, `auth_detail`, and `bearer_configured` describing its auth posture as seen by the Manager, plus `otlp` (the engine's OTLP receiver counters). `advisories` lists info-level notes that don't affect `overall`: when OpenClaw is configured and the engine has received no OTLP data 15 minutes after it started, no data for 30 minutes, or rejected OTLP data in the last 15 minutes.

The System Health card's column views are fed by these fields. `recent` holds up to six operations events from the last 24 hours, newest first, as `{ts, k: "ok"|"warn", title, detail, actor}`; consecutive agent updates within ten minutes collapse into one row such as "8 agents updated". It includes `security.flood` rows ("Request flood on the open routes"): one row per minute in which the open-route budget refused requests, with the request and refusal counts, actor `system`. `manager.process` is `{cpu_pct, rss_mb, ram_pct}` for the manager process (`null` when unavailable), `manager.hostname` is the host agent's hostname (else the machine's), `manager.ram_total_mb` is the machine's memory, `flow.anon_budget_per_min` is the open-route budget, and the `alarm_engine` service entry carries `process`, passed through from the engine's `/health` (`null` on an older engine).

**Access:** [Admin]

---

### `GET /api/admin/audit-log`
Returns paginated entries from the admin action audit log (who did what, from where, and the outcome).

**Access:** [Admin]

**Parameters:** `?limit=<n>` (default 100, max 500), `?offset=<n>` (default 0), `?q=<text>` (search across actor/action/target/ip/path/detail), `?group=<group>` (one of the audit event catalog's groups), `?actor=<username>|autopilot|system|local|test`, `?outcome=<outcome>`, `?since_hours=<n>`, `?sort=<ts|actor|action|target|ip|outcome|id>`, `?dir=<asc|desc>`, `?hide_automated=1` (drops rows tagged as automated traffic).

**Response:** `{"ok": true, "total": <count>, "page_size": <n>, "entries": [{"ts", "actor", "role", "ip", "auth": "session"|"token"|"bypass"|"test"|"internal", "method", "path", "action", "target", "status", "outcome", "event", "group", "label", "detail": {...} | null}, ...]}`. `detail` is a parsed object (e.g. settings old→new values, with secrets masked and the list clipped at 20 changes).

Changes refused because the caller was not signed in are not listed one by one. They are added up, and a `security.refused` row ("Refused requests without a login") is written a minute after the first one. Its `detail` holds the count (`refused`), how many carried an unknown token (`with_token`), the number of different addresses (`address_count`), and the five busiest `addresses` and `actions`. This includes actions whose own logging is switched off. Failed logins keep their own rows. The "Request floods · refused requests without a login" switch in the Audit Log settings turns these rows on or off.

---

### `GET /api/admin/audit-log/stats`
Returns audit-log bookkeeping: total row count, the oldest row's timestamp, the distinct list of actors, the purge thread's last-run state, and the configured `retention_days` / `page_size`.

**Access:** [Admin]

---

### `GET /api/admin/audit-log/events`
Returns the audit event catalog: 7 groups, each with its member events and whether each is currently enabled (per `[manager.audit].disabled_events`), plus the current `retention_days`, `page_size`, `save_automated`, and `automated_actors` config values.

**Access:** [Admin]

---

### `GET /api/admin/audit-log.csv`
Downloads the audit log as CSV, honouring the same `q`/`group`/`actor`/`outcome`/`since_hours`/`sort`/`dir`/`hide_automated` filters as `GET /api/admin/audit-log`, capped at 10,000 rows. Spreadsheet-formula-triggering cells are neutralised before export.

**Access:** [Admin]

---

### `GET /api/admin/stream-stats`
Returns live SSE-stream and connection health for the Admin tab: Manager stream pool active/peak/refusal counts, Cheroot worker-thread and backlog stats, browser/agent connection counts, and per-agent `/status` stream state.

**Access:** [Admin]

---

### `GET /api/admin/backup-status`
Returns the scheduled-backup configuration (enabled, interval, retention) and the list of backups currently on disk. Each entry now carries `component` (`manager` or `alarm_engine`) and `run` (the run stamp shared by a run's manager and alarm-engine archives), alongside `file`, `bytes`, `mtime`, and `mirrored`. `last` (the most recent run) carries `partial` (true when the alarm-engine archive failed), `components.manager` / `components.alarm_engine` (each with `ok`/`file`/`bytes`/`error`/`remedy`/`skipped`), and `mirror_failed` (file names that failed to copy to the mirror directory). The top-level payload carries `not_covered` — why the alarm engine is outside scheduled runs, when it is. Retention (`keep_last`) now counts backup **runs**, not individual archive files, so `keep_last = 7` can retain up to 14 files.

**Access:** [Admin]

---

### `POST /api/admin/backup-now`
Runs one scheduled-backup cycle immediately, serialised with the scheduler so only one archive operation runs at a time. Returns 409 when scheduled backups are disabled.

**Access:** [Admin]

**Response:** `{"ok": <bool>, "last": {...}}` — the same per-run shape described under `GET /api/admin/backup-status`.

---

### `GET /api/admin/backup-archive/<name>`
Downloads one retained archive by exact file name, matched against the backup folder's own listing; a pruned or unknown name returns 404. Recorded in the audit log as `backup.download`.

**Access:** [Admin]

---

### `POST /api/admin/service/<svc>/restart`
Restarts the Manager or the (co-located) Alarm Engine service. On bare-metal installs this uses a sudoers `NOPASSWD systemctl restart` grant; under containers and Homebrew kegs it restarts by exiting the process so the supervisor respawns it — exit 0 in a container, exit 1 under a brew keg, whose units are `Restart=on-failure`. A co-located Alarm Engine restarts through its own management API rather than a process exit. Restarting the Alarm Engine this way only works when it runs on the same host as the Manager.

**Access:** [Admin]

**Path parameter:** `<svc>` is `manager` or `alarm_engine`.

---

### `GET /api/admin/auth`
Returns the current authentication mode (`required`, `trusted_cidr`, `disabled`, or `auto`) and `is_default`: whether the first admin account still has a temporary password or needs one. Also returns `default_user` — that account's username.

**Access:** [Admin]

---

### `POST /api/admin/auth`
Updates the authentication mode. When the mode is set in the TOML configuration file (rather than `auto`), this call returns a `restart_required` flag and the `systemctl restart` command to apply the change.

**Access:** [Admin]

**Body:** `{"mode": "required"}` (or `trusted_cidr` / `disabled`)

---

### `GET /api/admin/users`
Returns the list of all user accounts with their role, enabled/disabled status, and lockout state.

**Access:** [Admin]

---

### `POST /api/admin/users`
Creates a new user account.

**Access:** [Admin]

**Body:** `{"username": "<name>", "password": "<initial password>", "role": "admin" | "operator"}`

---

### `PATCH /api/admin/users/<username>`
Updates a user's role, enabled/disabled status or password. Setting a password signs the user out everywhere, tool pages included; when you set your own, the browser you use stays signed in. Open streams, terminals and WebSockets end within seconds when the password is set or the user is disabled or deleted; changing an admin to operator ends their terminals and other admin-only streams.

**Access:** [Admin]

**Body:** Any combination of `{"role": "admin" | "operator", "disabled": true | false, "password": "<new password>"}`

---

### `DELETE /api/admin/users/<username>`
Deletes a user account and ends that user's open streams, terminals and WebSockets within seconds. The system prevents deleting the last enabled admin account or your own account.

**Access:** [Admin]

---

### `POST /api/admin/users/<username>/unlock`
Clears a lockout on a user account that was locked after too many failed login attempts.

**Access:** [Admin]

---

### `GET /api/admin/<provider>-models`
Returns the model registry for the given provider's agents: fans out to every pool member (or, if the pool is empty, every approved agent advertising that provider's capability) and returns which models each agent reports, plus any per-agent errors from the fan-out. This is not a fixed path — one route is registered per pool-enabled provider (currently `llama`, `lms`, and `vllm`): `/api/admin/llama-models`, `/api/admin/lms-models`, `/api/admin/vllm-models`.

**Access:** [Admin]

**Response:** `{"ok": true, "models": [{"id": "<model_id>", "agents": ["<hostname>", ...]}, ...], "errors": [{"agent": "<hostname>", "error": "<status or message>"}, ...]}`

---

### `POST /api/admin/<provider>-pins`
Pins a specific model to a specific agent so that requests for that model are always routed to that agent regardless of the default selection. Registered per provider that declares a pin dict — currently `/api/admin/llama-pins`, `/api/admin/lms-pins`, and `/api/admin/vllm-pins`.

**Access:** [Admin]

**Body:** `{"model_id": "<id>", "agent_id": "<id>"}` — omit or leave `agent_id` blank to clear the pin.

---

### `POST /api/admin/export/manager`
Exports an encrypted backup of the Manager configuration, including agent registry, model profiles, and authentication settings. Returns a downloadable archive file.

**Access:** [Admin]

---

### `POST /api/admin/import/manager/preview`
Validates an encrypted config backup archive and returns a summary of what it contains and what would change if applied. Does not modify anything.

**Access:** [Admin]

**Body:** The encrypted archive file as a multipart upload.

---

### `POST /api/admin/import/manager/apply`
Applies a previously previewed config backup. Overwrites the current configuration with the archive contents.

**Access:** [Admin]

**Body:** The encrypted archive file as a multipart upload.

---

### `GET /api/admin/settings`
Returns the Settings catalog: every setting's current value, per-field secret status, and `restart_pending_paths` (which changed fields are waiting on a service restart to take effect). On a split install also returns `topology.split`, `topology.ae_config_reachable`, and — when the Alarm Engine's own config can't be read — `topology.ae_config_error` (`{"kind", "status", "detail", "remedy"}`).

**Access:** [Admin]

---

### `PUT /api/admin/settings`
Applies one or more setting changes.

**Access:** [Admin]

**Body:** `{"changes": {"<dotted.path>": <value>, ...}, "resync_ae": ["<dotted.path>", ...]}`. A value of `null` clears a field back to its default. `resync_ae` re-pushes a shared setting's current value to the Alarm Engine without changing it locally — only valid for settings marked `service: "both"` in the catalog.

**Response:** `{"ok": true, "applied": [...], "restart_paths": [...], "errors": {}}` — `restart_paths` names which of the applied fields need which service restarted to take effect.

---

### `GET /api/admin/gateway/flow`
Returns the live clients → gateway → hosts picture behind the Gateway sub-tab's Inference Gateway card: per-client last model, IP, request rate and an activity tier (`active`, `recent`, or `idle`), and per-host inflight/throughput figures with edge rates between them.

**Access:** [Admin]

---

### `PUT /api/admin/gateway`
Turns the inference gateway on or off. Applied through the settings path and hot-reloaded, so `/api/gateway/v1/*` flips without a restart. Recorded in the audit log as `config.gateway`.

**Access:** [Admin]

**Body:** `{"enabled": true}` or `{"enabled": false}`

---

## Account (Self-Service)

These endpoints are available to any logged-in user regardless of role.

### `GET /api/me`
Returns the current user's username and role. Used by the frontend to decide which UI elements to show (for example, whether to display the Admin tab).

---

### `POST /api/account/password`
Changes the current user's own password. Requires the existing password to be provided. The new password must be at least 8 characters. The browser that makes the change stays signed in through a renewed session cookie, which a script must save from the response; the user's other sign-ins end, and open tool pages must be reopened. This is the one route reachable while the default-password wall is up.

**Body:** `{"current_password": "<current>", "new_password": "<new>"}`

**Errors:** A wrong current password returns `403 {"field": "current_password"}`.

---

## Model Profiles

Model profiles let you save named sets of llama.cpp server configuration values (context size, GPU layers, etc.) per model and switch between them quickly.

### `GET /api/llm/profiles`
Returns all saved profiles for all models, keyed by agent and model ID.

---

### `POST /api/llm/profiles/<model>/save`
Saves the current server configuration as a named profile for the specified model.

**Body:** `{"profile_name": "<name>"}`

---

### `POST /api/llm/profiles/<model>/activate`
Activates a saved profile, writing its configuration values to the server's config file.

**Body:** `{"profile_name": "<name>"}`

---

### `POST /api/llm/profiles/<model>/rename`
Renames a saved profile.

**Body:** `{"old_name": "<current name>", "new_name": "<new name>"}`

---

### `DELETE /api/llm/profiles/<model>/delete`
Deletes a saved profile for the specified model.

**Body:** `{"profile_name": "<name>"}`

---

### `GET /api/admin/stores/leftovers`
Admin only. Lists saved profiles and display names that no longer match a registered agent or a model it reports (Admin › Gateway › Model Profile Maintenance). Deletes made through the manager cascade on their own (model delete drops its profiles and name, agent delete drops its profiles); this listing catches what changed outside the manager. Smoke-test artefacts are pruned automatically; everything else is only listed. Add `?refresh=1` to ask every host for its model list again before checking.

**Response fields:** `removed_agents` (`[{agent, models, profiles}]` — profiles saved under an agent id that is no longer registered), `absent_models` (`[{agent, host, model, profiles}]` — the host reports a model list without this model), `absent_aliases` (`[{model, alias}]` — no host lists the model), `unverified_models` / `unverified_aliases` (entries a host could not vouch for — no model list yet — listed so the admin can decide), `unverified` (those hostnames), `aliases_checked`, `counts`, `total`, `at`, `pruned_smoke`.

---

### `POST /api/admin/stores/clean`
Admin only. Removes the selected leftovers and returns the fresh listing plus `removed: {agents, models, aliases}`.

**Body:** `{"all": true}` or any of `{"agents": ["<agent id>"], "models": [{"agent": "<agent id>", "model": "<model id>"}], "aliases": ["<model id>"]}`. `400` when nothing is selected.

---

## Authentication Pages

### `GET /login`
Serves the login page. If authentication is disabled or the request comes from a trusted network (when the mode is `trusted_cidr`), this redirects to the dashboard instead.

---

### `POST /login`
Submits login credentials. On success, sets the session cookie and redirects to the dashboard. On failure, returns the login page with an error.

**Body:** `{"username": "<name>", "password": "<password>"}` (form-encoded)

---

### `GET /logout`
Clears the session cookie and redirects to the login page. If authentication is disabled or not required for the current request, redirects to the dashboard instead.

---

## Proxy Routes

The Manager transparently proxies several external services, adding authentication and routing without exposing those services directly.

The three tool pages (`/proxy/llmchat/*`, `/proxy/openclaw/*`, `/proxy/imggen/*` and `/sdcpp/*`) are served on their own ports, `[manager].tools_port` (default `5447`, HTTP) and `tools_tls_port` (default `5448`, HTTPS), not on the dashboard port. On the dashboard port these paths answer 404 with the tool port to use. The tool ports do not accept the dashboard session: a browser signs in to them with a ticket from `GET /api/tool-ticket`, which sets an 8-hour `llmsys_tools` cookie (`__Secure-llmsys_tools` on HTTPS). The cookie follows the user's current role and stops working when their password changes or the account is disabled or deleted. Set both ports to `0` to serve the tool pages on the dashboard port instead.

### `GET /api/tool-ticket`
Issues a one-shot sign-in link for one tool page on the tool port. **Query:** `tool` (`llmchat`, `openclaw` or `imggen`); `https=1` asks for the HTTPS tool port (the default follows the request's scheme).

**Response:** `{"url": "<scheme>://<host>:<port>/proxy/<tool>/?tool_ticket=<ticket>", "ttl_s": 60, "port": <port>}`. Opening `url` within `ttl_s` seconds sets the tool cookie and redirects to the tool page; a ticket works once, and only on its own tool's page. Returns 401 without a session, 403 when the operator role may not use that tool, 404 for an unknown tool, and 409 when the requested tool port is set to `0`.

---

### `GET /api/tool-health`
Says whether a tool's own server is answering. The Tools tab calls it each time a tool is opened and shows the "not answering" notice instead of the tool page when `up` is false. **Query:** `tool` (`llmchat`, `openclaw` or `imggen`).

**Response:** `{"ok": true, "up": <bool>, "status": <HTTP status or null>}`. `up` is false when the server does not answer, answers 502, 503 or 504, or the tool is turned off. Returns 401 without a session, 403 when the operator role may not use that tool, and 404 for an unknown tool.

---

### `GET /tools-ping`
Answers `{"ok": true}`. The Tools tab calls it on the tool port to check that the port is reachable and its certificate accepted before loading a tool page. Needs no sign-in on the tool port.

---

### `/proxy/llmchat/*`
Proxies requests to the llama.cpp built-in chat UI. Content-Security-Policy headers are stripped so the chat UI loads correctly through the proxy. An API key entered in the chat UI is passed on to llama.cpp; any other sign-in header is not.

---

### `/proxy/openclaw/*`
Proxies requests to the local OpenClaw service. Only accessible when an OpenClaw process is running on the Manager host. The token the OpenClaw page sends is passed on; any other sign-in header is not.

---

### `/proxy/imggen/*` and `/sdcpp/*`
Proxies requests to the stable-diffusion.cpp image generation server on the LM Studio host. Both prefixes map to the same upstream. All HTTP methods are passed on, sign-in headers are not, and redirects are returned to the browser. Returns 502 when the image server does not answer.

---

### `/api/alarm/*`
Proxies all Alarm Engine API calls. Every endpoint in the **Alarm Engine** sections below is reached through this prefix. For example, `GET /api/alarm/alerts` reaches the Alarm Engine's alert listing endpoint. Event streams are passed on as they arrive.

---

### `/alarm/*`
Serves the Alarm Engine's single-page application (SPA). Navigating to `/alarm/` in a browser opens the dedicated Alarm Engine UI.

---

### `GET /api/alarm-ws-ticket`
Issues a short-lived, single-use ticket authorizing one connection to `GET /ws/alarm`. `EventSource`/`WebSocket` connections can't carry a session cookie's normal headers across the separate WS proxy port, so the ticket is passed as a query parameter instead.

**Response:** `{"ticket": "<ticket>", "ttl_s": <seconds>}`

---

### `GET /ws/alarm`
Upgrades to a WebSocket connection and bridges to the Alarm Engine's live alert event stream. The Manager runs a dedicated WebSocket proxy on a separate port so the browser does not need to trust the internal CA certificate. Events include `alert_created`, `alert_updated`, `alert_acknowledged`, and `alert_resolved`. Requires a `?ticket=` from `GET /api/alarm-ws-ticket`; tickets are path-bound and cannot be reused on `/ws/openclaw`.

---

### `GET /api/openclaw-ws-ticket`
Issues a short-lived, single-use ticket authorizing one connection to `GET /ws/openclaw`. Same shape and TTL as `GET /api/alarm-ws-ticket`, but path-bound to `/ws/openclaw`.

**Response:** `{"ticket": "<ticket>", "ttl_s": <seconds>}`

---

### `GET /ws/openclaw`
Upgrades to a WebSocket connection and bridges to the OpenClaw gateway's control-UI WebSocket, using the same Manager-side bridge as `/ws/alarm`. The upstream target is the resolved OpenClaw host, and the browser's real `Origin` header is forwarded so the OpenClaw gateway's own allowed-origins check still applies. Requires a `?ticket=` from `GET /api/openclaw-ws-ticket`.

---

## Alarm Engine — Alerts

All Alarm Engine endpoints are accessed through the `/api/alarm/` proxy prefix described above.

### `GET /api/alarm/alerts`
Returns a list of alerts. By default only active and acknowledged alerts are returned; pass `include_closed=true` to also include closed ones.

**Parameters:**
- `?status=` — filter by status (`active`, `acknowledged`, `closed`, `ignored`)
- `?severity=` — filter by severity (`critical`, `warning`, `info`)
- `?rule_id=` — filter to alerts raised by a specific rule
- `?metric_name=` — filter to alerts for a specific metric
- `?only_active=true` — return only active/unresolved alerts
- `?include_closed=true` — include closed alerts in the result set
- `?limit=` — maximum number of results (default 100, max 1000)

---

### `GET /api/alarm/alerts/active`
Returns only currently active (firing, unacknowledged) alerts.

---

### `GET /api/alarm/alerts/counters`
Returns alert counts broken down by status and severity. Used by the dashboard badge and Events and metrics tab indicator.

---

### `GET /api/alarm/alerts/export`
Downloads the newest 10,000 alerts, closed ones included, as a CSV file. Answers 503 when the alarm engine cannot read its stored alerts.

---

### `GET /api/alarm/alerts/<alert_id>`
Returns full detail for a single alert, including its history of state changes.

---

### `GET /api/alarm/alerts/<alert_id>/deliveries`
Returns the notification deliveries recorded for one alert, oldest first: `{"alert_id", "deliveries": [ {channel_type, recipient, success, error_message, delivered_at, …} ]}`. The alert detail timeline shows one entry per row.

---

### `POST /api/alarm/alerts/<alert_id>/read`
Marks an alert as read (seen) without changing its status.

---

### `POST /api/alarm/alerts/<alert_id>/acknowledge`
Acknowledges a firing alert, indicating that an operator is aware of it. The alert remains in the system until it resolves or is closed. A closed alert cannot be acknowledged: returns `409`.

---

### `POST /api/alarm/alerts/<alert_id>/close`
Closes a resolved alert, removing it from the active view. Only resolved alerts can be closed.

---

### `POST /api/alarm/alerts/<alert_id>/ignore`
Ignores an alert, suppressing future notifications for it. A closed alert cannot be ignored: returns `409`.

---

### `DELETE /api/alarm/alerts/<alert_id>`
Permanently deletes an alert record.

---

### `POST /api/alarm/alerts/close-all`
Closes all alerts that are currently in the resolved state.

---

### `POST /api/alarm/alerts/bulk`
Performs an action on multiple alerts in one call.

**Body:** `{"action": "acknowledge" | "close" | "ignore", "alert_ids": ["<id>", ...]}`

---

### `POST /api/alarm/alerts/ignore-all`
Ignores all currently firing alerts.

---

## Alarm Engine — Alarm Rules

### `GET /api/alarm/rules`
Returns all configured alarm rules with their thresholds, severity levels, and enabled/disabled status.

---

### `POST /api/alarm/rules`
Creates a new alarm rule.

**Body:**
```json
{
  "name": "GPU temperature too high",
  "description": "Optional explanation",
  "metric_source": "gpu",
  "metric_name": "temperature_celsius",
  "rule_type": "threshold_above",
  "config": {
    "threshold": {
      "value": 85.0,
      "warning": 80.0,
      "critical": 90.0
    }
  },
  "severity": "warning",
  "enabled": true,
  "notification_channel_ids": [],
  "auto_resolve_cycles": 2
}
```
- `metric_source`: `gpu`, `cpu`, `ram`, `disk`, `network`, `psu`
- `rule_type`: `threshold_above` (alert when value exceeds threshold), `threshold_below` (alert when value falls below), `threshold_range` (alert outside a range)
- `severity`: `info`, `warning`, `critical`
- `auto_resolve_cycles`: number of consecutive OK evaluations before auto-closing the alert (0 = never auto-close)
- `min_trigger_cycles`: consecutive breaching evaluations required before the alert is created (default 1 = first breach)

---

### `GET /api/alarm/rules/<rule_id>`
Returns the full definition of a single rule.

---

### `PUT /api/alarm/rules/<rule_id>`
Updates an existing rule's definition.

**Body:** The same shape as the create body; all fields are replaced.

---

### `DELETE /api/alarm/rules`
Deletes all alarm rules. Use with caution — this cannot be undone.

**Access:** [Admin]

---

### `DELETE /api/alarm/rules/<rule_id>`
Deletes a single alarm rule and closes its open alerts.

**Access:** [Admin]

---

### `PATCH /api/alarm/rules/<rule_id>/toggle`
Toggles a rule between enabled and disabled without deleting it. Disabled rules are not evaluated against incoming metrics.

---

## Alarm Engine — Notifications

### `GET /api/alarm/notifications/channels`
Returns all configured notification channels (email, webhook, Discord, phone push). Secrets — the phone-push bearer token, the webhook signing secret and webhook header values — are returned as `********`.

**Access (through the manager):** reading channels is open to every signed-in user; adding, changing, testing and deleting them requires the admin role.

---

### `POST /api/alarm/notifications/channels`
Creates a new notification channel. Webhook, Discord and phone-push addresses must start with `http://` or `https://`, must not carry a username or password, and must not point at a link-local, multicast or unspecified address; a rejected address returns `400`.

**Access (through the manager):** admin role.

**Body — email channel:**
```json
{
  "name": "My Email Channel",
  "channel_type": "email",
  "config": {
    "email": {
      "to_email": "alerts@example.com",
      "subject_prefix": "[ALARM]"
    }
  },
  "enabled": true
}
```

**Body — webhook channel:**
```json
{
  "name": "My Webhook",
  "channel_type": "webhook",
  "config": {
    "webhook": {
      "url": "https://your-endpoint.example.com/hook",
      "method": "POST",
      "headers": {}
    }
  }
}
```

**Body — Discord channel:**
```json
{
  "name": "Discord Alerts",
  "channel_type": "discord",
  "config": {
    "discord": {
      "webhook_url": "https://discord.com/api/webhooks/..."
    }
  }
}
```

---

### `GET /api/alarm/notifications/channels/<channel_id>`
Returns the configuration for a single notification channel.

---

### `PUT /api/alarm/notifications/channels/<channel_id>`
Updates a notification channel's configuration. Sending a secret back as `********` keeps the stored value; addresses are checked as on create.

**Body:** The same shape as the create body.

**Access (through the manager):** admin role.

---

### `DELETE /api/alarm/notifications/channels/<channel_id>`
Deletes a notification channel.

**Access (through the manager):** admin role.

---

### `GET /api/alarm/notifications/configs`
Returns all notification policies — the rules that determine which channels receive which alerts at what severity.

---

### `POST /api/alarm/notifications/configs`
Creates a new notification policy.

**Body:** A policy object specifying which severity levels and rule tags trigger delivery to which channel. Includes `toast_dismiss_seconds` (1–600, default 10) — how long a Toast-channel delivery stays on screen when `auto_dismiss` is on, and `rule_ids` (list of rule ids; empty = any rule) alongside the `min_severity` / `source_hosts` / `metric_sources` / `metric_names` filters. `trigger_count` / `last_triggered_at` advance each time the policy dispatches a firing or clear notification.

---

### `GET /api/alarm/notifications/configs/<config_id>`
Returns a single notification policy.

---

### `PUT /api/alarm/notifications/configs/<config_id>`
Updates a notification policy.

**Body:** The same shape as the create body.

---

### `DELETE /api/alarm/notifications/configs/<config_id>`
Deletes a notification policy.

---

### `GET /api/alarm/notifications/delivery-history`
Returns the delivery log: a record of every notification attempt with its outcome (sent, failed, retrying) and timestamp. Each row's `metadata.alert_id` names the alert it was sent for, which backs the alert drawer's delivery timeline.

---

### `POST /api/alarm/notifications/send`
Sends a notification immediately, bypassing policy evaluation. Useful for testing or manual escalation. Target either a saved policy (`config_id`) or a single channel (`channel_id`).

**Body:**
```json
{
  "title": "Disk almost full",
  "body": "The data volume is at 95% capacity.",
  "severity": "warning",
  "config_id": "<policy-id>",
  "channel_id": "<channel-id>",
  "metadata": {}
}
```
- `title` and `body` are required
- supply `config_id` (a notification policy) **or** `channel_id` (a single channel)
- `severity` and `metadata` are optional

**Access (through the manager):** admin role.

---

### `POST /api/alarm/notifications/test`
Sends a test message through a channel to verify it is configured correctly. The channel's saved address, token and TLS setting are used.

**Body:** `{"channel_id": "<id>"}`

**Access (through the manager):** admin role.

---

## Alarm Engine — Metrics

### `GET /api/alarm/metrics`
Queries the time-series metric store. Returns data points for dashboard history and analysis.

**Access:** Requires the management token (the ingest token is accepted as a fallback); open only when neither is configured.

**Query parameters:**
- `source` — (optional) filter to a specific metric source (e.g. `gpu`, `cpu`, `ram`, `disk`, `network`, `psu`)
- `hostname` — (optional) filter to a specific host
- `limit` — (optional, default 1000) maximum number of results to return

---

### `POST /api/alarm/metrics`
Ingests a single metric data point.

**Access:** Requires the ingest bearer token when one is configured.

**Body:** A single `MetricPoint` object with `source`, `metric_name`, `value`, `timestamp`, and `tags`.

---

### `POST /api/alarm/metrics/batch`
Ingests a batch of metric data points in one call. This is the primary path used by agents — batching reduces per-request overhead.

**Access:** Requires the ingest bearer token when one is configured.

**Body:** `{"points": [<MetricPoint>, ...]}`

---

### `POST /api/alarm/metrics/ingest`
Alternative single-point ingest path provided for compatibility with certain forwarding setups.

**Access:** Requires the ingest bearer token when one is configured.

**Body:** A single `MetricPoint` object.

---

### `GET /api/alarm/metrics/export`
Downloads all stored metrics as a file, useful for backup or external analysis.

**Access:** Requires the management token (the ingest token is accepted as a fallback); open only when neither is configured.

---

### `GET /api/alarm/metrics/probe`
Times one long-range history read (the last 24 hours of `system/cpu_total` across all hosts) and returns only the point count and how long the read took. Agents call it once a minute for the Self-monitor latency chart. No metric values are returned.

**Access:** Requires the ingest token; open only when no ingest token is configured.

**Query parameters:**
- `since_minutes` — how far back to read, in minutes (default: 1440)

**Response:** `{"points": <count>, "read_ms": <milliseconds>}`

---

### `GET /api/alarm/metrics/<source>/<metric_name>`
Returns the time-series history for a specific metric from a specific source host. Used by dashboard chart backfill.

**Access:** Requires the management token (the ingest token is accepted as a fallback); open only when neither is configured.

**Query parameters:**
- `since_minutes` — how far back to look, in minutes (default: 60)
- `limit` — maximum number of data points to return (default: 100 000)
- `hostname` — (optional) filter to a specific host

---

### `GET /api/alarm/metrics/<source>/<metric_name>/summary`
Returns summary statistics for a specific metric (min, max, mean, p95) over a query window without returning the full point-by-point history.

**Access:** Requires the management token (the ingest token is accepted as a fallback); open only when neither is configured.

**Query parameters:**
- `window_minutes` — time window in minutes to summarize over (default: 60)

---

### `POST /api/alarm/ingest`
Receives an alert from an outside system and routes it into the alarm engine. The endpoint auto-detects the payload format — InfluxDB notification rules, Grafana alerting webhooks, or a generic JSON/YAML body — and maps it onto an internal alert. Useful for forwarding alerts from tools you already run into this dashboard's Events view.

**Access:** Requires the ingest bearer token when one is configured.

---

## Alarm Engine — Admin & Diagnostics

### `POST /api/alarm/admin/export`
Builds and returns the Alarm Engine's own encrypted backup archive (rules, channels, notification configs, alerts/history). This is what scheduled backups on the Manager call to cover the alarm engine.

**Access:** Requires the management token. No ingest-token fallback; fails closed (403) when no management token is configured, since the archive carries every configured secret.

**Body:** `{"password": "<passphrase>"}` — an empty password produces an unencrypted archive.

---

### `POST /api/alarm/admin/import/preview`
Validates an uploaded Alarm Engine backup archive and returns its manifest, entry list, and topology so the operator can confirm before applying.

**Access:** Requires the management token. No ingest-token fallback.

**Body:** The encrypted archive file as a multipart upload, plus its `password` form field.

---

### `POST /api/alarm/admin/import/apply`
Applies a previously previewed Alarm Engine backup archive, overwriting the current rules/channels/config with the archive contents. The engine must be restarted afterward for the change to take effect.

**Access:** Requires the management token. No ingest-token fallback.

**Body:** The encrypted archive file as a multipart upload, plus its `password` form field.

---

### `GET /api/alarm/dbstats/sqlite`
Returns size/pragma/row-count stats for the Alarm Engine's SQLite databases, backing the Database Performance card. Cached for up to 10 seconds across callers.

**Access:** Requires the management token (the ingest token is accepted as a fallback); open only when neither is configured.

---

## OpenTelemetry (OTLP) Ingest

These endpoints accept telemetry from external pipelines that speak the OpenTelemetry protocol. They are served by the Alarm Engine directly (not under the `/api/alarm/` proxy prefix) and require the ingest bearer token when one is configured. Each payload is converted into metric points and stored alongside the agents' own metrics.

The receiver is served over TLS with a certificate signed by the manager's internal CA. OTLP exporters verify that certificate, so the exporter must trust the internal CA (the agent installs it as `data/tls-ca.pem`; Node exporters need it via `NODE_EXTRA_CA_CERTS`); an untrusted certificate fails silently on the exporter side and the engine's `heartbeat otlp` log line stays at zero batches. When OpenClaw is configured, the Admin System Health card shows a note once the engine has run 15 minutes with no OTLP data. See *Deployment → OpenClaw Telemetry (OTLP)* for the OpenClaw setup.

### `POST /v1/metrics`
Ingests OpenTelemetry metrics (counters, gauges, histograms).

### `POST /v1/traces`
Ingests OpenTelemetry trace spans. Each span is recorded as a duration metric.

### `POST /v1/logs`
Ingests OpenTelemetry log records. Each record is recorded as a log-count metric.

**Attributes → tags.** Resource, data-point, span and log attributes become InfluxDB tags under a bounded policy (`[alarm_engine.otlp]`): identifier, network-endpoint and free-text keys are dropped, numeric attributes are stored as extra fields on the point, and the remaining string tags are capped per key (`tag_value_cap`, later values become `other`) and per point (`max_tags`). `service.name` becomes `source`, `host.name` becomes `hostname`; span status/kind and log severity are always tagged. See *Deployment → OpenClaw Telemetry (OTLP)* for the full rule set and the `tag_allow` / `tag_deny` overrides.
