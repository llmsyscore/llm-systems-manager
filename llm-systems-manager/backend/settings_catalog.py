"""Curated settings catalog driving the Admin → Settings tab (#606)."""
from __future__ import annotations

import math
import re
import tomllib
from typing import Any, Optional

from config.unified_config import Settings, settings
import forecast_checks
import tower_tools

_UNSET_SECRETS = {"", "REPLACE_ME"}

GROUPS: list[tuple[str, str]] = [
    ("network", "Network & TLS"),
    ("polling", "Polling"),
    ("timeouts", "Timeouts & limits"),
    ("auth", "Auth & Security"),
    ("history", "History"),
    ("energy", "Energy & Pricing"),
    ("models", "Models & Metadata"),
    ("agents", "Agents"),
    ("benchmark", "Benchmark baselines"),
    ("backup", "Backups"),
    ("jobs", "Jobs"),
    ("audit", "Audit Log"),
    ("discord", "Discord Bot"),
    ("tower", "Tower assistant"),
    ("forecast", "Forecast"),
    ("companion", "Companion (PWA)"),
    ("telemetry", "Telemetry & analytics"),
    ("gateway", "Inference Gateway"),
    ("proxies", "Proxied UIs"),
    ("openclaw", "OpenClaw Budget"),
    ("branding", "Branding"),
    ("alarm_engine", "Alarm Engine"),
    ("ae_behaviour", "Alarms & Retention"),
    ("influxdb", "InfluxDB"),
    ("notifications", "Notifications"),
    ("logging", "Logging"),
]

# Rail nesting: child group key -> parent group key.
GROUP_PARENTS = {"ae_behaviour": "alarm_engine", "tower": "gateway", "forecast": "gateway"}

MANAGER, AE, BOTH = "manager", "alarm_engine", "both"


def _e(path: str, typ: str, label: str, help_: str, group: str, service: str,
       secret: bool = False, choices: Optional[list] = None,
       min: Optional[float] = None, max: Optional[float] = None,
       nullable: bool = False, hot: bool = False, common: bool = False,
       datalist: Optional[str] = None, exclude: bool = False,
       labels: Optional[dict] = None, groups: Optional[dict] = None,
       joins: Optional[str] = None, show_when: Optional[list] = None,
       word: Optional[str] = None, span: Optional[str] = None) -> dict:
    d = {"path": path, "type": typ, "label": label, "help": help_,
         "group": group, "service": service, "secret": secret}
    if choices is not None:
        d["choices"] = choices
    if min is not None:
        d["min"] = min
    if max is not None:
        d["max"] = max
    if nullable:
        d["nullable"] = True
    if hot:
        d["hot"] = True  # applied at runtime; never flags a restart
    if common:
        d["common"] = True  # shown in the Admin → Settings "Most used" card
    if datalist is not None:
        d["datalist"] = datalist  # id of a <datalist> the frontend renders for this field
    if exclude:
        d["exclude"] = True  # chips: the stored list holds the UNselected choices
    if labels is not None:
        d["labels"] = labels  # choice value -> display label
    if groups is not None:
        d["groups"] = groups  # group title -> list of choice values, for chips
    if joins is not None:
        d["joins"] = joins  # path of the row this control is drawn inside
        d["word"] = word or ""  # the word shown before it, e.g. "at"
        if show_when is not None:
            d["show_when"] = show_when  # host-row values this control shows for
        if span is not None:
            d["span"] = span  # "hours": a number with an hours/days unit picker
    return d


CATALOG: list[dict] = [
    # network
    _e("manager.port", "int", "HTTP port", "Dashboard HTTP listen port.", "network", MANAGER, min=1, max=65535, common=True),
    _e("manager.tls_port", "int", "HTTPS port", "Dashboard HTTPS port; 0 disables.", "network", MANAGER, min=0, max=65535),
    _e("manager.tls_cert_file", "str", "Operator TLS cert (PEM)", "Full-chain cert served via SNI to matching hostnames; blank = internal CA only.", "network", MANAGER),
    _e("manager.tls_key_file", "str", "Operator TLS key (PEM)", "Key for the operator cert.", "network", MANAGER),
    _e("manager.ws_proxy_port", "int", "WS proxy port", "Browser /ws/alarm → AE /ws relay; 0 disables (breaks live toasts if the AE enforces a token).", "network", MANAGER, min=0, max=65535),
    _e("manager.ws_proxy_tls_port", "int", "WSS proxy port", "wss twin, active only when the operator cert is set; 0 disables.", "network", MANAGER, min=0, max=65535),
    _e("manager.tools_port", "int", "Tool pages port", "Serves the Tools tab pages on their own origin; browsers need it open. 0 = serve them on the dashboard port.", "network", MANAGER, min=0, max=65535),
    _e("manager.tools_tls_port", "int", "Tool pages HTTPS port", "https twin of the tool pages port for https dashboards; 0 disables.", "network", MANAGER, min=0, max=65535),
    _e("manager.stream_proxy_port", "int", "SSE daemon port", "Standalone llama-state SSE daemon; 0 = fall back to the main pool.", "network", MANAGER, min=0, max=65535),
    _e("manager.public_hosts", "list", "Public host names", "One host name or address per line.", "network", MANAGER),
    _e("manager.http_threads", "int", "Worker threads", "How many requests the dashboard can handle at once.", "network", MANAGER, min=8, max=1024),
    _e("manager.listen_backlog", "int", "Waiting connections", "How many incoming connections can queue up while all worker threads are busy.", "network", MANAGER, min=16, max=65535),
    _e("manager.stream_keepalive_s", "float", "Live-update ping (s)", "Seconds between pings that keep a live-update connection open.", "network", MANAGER, min=1, max=86400),
    _e("manager.stream_max_lifetime_s", "float", "Live-update max age (s)", "Seconds a live-update connection stays open before the browser reconnects.", "network", MANAGER, min=1, max=86400),
    _e("manager.stream_reserve_threads", "int", "Live-update threads", "Worker threads kept back from live-update connections and gateway answers so ordinary page requests keep answering; raising it lowers how many of those can be open at once. Must be below Worker threads.", "network", MANAGER, min=8, max=1024),
    _e("manager.alarm_engine_url", "str", "Alarm engine URL", "Where the manager finds the AE. Split install: use the AE host's IP.", "network", MANAGER, common=True),
    _e("manager.hsts_max_age_s", "int", "HSTS max-age (s)", "Strict-Transport-Security on HTTPS responses; 0 = off. Keep off while the plain-HTTP port is used on the same hostname.", "network", MANAGER, min=0, max=63072000),
    # polling
    _e("manager.poll_interval", "int", "Idle poll interval (s)", "Dashboard cadence while llama sleeps and LM Studio is idle.", "polling", MANAGER, min=5, max=3600, common=True),
    _e("manager.fast_poll_interval", "int", "Active poll interval (s)", "Cadence while a provider is active.", "polling", MANAGER, min=2, max=600),
    _e("manager.wait_timeout", "int", "Llama idle threshold (s)", "Seconds without work before llama-server counts as sleeping.", "polling", MANAGER, min=5, max=3600),
    # auth
    _e("manager.agents.enrollment_mode", "choice", "New agent enrollment",
       "When new machines may register and wait for approval. Auto opens enrollment for one window after each manager start, and an Open or Close on Admin › Agents lasts until the next start; Always open and Closed stay that way until changed here or on Admin › Agents.",
       "agents", MANAGER, choices=["auto", "open", "closed"], hot=True, common=True,
       labels={"auto": "Auto (open after each start)", "open": "Always open", "closed": "Closed until opened"}),
    _e("manager.agents.enrollment_window_min", "int", "Enrollment window (min)",
       "Minutes enrollment stays open after a manager start in Auto, and per Open enrollment click on Admin › Agents.",
       "agents", MANAGER, min=1, max=1440, hot=True),
    _e("manager.agents.enrollment_secret", "str", "Enrollment secret",
       "New machines must send this value to register. Blank lets any machine register while enrollment is open. Admin › Agents shows it and can make a new one.",
       "agents", MANAGER, secret=True, hot=True),
    _e("manager.agents.stale_after_s", "int", "Agent stale after (s)", "Seconds without a report before an agent is shown as stale.", "agents", MANAGER, min=1, max=86400, hot=True),
    _e("manager.agents.down_after_s", "int", "Agent down after (s)", "Seconds without a report before an agent is shown as down.", "agents", MANAGER, min=1, max=86400, hot=True),
    _e("manager.agents.liveness_watch_interval_s", "int", "Agent check interval (s)", "How often the manager checks whether agents are still reporting.", "agents", MANAGER, min=1, max=86400, hot=True),
    _e("manager.auth.mode", "choice", "Auth mode", "auto = UI-managed via the Access Control card; any other value overrides that card on restart.", "auth", MANAGER, choices=["auto", "required", "trusted_cidr", "disabled"], common=True),
    _e("manager.auth.session_lifetime_days", "int", "Session lifetime (days)", "Browser session validity.", "auth", MANAGER, min=1, max=365, common=True),
    _e("manager.auth.bypass_role", "choice", "Bypass role", "Role granted to sessions that skip login (trusted CIDR / disabled mode).", "auth", MANAGER, choices=["admin", "operator"]),
    _e("manager.auth.lockout_threshold", "int", "Lockout threshold", "Failed logins before lockout.", "auth", MANAGER, min=1, max=100),
    _e("manager.auth.lockout_window_s", "int", "Lockout window (s)", "Window the failures are counted in.", "auth", MANAGER, min=60, max=86400),
    _e("manager.auth.lockout_duration_s", "int", "Lockout duration (s)", "How long a lockout lasts.", "auth", MANAGER, min=60, max=86400),
    _e("manager.security.admin_cidrs", "list", "Admin CIDRs", "Networks allowed to call admin-only endpoints. One CIDR per line.", "auth", MANAGER),
    _e("manager.security.stream_token_ttl_s", "int", "Stream token TTL (s)", "Lifetime of short-lived SSE/WS tickets.", "auth", MANAGER, min=30, max=3600),
    _e("manager.security.tls_rotation_warn_days", "int", "Cert expiry warning (days)", "Warn when TLS certs expire within N days.", "auth", MANAGER, min=1, max=365),
    _e("manager.security.anon_request_budget_per_min", "int", "Anonymous request budget (per min)", "Requests per minute allowed on the routes that need no login or token (agent registration, status poll, login). 0 = no limit.", "auth", MANAGER, min=0, max=100000),
    # history
    _e("manager.history.window_minutes", "int", "History window (min)", "Ring-buffer depth behind /api/history; RAM grows with it.", "history", MANAGER, min=1, max=1440),
    _e("manager.history.refresh_interval_s", "float", "Refresh interval (s)", "Background refresher cadence.", "history", MANAGER, min=1, max=300),
    _e("manager.history.fetch_limit", "int", "Fetch limit", "AE fetch cap per series per refresh.", "history", MANAGER, min=100, max=100000),
    _e("manager.history.max_response_rows", "int", "Max response rows", "/api/history rows thinned above this; 0 = raw.", "history", MANAGER, min=0, max=100000),
    # energy
    _e("manager.reportcard.price_kwh", "float", "Report-card $/kWh", "Electricity price for the report card's $/Mtok estimate.", "energy", MANAGER, min=0, max=10),
    _e("manager.energy.price_kwh", "float", "Energy $/kWh", "Energy-tab price; blank inherits the report card's.", "energy", MANAGER, min=0, max=10, nullable=True, common=True),
    _e("manager.energy.retention_days", "int", "Hourly retention (days)", "Prune energy_hourly rows older than this; blank keeps them forever.", "energy", MANAGER, min=45, max=3650, nullable=True),
    _e("manager.energy.cloud_price_in_per_mtok", "float", "Cloud $/Mtok in", "Cloud list price (input tokens) for the savings card.", "energy", MANAGER, min=0, max=1000),
    _e("manager.energy.cloud_price_out_per_mtok", "float", "Cloud $/Mtok out", "Cloud list price (output tokens).", "energy", MANAGER, min=0, max=1000),
    _e("manager.energy.cloud_price_label", "str", "Cloud price label", "As-of-dated label shown beside the savings figures.", "energy", MANAGER),
    # models
    _e("manager.model_meta.hf_token", "str", "Hugging Face token", "Read token for gated repos; blank for public repos.", "models", MANAGER, secret=True),
    _e("manager.model_meta.ttl_days", "int", "Model metadata cache (days)", "How long fetched sampling suggestions are reused before re-reading Hugging Face.", "models", MANAGER, min=1, max=365),
    # benchmark baselines (#882) — hot: the watcher re-reads these every tick
    _e("manager.bench_baselines.enabled", "bool", "Scheduled re-check", "Re-run pinned Live benchmark baselines automatically and alert on a decode-t/s regression.", "benchmark", MANAGER, hot=True, common=True),
    _e("manager.bench_baselines.nightly_at", "str", "Nightly at (HH:MM)", "Local time of the nightly re-check; clear the field for build-change re-checks only.", "benchmark", MANAGER, hot=True),
    _e("manager.bench_baselines.on_build_change", "bool", "After llama.cpp upgrades", "Re-check a host's baselines when its llama.cpp build changes.", "benchmark", MANAGER, hot=True),
    _e("manager.bench_baselines.promote_on_build_change", "bool", "New build becomes the baseline", "After a llama.cpp upgrade, the build-change re-check replaces the pinned baseline; a regression still alerts first.", "benchmark", MANAGER, hot=True),
    _e("manager.bench_baselines.regression_pct", "float", "Regression threshold (%)", "Decode t/s drop vs the pinned baseline that raises a warning; twice it raises critical.", "benchmark", MANAGER, min=1, max=90, hot=True),
    # backup
    # backup — hot: the scheduler re-reads these before every run
    _e("manager.backup.enabled", "bool", "Scheduled backups", "Automatic backup archives written to data/backups/.", "backup", MANAGER, hot=True, common=True),
    _e("manager.backup.interval_hours", "float", "Interval (hours)", "0 disables the scheduler.", "backup", MANAGER, min=0, max=8760, hot=True, common=True),
    _e("manager.backup.keep_last", "int", "Keep last", "Backup runs retained after pruning (each run holds one manager and one alarm-engine archive).", "backup", MANAGER, min=1, max=1000, hot=True),
    _e("manager.backup.passphrase", "str", "Backup passphrase", "12+ chars enables AES-256-GCM; blank = plaintext archives.", "backup", MANAGER, secret=True, hot=True),
    _e("manager.backup.mirror_dir", "str", "Mirror directory", "Absolute path of an existing, writable second copy destination (e.g. a NAS mount).", "backup", MANAGER, hot=True),
    # jobs (#915) — hot: the dispatcher reads both every tick
    _e("manager.jobs.workers", "int", "Parallel jobs", "How many jobs the dispatcher runs at once. A queued Tools run holds one slot for its whole run.", "jobs", MANAGER, min=1, max=16, hot=True),
    _e("manager.jobs.history_days", "int", "Keep finished jobs (days)", "Done, failed and cancelled jobs older than this are deleted daily.", "jobs", MANAGER, min=1, max=365, hot=True),
    _e("manager.jobs.tool_queue_max", "int", "Runs waiting per host", "Benchmark, Autotune and Quality guard runs that may queue behind a busy host.", "jobs", MANAGER, min=1, max=20, hot=True),
    # audit (#794) — hot: the manager re-reads these after every save
    _e("manager.audit.retention_days", "int", "Keep entries for (days)", "0 keeps everything; the 100,000-row cap still applies.", "audit", MANAGER, min=0, max=3650, hot=True, common=True),
    _e("manager.audit.page_size", "int", "Rows per page", "Default page size on the Audit Log tab.", "audit", MANAGER, min=10, max=500, hot=True),
    _e("manager.audit.save_automated", "bool", "Unit tests", "Requests tagged X-LLMSys-Source: test (unit tests) and the automated users are excluded when disabled.", "audit", MANAGER, hot=True),
    _e("manager.audit.automated_actors", "list", "Automated users", "Usernames whose actions count as automated (smoke-test users, bots). One per line; empty = none.", "audit", MANAGER, hot=True),
    _e("manager.audit.disabled_events", "list", "Disabled events", "Event keys that are not recorded.", "audit", MANAGER, hot=True),
    # discord bot
    _e("manager.discord.enabled", "bool", "Discord bot", "Interactive /fleet /host /models /alarms bot.", "discord", MANAGER),
    _e("manager.discord.bot_token", "str", "Bot token", "Discord bot token.", "discord", MANAGER, secret=True),
    _e("manager.discord.guild_id", "str", "Guild ID", "Server the bot binds slash-commands to.", "discord", MANAGER),
    _e("manager.discord.allowed_user_ids", "list", "Allowed user IDs", "Empty list = refuse all. One ID per line.", "discord", MANAGER),
    _e("manager.discord.allow_model_control", "bool", "Allow model control", "Enables /load and /unload for allowed users.", "discord", MANAGER),
    # tower (#924) — hot: the loop reads settings.manager.tower per turn
    _e("manager.tower.enabled", "bool", "Tower assistant", "Shows the Tower button and answers in the drawer. Off = no routes, no watcher.", "tower", MANAGER, hot=True, common=True),
    _e("manager.tower.model", "str", "Primary model", "auto = any loaded chat model, or pick a loaded gateway model to pin. Never auto-loads.", "tower", MANAGER, hot=True, common=True, datalist="gateway_models"),
    _e("manager.tower.fallback", "bool", "Fallback model", "When the primary model misses the request timeout, fails the tool check, or keeps writing tool calls as text, ask the next loaded chat model (another host first) this one question and say so in the reply. Later questions use the primary model again.", "tower", MANAGER, hot=True),
    _e("manager.tower.temperature", "float", "Temperature", "Sampling temperature for Tower's model calls.", "tower", MANAGER, min=0, max=1, hot=True),
    _e("manager.tower.thinking", "choice", "Thinking",
       "How much a thinking model may reason before it answers. Off skips thinking; low, medium and high cap it at 1k, 2k or 6k tokens and add that room on top of the answer length. llama.cpp stops at the cap itself; on LM Studio and vLLM Tower stops the thinking and asks for the answer with the notes so far.",
       "tower", MANAGER, choices=["off", "low", "medium", "high"], hot=True,
       labels={"off": "Off", "low": "Low (1k tokens)", "medium": "Medium (2k tokens)", "high": "High (6k tokens)"}),
    _e("manager.tower.max_tokens", "int", "Answer length (tokens)", "Token cap for the answer per model call; the Thinking setting adds its own room on top.", "tower", MANAGER, min=128, max=32768, hot=True),
    _e("manager.tower.disabled_tools", "chips", "Available tools",
       "Tools Tower may use. Turn one off here and it is gone everywhere; the capability tier still applies to actions.",
       "tower", MANAGER, hot=True, choices=list(tower_tools.TOOL_NAMES), exclude=True,
       groups={"Read tools": list(tower_tools.READ_TOOL_NAMES), "Questions": list(tower_tools.ASK_TOOL_NAMES),
               "Timers": list(tower_tools.TIMER_TOOL_NAMES), "Actions": list(tower_tools.ACT_TOOL_NAMES)}),
    _e("manager.tower.tool_mode", "choice", "Tool calls", "Auto tests the model and uses built-in function calling when it works, otherwise the text format. Built-in needs a server that supports it (llama.cpp with jinja on, LM Studio, vLLM).", "tower", MANAGER, choices=["auto", "native", "prompt"], hot=True,
       labels={"auto": "Auto (checks the model)", "native": "Built-in function calling", "prompt": "Text format"}),
    _e("manager.tower.max_tool_calls", "int", "Tool calls per question", "Reads Tower may do before it has to answer.", "tower", MANAGER, min=1, max=40, hot=True),
    _e("manager.tower.request_timeout_s", "int", "Request timeout (s)", "Seconds to wait for the primary model to start answering before the question fails or falls back.", "tower", MANAGER, min=5, max=600, hot=True),
    _e("manager.tower.capabilities", "choice", "Capabilities",
       "Answer only = read tools. Answer and act adds load, unload, wake, ack and close behind an approval card. "
       "Incl. admin actions adds restarting a provider server (admins approve). Every action still asks first.",
       "tower", MANAGER, choices=["read", "operate", "admin"], hot=True, common=True,
       labels={"read": "Answer only", "operate": "Answer and act", "admin": "Answer and act, incl. admin actions"}),
    _e("manager.tower.off_topic", "choice", "Off-topic questions", "refuse = anything outside this manager gets one fixed line and no tool call. allow = it may chat, but gains no tools either way.", "tower", MANAGER, choices=["refuse", "allow"], hot=True),
    _e("manager.tower.report_violations", "bool", "Report rule-bypass attempts",
       "Messages that try to make Tower ignore its rules, reveal its instructions or skip approvals are refused, "
       "written to the audit log as critical and raised as a critical alert. Off = refused only.",
       "tower", MANAGER, hot=True),
    _e("manager.tower.diagnose_alarms", "bool", "Diagnose new alarms", "Read-only look at each new alert at or above the lowest severity; the result lands in the drawer as an insight.", "tower", MANAGER, hot=True, common=True),
    _e("manager.tower.diagnose_timeout_s", "int", "Diagnosis time limit (s)", "Seconds one alert diagnosis may run before it stops and the insight reads \"Diagnosis ran out of time.\" Raise it for slower models.", "tower", MANAGER, min=30, max=900, hot=True),
    _e("manager.tower.min_severity", "choice", "Lowest severity", "Alerts below this are not diagnosed.", "tower", MANAGER, choices=["info", "warning", "critical"], hot=True),
    _e("manager.tower.playbooks_auto", "bool", "Apply safe playbooks", "Wake a sleeping server, reload a dropped model, ack a recovered alert without asking. Needs operate. A server is not woken and a model is not loaded while its host is on hold. Anything else is always proposed.", "tower", MANAGER, hot=True),
    _e("manager.tower.history_days", "int", "Keep history (days)", "Threads and insights older than this are deleted daily.", "tower", MANAGER, min=1, max=365, hot=True),
    _e("manager.tower.discord", "bool", "Answer in Discord", "The Discord bot's /tower command asks Tower read-only for allowlisted users. Off = the command replies that it is disabled.", "tower", MANAGER, hot=True),
    _e("manager.tower.debug", "bool", "Debug logging", "Log every model call, tool call and approval step for Tower at DEBUG (names, sizes and timings, never text). Hot.", "tower", MANAGER, hot=True),
    # forecast
    _e("manager.forecast.enabled", "bool", "Run forecasts", "Looks for trends in stored history and warns before they become alarms. Read-only.", "forecast", MANAGER, hot=True, common=True),
    _e("manager.forecast.every", "choice", "Run every", "How often all checks run, and the local time runs are counted from. Custom takes any number of hours or days.", "forecast", MANAGER, hot=True, common=True,
       choices=["1h", "6h", "12h", "daily", "weekly", "custom"],
       labels={"1h": "Hour", "6h": "6 hours", "12h": "12 hours", "daily": "Day", "weekly": "Week", "custom": "Custom…"}),
    _e("manager.forecast.every_hours", "int", "Custom interval (hours)", "Hours between runs when Run every is Custom.", "forecast", MANAGER, min=1, max=720, hot=True,
       joins="manager.forecast.every", show_when=["custom"], word="every", span="hours"),
    _e("manager.forecast.run_day", "choice", "Run day", "Day of the weekly run.", "forecast", MANAGER, hot=True,
       joins="manager.forecast.every", show_when=["weekly"], word="on",
       choices=["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
       labels={"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday", "fri": "Friday", "sat": "Saturday", "sun": "Sunday"}),
    _e("manager.forecast.at", "time", "Run time", "Local time of day runs are counted from.", "forecast", MANAGER, hot=True,
       joins="manager.forecast.every", word="at"),
    _e("manager.forecast.checks_disabled", "chips", "Forecast checks", "Click a check to switch it off.", "forecast", MANAGER, hot=True,
       choices=list(forecast_checks.IDS), exclude=True, labels=dict(forecast_checks.TITLES)),
    _e("manager.forecast.window_days", "int", "Look back (days)", "How much history each check reads. The alarm engine keeps 30 days.", "forecast", MANAGER, min=7, max=30, hot=True),
    _e("manager.forecast.alerts", "bool", "Raise alerts", "Send findings through your alert channels as well as the Forecast page.", "forecast", MANAGER, hot=True, common=True),
    _e("manager.forecast.alert_min_severity", "choice", "Alert from", "Findings below this only show on the Forecast page.", "forecast", MANAGER, choices=["info", "warning", "critical"], hot=True,
       labels={"info": "Info", "warning": "Warning", "critical": "Critical"}),
    _e("manager.forecast.tower_effort", "choice", "Tower effort", "How much of a forecast Tower does. Auto picks a level from the Tower model's evaluation score, size, tool check and speed — the better the model, the more it does. Light = one short digest tying the findings together. Standard = the digest plus a likely cause per finding. Full = Tower also investigates each flagged check with its read tools. The code's figures and advice are never replaced. Used only while Tower is on and a model is awake.", "forecast", MANAGER, hot=True, common=True,
       choices=["auto", "off", "light", "standard", "full"],
       labels={"auto": "Auto", "off": "Off", "light": "Light", "standard": "Standard", "full": "Full"}),
    _e("manager.forecast.tower_history", "bool", "Save Tower conversation", "Full effort only: keep the conversation Tower held for each check, so an admin can open it from the finding. Kept as long as Tower's own history.", "forecast", MANAGER, hot=True),
    _e("manager.forecast.digest_day", "choice", "Weekly digest", "Day and local time the weekly roll-up is written.", "forecast", MANAGER, hot=True,
       choices=["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
       labels={"mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday", "fri": "Friday", "sat": "Saturday", "sun": "Sunday"}),
    _e("manager.forecast.digest_at", "time", "Weekly digest time", "Local time for the weekly roll-up.", "forecast", MANAGER, hot=True,
       joins="manager.forecast.digest_day", word="at"),
    # companion
    _e("manager.companion.push_contact", "str", "Push contact", "VAPID sub claim the browser push services see (mailto:…).", "companion", MANAGER),
    _e("manager.companion.push_hosts", "list", "Extra push hosts", "Phone alerts go through the push service of the phone's browser. Google, Mozilla, Apple and Windows are always allowed; add others here, one public host name per line; it must use https on port 443. Subdomains are included.", "companion", MANAGER),
    _e("manager.companion.release_check", "bool", "Release check", "Opt-in GitHub release check (the manager's only outbound github.com call).", "companion", MANAGER, common=True),
    _e("manager.companion.release_repo", "str", "Release repo", "GitHub repo the check queries.", "companion", MANAGER),
    _e("manager.companion.push_notify_token", "str", "Push notify token", "Bearer the AE presents on push delivery; blank falls back to AE tokens.", "companion", MANAGER, secret=True),
    # telemetry
    _e("manager.telemetry.install_report", "bool", "Install and update reports", "Send one anonymous report when the product is installed or updated: version, channel, operating system and hardware.", "telemetry", MANAGER, hot=True, common=True),
    _e("manager.telemetry.crash_reports", "bool", "Crash reports", "Send the error type and code location of unexpected crashes. No messages, names or paths.", "telemetry", MANAGER, hot=True, common=True),
    _e("manager.telemetry.checkin", "bool", "Daily check-in", "Once a day: product version, operating system and install channel, so the project can count installs in use.", "telemetry", MANAGER, hot=True, common=True),
    _e("manager.telemetry.heartbeat", "bool", "Daily diagnostic report", "Once a day, replacing the check-in: release and component versions, operating system, hardware, agent count, provider mix and uptime.", "telemetry", MANAGER, hot=True, common=True),
    # gateway
    _e("manager.gateway.enabled", "bool", "Gateway enabled", "OpenAI-compatible /api/gateway endpoint.", "gateway", MANAGER, hot=True, common=True),
    _e("manager.gateway.api_keys", "list", "Gateway API keys", "Bearer keys for external clients; empty = dashboard sessions only. One per line, optionally \"label=secret\" to name the client in the Routing card.", "gateway", MANAGER, secret=True),
    _e("manager.gateway.read_timeout_s", "float", "Read timeout (s)", "Upstream cap per completion request.", "gateway", MANAGER, min=10, max=7200),
    _e("manager.gateway.cooldown_s", "float", "Failed host cooldown (s)", "How long a host that just failed is tried last; 0 turns this off.", "gateway", MANAGER, min=0, max=600),
    _e("manager.gateway.stall_timeout_s", "float", "Stream stall timeout (s)", "Longest gap between parts of a streamed answer before it ends with an error.", "gateway", MANAGER, min=5, max=3600),
    _e("manager.gateway.first_token_timeout_s", "float", "First token timeout (s)", "External API: how long to wait for a host to start answering before trying the next host.", "gateway", MANAGER, min=5, max=3600),
    _e("manager.gateway.expose_proxied_to", "bool", "Expose X-Proxied-To", "Response header naming the serving agent; off hides backend hostnames.", "gateway", MANAGER),
    _e("manager.gateway.usage_probe", "bool", "Usage probe on streams", "Ask backends for token usage on streams the client did not request it on, and pass the usage event through to the client; off if a backend rejects stream_options.", "gateway", MANAGER),
    _e("manager.gateway.debug", "bool", "Debug logging", "Log every completion the gateway serves at DEBUG: client, model, host tried and chosen, status, latency, usage. Hot.", "gateway", MANAGER, hot=True),
    # proxies
    _e("manager.proxies.llm_chat", "str", "Llama Chat UI", "auto | false | explicit http URL.", "proxies", MANAGER),
    _e("manager.proxies.openclaw", "str", "OpenClaw UI", "auto | false | explicit http URL.", "proxies", MANAGER),
    _e("manager.proxies.image_gen", "str", "Image-gen UI", "auto | false | explicit http URL.", "proxies", MANAGER),
    # openclaw
    _e("openclaw.monthly_budget_usd", "float", "Monthly budget (USD)", "0 disables budget metrics + seeded rules.", "openclaw", MANAGER, min=0, max=1000000),
    _e("openclaw.budget_warning_pct", "float", "Warning at (%)", "Warn at this percent of budget.", "openclaw", MANAGER, min=1, max=100),
    _e("openclaw.notify_cost_anomalies", "bool", "Cost anomaly alerts", "Alert when a session's cost is >2x the rolling average.", "openclaw", MANAGER),
    _e("openclaw.metrics_push_interval_s", "float", "Budget update interval (s)", "How often budget figures are sent to the alarm engine; 30 seconds at the least.", "openclaw", MANAGER, min=30, max=86400),
    # branding
    _e("manager.branding.palette", "choice", "Accent palette", "Login page + logo accent.", "branding", MANAGER, choices=["teal", "indigo", "forest", "steel"]),
    # alarm engine
    _e("alarm_engine.port", "int", "AE port", "Alarm engine listen port.", "alarm_engine", AE, min=1, max=65535),
    _e("alarm_engine.evaluation_interval", "int", "Rule eval interval (s)", "Alert rule evaluation cadence.", "alarm_engine", AE, min=5, max=3600, common=True),
    _e("alarm_engine.metric_max_age_s", "int", "Metric max age (s)", "A rule is skipped as stale when its newest metric point is older than this.", "alarm_engine", AE, min=30, max=86400),
    _e("alarm_engine.manager_url", "str", "Manager URL", "AE's back-channel to the manager.", "alarm_engine", AE),
    _e("alarm_engine.cors_origins", "str", "AE CORS origins", "Allowed browser origins for the AE API.", "alarm_engine", AE),
    # The manager reads these three too (bearer, agent handoff, URL scheme),
    # so they are written to both files on a split install.
    _e("alarm_engine.ingest_token", "str", "Ingest token", "Bearer gating agent metric pushes; blank leaves ingest OPEN. Propagates to agents within ≤60 s.", "alarm_engine", BOTH, secret=True),
    _e("alarm_engine.management_token", "str", "Management token", "Bearer for AE management routes; blank = ingest token accepted. Required (no ingest fallback) for split-install settings sync.", "alarm_engine", BOTH, secret=True),
    _e("alarm_engine.tls_enabled", "bool", "AE TLS", "Serve the AE over HTTPS (encrypts the ingest-token path).", "alarm_engine", BOTH),
    # ae behaviour
    _e("alarm_engine.correlation.enabled", "bool", "Alert correlation", "false = every alert self-roots.", "ae_behaviour", AE),
    _e("alarm_engine.correlation.window_seconds", "float", "Correlation window (s)", "Same-host time-window join.", "ae_behaviour", AE, min=1, max=3600),
    _e("alarm_engine.correlation.notify_per_incident", "bool", "Notify per incident", "Suppress channel dispatch for joiner alerts (toasts unaffected).", "ae_behaviour", AE),
    _e("alarm_engine.retention.alert_history_days", "int", "Alert history (days)", "Purge alert history past this; 0 = keep forever.", "ae_behaviour", AE, min=0, max=3650),
    _e("alarm_engine.retention.purge_interval_s", "float", "Purge interval (s)", "How often the purge task runs.", "ae_behaviour", AE, min=60, max=86400),
    _e("alarm_engine.otlp.tag_value_cap", "int", "OTLP values per tag", "Distinct values kept per telemetry attribute tag; later ones are stored as \"other\".", "ae_behaviour", AE, min=1, max=10000),
    _e("alarm_engine.otlp.max_tags", "int", "OTLP tags per point", "Attribute tags kept on one telemetry point (source, metric and host don't count).", "ae_behaviour", AE, min=0, max=200),
    _e("alarm_engine.otlp.tag_allow", "list", "OTLP tags always kept", "Telemetry attribute keys always stored as tags, even when they look like identifiers. One per line.", "ae_behaviour", AE),
    _e("alarm_engine.otlp.tag_deny", "list", "OTLP tags always dropped", "Telemetry attribute keys never stored as tags. One per line.", "ae_behaviour", AE),
    _e("alarm_engine.default_rules.cpu_usage_critical", "float", "CPU usage critical (%)", "Seed threshold, applied only at first boot.", "ae_behaviour", AE, min=1, max=100),
    _e("alarm_engine.default_rules.cpu_temp_critical", "float", "CPU temp critical (°C)", "Seed threshold, applied only at first boot.", "ae_behaviour", AE, min=1, max=150),
    _e("alarm_engine.default_rules.gpu_temp_critical", "float", "GPU temp critical (°C)", "Seed threshold, applied only at first boot.", "ae_behaviour", AE, min=1, max=150),
    _e("alarm_engine.default_rules.gpu_vram_critical", "float", "GPU VRAM critical (%)", "Seed threshold, applied only at first boot.", "ae_behaviour", AE, min=1, max=100),
    _e("alarm_engine.default_rules.ram_usage_critical", "float", "RAM usage critical (%)", "Seed threshold, applied only at first boot.", "ae_behaviour", AE, min=1, max=100),
    # influxdb
    _e("influxdb.host", "str", "InfluxDB host", "Metrics store host.", "influxdb", BOTH),
    _e("influxdb.port", "int", "InfluxDB port", "Metrics store port.", "influxdb", BOTH, min=1, max=65535),
    _e("influxdb.org", "str", "InfluxDB org", "Organization name.", "influxdb", BOTH),
    _e("influxdb.metrics_bucket", "str", "Metrics bucket", "Raw points, short retention.", "influxdb", BOTH),
    _e("influxdb.metrics_rollup_bucket", "str", "Rollup bucket", "1-min rollup, long retention.", "influxdb", BOTH),
    _e("influxdb.tokens.metrics", "str", "Metrics token", "Bucket-scoped read+write token.", "influxdb", BOTH, secret=True),
    _e("influxdb.tokens.metrics_rollup", "str", "Rollup token", "Blank disables the rollup split (reads fall back to raw scans).", "influxdb", BOTH, secret=True),
    _e("influxdb.tokens.admin", "str", "Admin token", "Used only at startup to create the rollup Flux task; blank skips it.", "influxdb", BOTH, secret=True),
    # notifications
    _e("notifications.smtp.server", "str", "SMTP server", "Outgoing mail server.", "notifications", BOTH),
    _e("notifications.smtp.port", "int", "SMTP port", "Usually 587.", "notifications", BOTH, min=1, max=65535),
    _e("notifications.smtp.user", "str", "SMTP user", "Mail account username.", "notifications", BOTH),
    _e("notifications.smtp.password", "str", "SMTP password", "App-specific password.", "notifications", BOTH, secret=True),
    _e("notifications.smtp.ca_file", "str", "Mail server CA file", "Path to a CA certificate file for a mail relay with a private certificate; blank uses the system trust store.", "notifications", BOTH),
    _e("notifications.twilio.account_sid", "str", "Twilio SID", "Blank disables SMS.", "notifications", BOTH, secret=True),
    _e("notifications.twilio.auth_token", "str", "Twilio auth token", "Twilio API token.", "notifications", BOTH, secret=True),
    _e("notifications.twilio.from_number", "str", "Twilio from number", "Sender number for SMS alerts.", "notifications", BOTH),
    _e("notifications.discord.webhook_url", "str", "Discord webhook", "Blank disables Discord channel notifications.", "notifications", BOTH, secret=True),
    _e("notifications.timeouts.http", "float", "Webhook timeout (s)", "Seconds to wait for a webhook or SMS service before giving up on a notification.", "notifications", AE, min=1, max=86400),
    _e("notifications.timeouts.smtp", "float", "Email timeout (s)", "Seconds to wait for the mail server before giving up on an email.", "notifications", AE, min=1, max=86400),
    # logging
    _e("logging.level", "choice", "Default log level", "Both services; per-service overrides below.", "logging", BOTH, choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"], common=True),
    _e("manager.log_level", "choice", "Manager log level", "Falls back to the default level.", "logging", MANAGER, choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]),
    _e("alarm_engine.log_level", "choice", "AE log level", "Falls back to the default level.", "logging", AE, choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]),
    _e("paths.log_max_bytes", "int", "Log file size limit", "Size in bytes at which a log file is rotated to a new one.", "logging", BOTH, min=1048576, max=10737418240),
    _e("paths.log_backup_count", "int", "Old log files kept", "How many rotated log files are kept for each service.", "logging", BOTH, min=1, max=1000),
    # timeouts & limits
    _e("manager.uploads.max_content_length", "int", "Max upload size", "Largest upload the dashboard accepts, in bytes.", "timeouts", MANAGER, min=1048576, max=10737418240),
    _e("manager.timeouts.generic_http", "float", "Proxied page timeout (s)", "Seconds to wait for a proxied tool page to answer.", "timeouts", MANAGER, min=1, max=86400),
    # history & alarm engine tuning
    _e("alarm_engine.history.downsampling.rollup_enabled", "bool", "Use summary history", "Serve long history ranges from pre-summarized data so charts load faster.", "history", AE),
    _e("alarm_engine.history.downsampling.rollup_every", "choice", "Summary interval", "How coarse the pre-summarized history data is. Takes effect after the existing rollup task is deleted in InfluxDB and the alarm engine is restarted.", "history", AE, choices=["1m", "5m", "10m", "30m", "1h"]),
    _e("alarm_engine.api_limits.history_since_minutes_max", "int", "Max history range (min)", "Longest time range a history chart can request, in minutes.", "history", AE, min=1, max=525600),
    _e("alarm_engine.api_limits.history_max_response_points", "int", "Max chart points", "Most data points returned per history chart; 0 means no limit.", "history", AE, min=0, max=100000),
    _e("alarm_engine.api_limits.export_since_minutes_max", "int", "Max export range (min)", "Longest time range a data export can cover, in minutes.", "history", AE, min=1, max=525600),
    _e("alarm_engine.caches.max_hosts_per_metric", "int", "Hosts kept per metric", "Most hosts the alarm engine remembers for each metric.", "alarm_engine", AE, min=1, max=100000),
    _e("alarm_engine.caches.metric_catalog_warmup_days", "int", "Metric lookback (days)", "Days of past data scanned at start-up to learn which metrics exist.", "alarm_engine", AE, min=1, max=365),
]

_BY_PATH = {e["path"]: e for e in CATALOG}


def entry_for(path: str) -> Optional[dict]:
    return _BY_PATH.get(path)


def is_hot(path: str) -> bool:
    e = _BY_PATH.get(path)
    return bool(e and e.get("hot"))


def secret_status(value) -> str:
    """'set' / 'unset' chip for a secret's current value."""
    if isinstance(value, list):
        return "set" if value else "unset"
    return "unset" if (value or "") in _UNSET_SECRETS else "set"


class _FileOnlySettings(Settings):
    """Settings variant fed ONLY by init kwargs — no env/file sources."""
    model_config = {"toml_file": None}

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings,
                                   env_settings, dotenv_settings,
                                   file_secret_settings):
        return (init_settings,)


def _snapshot():
    """Typed snapshot of the on-disk config so reads reflect saved-but-unapplied
    edits; falls back to the boot-time singleton."""
    try:
        import settings_toml_io
        path = settings_toml_io.resolve_config_path()
        if path.is_file():
            return _FileOnlySettings(**tomllib.loads(path.read_text(encoding="utf-8")))
    except Exception:
        pass  # unreadable/invalid file: serve the boot-time values below
    return settings


def _current(path: str, root=None):
    node = root if root is not None else settings
    for part in path.split("."):
        node = getattr(node, part, None)
        if node is None:
            return None
    return node


_DEFAULTS_CACHE: dict = {"value": None}


def defaults() -> dict:
    """{path: pydantic model default} for every non-secret entry; a secret
    never has a shipped default worth showing."""
    if _DEFAULTS_CACHE["value"] is not None:
        return dict(_DEFAULTS_CACHE["value"])
    out: dict[str, Any] = {}
    try:
        root = _FileOnlySettings()
    except Exception:
        _DEFAULTS_CACHE["value"] = {}
        return {}
    for e in CATALOG:
        if e["secret"]:
            continue
        val = _current(e["path"], root)
        if val is not None:
            out[e["path"]] = val
    _DEFAULTS_CACHE["value"] = out
    return dict(out)


def describe() -> dict:
    values: dict[str, Any] = {}
    secrets: dict[str, str] = {}
    snap = _snapshot()
    for e in CATALOG:
        cur = _current(e["path"], snap)
        if e["secret"]:
            secrets[e["path"]] = secret_status(cur)
        elif cur is not None:
            values[e["path"]] = cur
    return {
        "groups": [{"key": k, "title": t, "parent": GROUP_PARENTS.get(k)} for k, t in GROUPS],
        "entries": [dict(e) for e in CATALOG],
        "values": values,
        "secrets": secrets,
        "defaults": defaults(),
    }


def _coerce(entry: dict, value: Any):
    typ = entry["type"]
    if typ == "bool":
        if isinstance(value, bool):
            return value
        raise ValueError("expected true/false")
    if typ == "int":
        if isinstance(value, bool):
            raise ValueError("expected a number")
        v = int(value)
        if isinstance(value, float) and value != v:
            raise ValueError("expected a whole number")
    elif typ == "float":
        if isinstance(value, bool):
            raise ValueError("expected a number")
        v = float(value)
        if not math.isfinite(v):
            raise ValueError("must be a finite number")
    elif typ in ("str", "choice"):
        if not isinstance(value, str):
            raise ValueError("expected a string")
        v = value.strip()
        if typ == "choice" and v not in entry["choices"]:
            raise ValueError(f"must be one of: {', '.join(entry['choices'])}")
    elif typ == "time":
        if not isinstance(value, str) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value.strip()):
            raise ValueError("expected a time like 03:00")
        v = value.strip()
    elif typ in ("list", "chips"):
        if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
            raise ValueError("expected a list of strings")
        v = [x.strip() for x in value if x.strip()]
        if typ == "chips":
            bad = [x for x in v if x not in entry["choices"]]
            if bad:
                raise ValueError(f"unknown: {', '.join(bad)}")
    else:
        raise ValueError(f"unknown type {typ}")
    if entry.get("min") is not None and v < entry["min"]:
        raise ValueError(f"must be ≥ {entry['min']}")
    if entry.get("max") is not None and v > entry["max"]:
        raise ValueError(f"must be ≤ {entry['max']}")
    return v


def validate_and_coerce(changes: dict) -> tuple[dict, dict]:
    clean: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for path, value in changes.items():
        entry = _BY_PATH.get(path)
        if entry is None:
            errors[path] = "not an editable setting"
            continue
        if entry["secret"]:
            if value == "" or value == []:
                continue  # blank secret input = leave unchanged
            if value is None:
                clean[path] = [] if entry["type"] in ("list", "chips") else ""
                continue
        elif value is None:
            # None = remove the key, so the model default applies again.
            clean[path] = None
            continue
        try:
            clean[path] = _coerce(entry, value)
        except (ValueError, TypeError) as e:
            errors[path] = str(e)
    return clean, errors


_MISSING = object()


def file_catalog_values() -> "Optional[dict]":
    """Raw on-disk value per catalog path (_MISSING when the key is absent);
    None when the file can't be read."""
    try:
        import settings_toml_io
        path = settings_toml_io.resolve_config_path()
        data = tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except Exception:
        return None
    out: dict[str, Any] = {}
    for e in CATALOG:
        node: Any = data
        for part in e["path"].split("."):
            if not isinstance(node, dict) or part not in node:
                node = _MISSING
                break
            node = node[part]
        out[e["path"]] = node
    return out


# Raw file values at process start; pending_restart derives from drift off this.
_BOOT_FILE_VALUES = file_catalog_values()


def pending_restart_paths(now: "Optional[dict]" = None) -> list[str]:
    """Non-hot catalog paths whose on-disk value differs from the file this
    process started with. Stateless across UI saves, hand edits, and restarts."""
    if _BOOT_FILE_VALUES is None:
        return []
    if now is None:
        now = file_catalog_values()
    if now is None:
        return []
    return sorted(p for p, v in now.items()
                  if v != _BOOT_FILE_VALUES.get(p, _MISSING) and not is_hot(p))


def pending_restart_services(now: "Optional[dict]" = None) -> set[str]:
    """Services with at least one pending_restart_paths() entry."""
    return services_for(pending_restart_paths(now))


def services_for(paths) -> set[str]:
    out: set[str] = set()
    for p in paths:
        e = _BY_PATH.get(p)
        if e is None or is_hot(p):
            continue
        out |= {MANAGER, AE} if e["service"] == BOTH else {e["service"]}
    return out
