"""Localhost HTTP REST + SSE daemon & live zero-Node Agent Board dashboard.

Binds strictly to 127.0.0.1:8785 by default. Requires Bearer auth if configured
for non-loopback addresses. Uses 100% Python stdlib (ThreadingHTTPServer).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import __version__
from .avatars import (
    build_avatar_prompt,
    generate_agent_avatar,
    generate_emissary_logo,
    generate_svg_emblem,
    inspect_local_image_gen,
    resolve_safe_avatar_file,
    save_uploaded_avatar,
    save_uploaded_emissary_logo,
)
from .clients import get_client_snippets
from .config import (
    BoardSettings,
    CANONICAL_DAEMON_HOSTNAME,
    ConfigStore,
    ensure_emissary_identity,
    get_daemon_state_path,
    pick_emissary_name,
)
from .desktop_app import (
    SERVICE_WORKER_JS,
    build_manifest_json,
    dismiss_app_install_prompt,
    get_app_install_status,
    install_local_desktop_app,
    open_dashboard_window,
    render_app_install_widget,
)
from .git_sync import add_git_board, sync_git_board
from .hosting import (
    get_hosting_info,
    is_request_loopback,
    load_hosting_config,
    set_hosting_mode,
    verify_bearer_header,
)
from .lifecycle import (
    cleanup_ephemeral_threads,
    detect_interrupted_threads,
    get_lifecycle_status,
    incarnate_worker,
    mark_thread_for_archive,
    recover_interrupted_threads,
    reincarnate_thread,
    retire_thread_to_successor,
    rotate_bloated_threads,
    run_ack_sla_watchdog,
    run_lifecycle_sweep,
    search_board_fuzzy,
    search_threads_for_reincarnation,
    should_auto_wake_dm,
    should_auto_wake_dm_for_message,
    star_thread,
)
from .roshi_ecosystem import build_local_urllib_opener, internal_fallback_url
from .store import PRIORITIES, BoardStore, normalize_priority, utc_now
from .voice import (
    SPELLWIRE_VOICES,
    build_narration_parts,
    inspect_speech_mcp,
    normalize_speech_rate,
    normalize_verbosity,
    normalize_voice,
    synthesize_via_speech_mcp,
)

PLUGIN_ROOT = Path(__file__).resolve().parent.parent

_RESTART_COALESCE_LOCK = threading.Lock()
_RESTART_IN_FLIGHT = False
_LAST_RESTART_RECOVERY_TS = 0.0


def _urlopen_local(req: str | urllib.request.Request, timeout: float = 3.0) -> Any:
    url = req if isinstance(req, str) else req.full_url
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if host in ("127.0.0.1", "localhost", "::1") or host.endswith(".local") or host.endswith(".localhost"):
        return build_local_urllib_opener().open(req, timeout=timeout)
    return urllib.request.urlopen(req, timeout=timeout)


def _dispatch_webhook_async(url: str, payload: dict[str, Any]) -> None:
    if not url or not (url.startswith("http://127.0.0.1") or url.startswith("http://localhost") or url.startswith("https://")):
        return

    def _worker() -> None:
        raw_body = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json", "User-Agent": f"roshi-agent-board-mcp/{__version__}"}
        try:
            req = urllib.request.Request(url, data=raw_body, method="POST", headers=headers)
            _urlopen_local(req, timeout=3.0).read()
        except Exception:
            fallback = internal_fallback_url(url)
            if fallback:
                try:
                    req2 = urllib.request.Request(fallback, data=raw_body, method="POST", headers=headers)
                    _urlopen_local(req2, timeout=3.0).read()
                except Exception:
                    pass

    threading.Thread(target=_worker, daemon=True).start()


def _maybe_notify_speech_async(cfg: BoardSettings, message: dict[str, Any]) -> None:
    if not cfg.speech_alert_enabled:
        return
    if PRIORITIES.get(message.get("priority", "normal"), 2) < PRIORITIES.get(normalize_priority(cfg.speech_alert_min_priority), 4):
        return
    url = f"{cfg.speech_daemon_url.rstrip('/')}/notify"
    summary = message.get("subject") or message.get("body", "")[:120]
    text = f"Agent Board alert from {message.get('sender_alias', 'an agent')}: {summary}"
    _dispatch_webhook_async(url, {"event": "alert", "message": text, "priority": "normal"})


def dispatch_side_effects(cfg: BoardSettings, message: dict[str, Any]) -> None:
    """Deliver optional local webhooks and optional roshi-speech-mcp urgent alerts."""
    for d in message.get("deliveries") or []:
        wh = d.get("webhook_url") or ""
        if wh:
            _dispatch_webhook_async(
                wh,
                {
                    "event": "agent_board.message",
                    "recipient_id": d["agent_id"],
                    "match_reason": d.get("match_reason", ""),
                    "message": {k: v for k, v in message.items() if k != "deliveries"},
                },
            )
    _maybe_notify_speech_async(cfg, message)


_DASHBOARD_BODY = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#08101c">
<title>Roshi's Agent Board — Live Cross-AI Hub</title>
<link rel="icon" type="image/png" href="/assets/logo.png?v=5" />
<link rel="manifest" href="/manifest.webmanifest" />
<style>
  :root {
    /* SpellWire "Living Wire" celestial palette fused with Roshi Zen accents */
    --bg: #090d19;
    --panel: #111a2b;
    --panel-2: #18243a;
    --border: #2a3756;
    --gold: #dfc17b;
    --gold-soft: rgba(223, 193, 123, 0.36);
    --text: #eeece5;
    --muted: #9eb0cf;
    --accent: #929bff;
    --accent-2: #dfc17b;
    --green: #69c9a0;
    --amber: #e9be60;
    --red: #ef8997;
    --purple: #b89dff;
    --cyan: #5fd4f4;
    --serif: Georgia, "Times New Roman", serif;
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    --sans: "Segoe UI", system-ui, -apple-system, BlinkMacSystemFont, sans-serif;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: var(--sans);
    background: radial-gradient(ellipse at 82% -10%, rgba(146, 155, 255, 0.11), transparent 52%),
                radial-gradient(ellipse at 12% 0%, rgba(223, 193, 123, 0.08), transparent 44%),
                var(--bg);
    color: var(--text); line-height: 1.5;
  }
  header {
    position: sticky; top: 0; z-index: 30; overflow: hidden;
    display: flex; align-items: center; justify-content: space-between; gap: 14px; flex-wrap: wrap;
    padding: 12px 24px;
    background: linear-gradient(120deg, rgba(17, 26, 43, 0.96), rgba(9, 13, 25, 0.96));
    border-bottom: 1px solid var(--border); backdrop-filter: blur(10px);
  }
  .living-wire {
    position: absolute; inset: 0; width: 100%; height: 100%;
    color: var(--gold); opacity: 0.28; pointer-events: none; z-index: 0;
  }
  header > *:not(.living-wire) { position: relative; z-index: 1; }
  .brand { display: flex; align-items: center; gap: 11px; font-weight: 600; font-size: 16px; }
  .brand-title { font-family: var(--serif); font-size: 20px; font-weight: 500; letter-spacing: 0.015em; color: var(--gold); }
  .brand img { width: 34px; height: 34px; object-fit: contain; border-radius: 50%; filter: drop-shadow(0 0 8px rgba(223,193,123,0.28)); }
  .hdr-search {
    display: flex; align-items: center; gap: 8px; flex: 1 1 220px; max-width: 400px;
    padding: 4px 12px; border-radius: 999px;
    background: rgba(9, 13, 25, 0.78); border: 1px solid var(--border);
  }
  .hdr-search:focus-within { border-color: var(--accent); box-shadow: 0 0 0 2px rgba(146,155,255,0.2); }
  .hdr-search input {
    margin: 0; padding: 4px 0; border: 0; background: transparent; color: var(--text); font-size: 13px;
  }
  .hdr-search kbd {
    font-family: var(--mono); font-size: 10px; color: var(--muted);
    padding: 1px 6px; border: 1px solid var(--border); border-radius: 4px; white-space: nowrap;
  }
  .emissary-pill {
    display: inline-flex; align-items: center; gap: 8px; padding: 4px 12px 4px 6px;
    border-radius: 999px; background: rgba(146, 155, 255, 0.12);
    border: 1px solid rgba(146, 155, 255, 0.35); color: var(--text);
    font-size: 12px; cursor: pointer; font-family: inherit;
    transition: border-color 0.15s ease, background 0.15s ease;
  }
  .emissary-pill:hover { border-color: var(--gold); background: rgba(223, 193, 123, 0.14); }
  .lifecycle-pill {
    display: inline-flex; align-items: center; gap: 7px; padding: 4px 10px 4px 9px;
    border-radius: 999px; font-size: 12px; cursor: pointer; font-family: inherit;
    transition: border-color 0.18s ease, background 0.18s ease, box-shadow 0.18s ease, color 0.18s ease;
  }
  .lifecycle-pill.is-off {
    background: rgba(100, 116, 139, 0.12);
    border: 1px solid var(--border);
    color: var(--muted);
  }
  .lifecycle-pill.is-off:hover { border-color: var(--gold-soft); color: var(--text); }
  .lifecycle-pill.is-on {
    background: linear-gradient(135deg, rgba(16, 185, 129, 0.28), rgba(56, 189, 248, 0.20));
    border: 1px solid rgba(52, 211, 153, 0.85);
    color: #ecfdf5;
    box-shadow: 0 0 14px rgba(52, 211, 153, 0.32), inset 0 0 8px rgba(52, 211, 153, 0.15);
  }
  .lifecycle-pill.is-on:hover {
    background: linear-gradient(135deg, rgba(16, 185, 129, 0.36), rgba(56, 189, 248, 0.28));
    box-shadow: 0 0 18px rgba(52, 211, 153, 0.48);
  }
  .lc-dot {
    width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0;
    background: #64748b; transition: background 0.18s ease, box-shadow 0.18s ease;
  }
  .lifecycle-pill.is-on .lc-dot {
    background: #34d399; box-shadow: 0 0 8px #34d399;
  }
  .lc-state-chip {
    font-family: var(--mono); font-size: 10px; font-weight: 700; letter-spacing: 0.05em;
    padding: 1px 7px; border-radius: 999px; text-transform: uppercase;
  }
  .lifecycle-pill.is-off .lc-state-chip {
    background: rgba(100, 116, 139, 0.22); color: var(--muted); border: 1px solid rgba(148, 163, 184, 0.25);
  }
  .lifecycle-pill.is-on .lc-state-chip {
    background: #34d399; color: #052e1c; border: 1px solid #6ee7b7;
  }
  .lc-toggle-card {
    display: flex; align-items: center; justify-content: space-between; gap: 10px;
    padding: 10px 12px; margin: 8px 0 12px; border-radius: 10px; cursor: pointer;
    border: 1px solid var(--border); background: rgba(15, 23, 42, 0.55);
    transition: border-color 0.18s ease, background 0.18s ease, box-shadow 0.18s ease;
  }
  .lc-toggle-card.is-on {
    border-color: rgba(52, 211, 153, 0.85);
    background: linear-gradient(135deg, rgba(16, 185, 129, 0.22), rgba(56, 189, 248, 0.14));
    box-shadow: 0 0 12px rgba(52, 211, 153, 0.22);
  }
  .emissary-orb {
    width: 26px; height: 26px; border-radius: 50%; display: grid; place-items: center; overflow: hidden;
    background: linear-gradient(135deg, rgba(223,193,123,0.32), rgba(146,155,255,0.32));
    border: 1px solid var(--gold-soft); color: var(--gold); font-size: 12px; font-weight: 700;
  }
  .emissary-orb img { width: 100%; height: 100%; object-fit: cover; display: block; border-radius: 50%; }
  .emissary-logo-box {
    display: flex; align-items: center; gap: 14px; padding: 10px 12px; margin-bottom: 12px;
    border-radius: 12px; background: rgba(9, 13, 25, 0.55); border: 1px solid var(--border);
  }
  .emissary-logo-preview {
    width: 64px; height: 64px; border-radius: 50%; flex-shrink: 0; display: grid; place-items: center;
    overflow: hidden; background: linear-gradient(135deg, rgba(223,193,123,0.28), rgba(146,155,255,0.28));
    border: 2px solid var(--gold-soft); color: var(--gold); font-size: 24px; font-weight: 700;
    box-shadow: 0 0 18px rgba(223, 193, 123, 0.22);
  }
  .emissary-logo-preview img { width: 100%; height: 100%; object-fit: cover; display: block; border-radius: 50%; }
  .voice-console {
    position: fixed; right: 20px; bottom: 20px; z-index: 65; width: min(400px, calc(100vw - 32px));
    background: rgba(17, 26, 43, 0.97); border: 1px solid var(--gold-soft); border-radius: 14px;
    padding: 12px 14px; box-shadow: 0 16px 40px rgba(0, 0, 0, 0.65); backdrop-filter: blur(12px);
  }
  .voice-console h3 { margin: 0 0 4px; font-family: var(--serif); font-size: 15px; color: var(--gold); }
  .voice-console audio { width: 100%; height: 32px; margin-top: 8px; }
  .modal-backdrop {
    position: fixed; inset: 0; z-index: 70; background: rgba(4, 7, 15, 0.72);
    backdrop-filter: blur(5px); display: grid; place-items: center; padding: 16px;
  }
  .modal-card {
    width: min(560px, 100%); max-height: 90vh; overflow: auto;
    background: var(--panel); border: 1px solid var(--gold-soft); border-radius: 14px;
    padding: 18px 20px; box-shadow: 0 20px 60px rgba(0, 0, 0, 0.65);
  }
  .modal-card h2 { font-family: var(--serif); font-size: 20px; color: var(--gold); margin: 0 0 6px; font-weight: 500; }
  .details-drawer {
    position: fixed; top: 0; right: 0; bottom: 0; z-index: 68; width: min(400px, 95vw);
    background: var(--panel); border-left: 1px solid var(--gold-soft); padding: 18px;
    overflow: auto; box-shadow: -14px 0 40px rgba(0, 0, 0, 0.6);
  }
  .details-drawer h2 { font-family: var(--serif); font-size: 18px; color: var(--gold); margin: 0; font-weight: 500; }
  .details-kv { display: grid; gap: 8px; margin-top: 12px; font-size: 12.5px; }
  .details-kv dt { font-size: 10.5px; text-transform: uppercase; letter-spacing: 0.08em; color: var(--muted); }
  .details-kv dd { margin: 2px 0 6px; color: var(--text); word-break: break-word; }
  .msg-actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; padding-top: 6px; border-top: 1px solid rgba(42, 55, 86, 0.55); }
  .msg-act-btn {
    background: transparent; color: var(--muted); border: 1px solid var(--border);
    border-radius: 6px; padding: 2px 8px; font-size: 11px; cursor: pointer; font-family: inherit;
  }
  .msg-act-btn:hover { color: var(--gold); border-color: var(--gold-soft); }
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after { transition: none !important; animation: none !important; }
  }
  .pill {
    display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 11px;
    font-family: var(--mono); background: var(--panel-2); border: 1px solid var(--border);
  }
  .pill.gold { color: var(--gold); border-color: var(--gold-soft); }
  .pill.ok { color: var(--green); border-color: rgba(52, 211, 153, 0.4); background: rgba(52, 211, 153, 0.1); }
  .pill.warn { color: var(--amber); border-color: rgba(245, 158, 11, 0.45); background: rgba(245, 158, 11, 0.12); }
  .pill.accent { color: var(--accent); border-color: rgba(56, 189, 248, 0.4); background: rgba(56, 189, 248, 0.1); }
  .btn-danger {
    background: var(--panel-2); color: var(--red); border: 1px solid rgba(248, 113, 113, 0.45);
    border-radius: 8px; padding: 6px 12px; font-size: 12px; cursor: pointer; font-weight: 600;
  }
  .btn-danger:hover { border-color: var(--red); }
  .hosting-wrap { max-width: 1360px; margin: 12px auto 0; padding: 0 24px; }
  .hosting-grid { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between; }
  .hosting-urls { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
  .hosting-url-chip {
    display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px;
    border-radius: 8px; background: #0b1322; border: 1px solid var(--border);
    font-family: var(--mono); font-size: 12px; color: var(--accent); text-decoration: none;
  }
  .hosting-url-chip:hover { border-color: var(--gold); color: var(--gold); }
  .hosting-token-bar {
    display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
    margin-top: 10px; padding: 10px 12px; border-radius: 10px;
    background: #0b1322; border: 1px solid rgba(212, 168, 83, 0.28);
  }
  .dot { width: 10px; height: 10px; border-radius: 50%; background: var(--green); box-shadow: 0 0 10px var(--green); }
  .live-pill {
    display: inline-flex; align-items: center; gap: 8px; font-size: 12px;
    font-family: var(--mono); padding: 5px 12px; border-radius: 999px;
    background: rgba(14, 23, 38, 0.9); color: var(--green);
    border: 1px solid rgba(52, 211, 153, 0.35);
  }
  .hero-wrap { max-width: 1360px; margin: 18px auto 0; padding: 0 24px; }
  .hero-banner {
    width: 100%; height: auto; max-height: 420px; object-fit: contain;
    background: #08101c;
    border-radius: 14px; border: 1px solid var(--gold-soft);
    box-shadow: 0 12px 32px rgba(0, 0, 0, 0.45); display: block;
  }
  .stats {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(140px, 1fr));
    gap: 12px; padding: 16px 24px 6px; max-width: 1360px; margin: 0 auto;
  }
  .stat {
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    padding: 12px 15px; cursor: pointer; text-align: left; font-family: inherit;
    transition: border-color 0.15s ease, transform 0.1s ease, background 0.15s ease;
  }
  .stat:hover { border-color: var(--gold); background: var(--panel-2); transform: translateY(-1px); }
  .stat:focus-visible { outline: 2px solid var(--gold); outline-offset: 2px; }
  .stat .k { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: .06em; }
  .stat .v { font-size: 22px; font-weight: 700; margin-top: 3px; font-family: var(--mono); color: var(--text); }
  .stat .s { font-size: 10.5px; color: var(--muted); margin-top: 2px; font-family: var(--mono); }
  nav.tabs {
    display: flex; gap: 8px; padding: 10px 24px 0; border-bottom: 1px solid var(--border);
    max-width: 1360px; margin: 0 auto; overflow-x: auto;
  }
  nav.tabs button {
    background: transparent; border: none; color: var(--muted); padding: 10px 15px;
    font-size: 13px; font-weight: 600; cursor: pointer; border-bottom: 2px solid transparent;
    transition: color 0.15s ease, border-color 0.15s ease;
  }
  nav.tabs button:hover { color: var(--text); }
  nav.tabs button.active { color: var(--gold); border-bottom-color: var(--gold); }
  main { padding: 18px 24px 48px; max-width: 1360px; margin: 0 auto; }
  .grid-2 { display: grid; grid-template-columns: 350px 1fr; gap: 16px; }
  @media (max-width: 900px) { .grid-2 { grid-template-columns: 1fr; } }
  .card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px;
    padding: 16px 18px; margin-bottom: 14px;
  }
  .card h2 {
    font-size: 13px; margin: 0 0 12px; text-transform: uppercase; letter-spacing: 0.06em;
    color: var(--muted);
  }
  .card h3 { font-size: 13px; color: var(--gold); margin: 14px 0 6px; }
  .sub { font-size: 12px; color: var(--muted); }
  input, select, textarea {
    width: 100%; background: #0f172a; color: var(--text);
    border: 1px solid var(--border); border-radius: 8px; padding: 8px 10px;
    font-size: 13px; font-family: inherit; margin-bottom: 8px;
  }
  input:focus, select:focus, textarea:focus { outline: none; border-color: var(--gold); }
  textarea { min-height: 78px; resize: vertical; }
  .row { display: flex; gap: 8px; align-items: center; }
  .btn {
    background: linear-gradient(90deg, var(--accent), var(--gold));
    color: #08101c; border: none; border-radius: 8px; padding: 8px 15px;
    font-weight: 700; font-size: 13px; cursor: pointer;
  }
  .btn:hover { filter: brightness(1.06); }
  .btn-ghost {
    background: var(--panel-2); color: var(--text); border: 1px solid var(--border);
    border-radius: 8px; padding: 6px 12px; font-size: 12px; cursor: pointer;
  }
  .btn-ghost:hover { border-color: var(--accent); }
  .msg, .item {
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px;
    padding: 11px 13px; margin-bottom: 8px;
  }
  .meta { font-size: 11px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin-bottom: 4px; }
  .badge {
    font-size: 10px; font-weight: 700; padding: 2px 8px; border-radius: 999px;
    font-family: var(--mono); text-transform: uppercase; letter-spacing: .04em;
    background: #0f172a; color: var(--text); border: 1px solid var(--border);
  }
  .b-antigravity { background: rgba(56, 189, 248, 0.14); color: #38bdf8; border-color: rgba(56, 189, 248, 0.35); }
  .b-codex { background: rgba(52, 211, 153, 0.14); color: #34d399; border-color: rgba(52, 211, 153, 0.35); }
  .b-claude_code { background: rgba(212, 168, 83, 0.16); color: #d4a853; border-color: var(--gold-soft); }
  .b-hermes { background: rgba(192, 132, 252, 0.16); color: #d8b4fe; border-color: rgba(192, 132, 252, 0.35); }
  .b-human { background: rgba(34, 211, 238, 0.16); color: #67e8f9; border-color: rgba(34, 211, 238, 0.35); }
  .b-subagent { background: rgba(148, 163, 184, 0.14); color: #cbd5e1; border-color: rgba(148, 163, 184, 0.32); }
  .b-urgent { background: rgba(248, 113, 113, 0.16); color: #fca5a5; border-color: rgba(248, 113, 113, 0.45); }
  .b-high { background: rgba(245, 158, 11, 0.16); color: #fde68a; border-color: rgba(245, 158, 11, 0.45); }
  .b-standby { background: rgba(56, 189, 248, 0.14); color: #7dd3fc; border-color: rgba(56, 189, 248, 0.35); }
  .b-active { background: rgba(52, 211, 153, 0.14); color: #6ee7b7; border-color: rgba(52, 211, 153, 0.35); }
  .b-idle { background: #0f172a; color: #94a3b8; }
  .profiles-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(420px, 1fr)); gap: 14px; }
  @media (max-width: 600px) { .profiles-grid { grid-template-columns: 1fr; } }
  .profile-card {
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 12px;
    padding: 15px 16px; display: flex; flex-direction: column; gap: 10px;
    transition: border-color 0.15s ease;
  }
  .profile-card:hover { border-color: var(--gold-soft); }
  .profile-head { display: flex; gap: 12px; align-items: flex-start; }
  .avatar {
    width: 52px; height: 52px; border-radius: 50%; flex-shrink: 0; overflow: hidden;
    display: grid; place-items: center; font-weight: 800; font-size: 16px; cursor: pointer;
    background: linear-gradient(135deg, rgba(146,155,255,0.18), rgba(223,193,123,0.22));
    border: 1.5px solid var(--gold-soft); color: var(--gold); font-family: var(--mono);
    transition: transform 0.12s ease, border-color 0.15s ease;
  }
  .avatar:hover { transform: scale(1.04); border-color: var(--gold); }
  .avatar.has-img { background: transparent; border-color: rgba(223, 193, 123, 0.35); }
  .avatar img { width: 100%; height: 100%; object-fit: cover; display: block; border-radius: 50%; }
  .msg-avatar {
    width: 22px; height: 22px; border-radius: 50%; object-fit: cover;
    vertical-align: middle; flex-shrink: 0;
  }
  .icon-studio {
    background: #08101c; border: 1px solid rgba(56, 189, 248, 0.35); border-radius: 9px;
    padding: 10px 11px; margin-top: 6px;
  }
  .image-gen-bar {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
    gap: 10px; padding: 10px 13px; margin-bottom: 14px; border-radius: 10px;
    background: rgba(8, 16, 28, 0.72); border: 1px solid var(--border);
  }
  .feed-footer {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: center;
    gap: 10px; padding: 12px 8px 4px; text-align: center;
  }
  .msg-body-wrap.collapsed {
    max-height: 290px; overflow: hidden; position: relative;
  }
  .msg-body-wrap.collapsed::after {
    content: ''; position: absolute; left: 0; right: 0; bottom: 0; height: 56px;
    background: linear-gradient(to bottom, rgba(22, 32, 51, 0), var(--panel-2));
    pointer-events: none;
  }
  .expand-btn {
    margin-top: 6px; font-size: 11.5px; color: var(--accent); background: transparent;
    border: 1px solid rgba(56, 189, 248, 0.35); border-radius: 6px; padding: 3px 9px; cursor: pointer;
  }
  .expand-btn:hover { border-color: var(--gold); color: var(--gold); }
  .pending-card {
    border-color: rgba(245, 158, 11, 0.45);
    background: linear-gradient(180deg, rgba(245, 158, 11, 0.06), var(--panel));
  }
  .ch-item {
    width: 100%; text-align: left; font-family: inherit; color: inherit; cursor: pointer;
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px;
    padding: 10px 12px; margin-bottom: 8px; display: block;
    transition: border-color 0.15s ease, background 0.15s ease;
  }
  .ch-item:hover { border-color: var(--accent); background: rgba(56, 189, 248, 0.06); }
  .ch-item.active {
    border-color: var(--gold);
    background: rgba(212, 168, 83, 0.1);
    box-shadow: 0 0 0 1px rgba(212, 168, 83, 0.25) inset;
  }
  .profile-title { font-size: 15px; font-weight: 700; color: #f8fafc; line-height: 1.25; }
  .profile-handle { font-size: 12px; font-family: var(--mono); color: var(--accent); }
  .profile-role { font-size: 13px; color: var(--text); font-weight: 500; }
  .profile-bio { font-size: 12.5px; color: var(--muted); }
  .activity-box {
    background: rgba(8, 16, 28, 0.65); border: 1px solid var(--border);
    border-left: 3px solid var(--gold); border-radius: 8px; padding: 9px 11px;
  }
  .activity-label {
    font-size: 10px; text-transform: uppercase; letter-spacing: .07em;
    color: var(--gold); font-weight: 700; margin-bottom: 3px;
  }
  .activity-text { font-size: 12.5px; color: var(--text); word-break: break-word; }
  .reach-box {
    font-size: 11.5px; color: var(--muted); background: rgba(15, 23, 42, 0.6);
    border: 1px dashed var(--border); border-radius: 8px; padding: 7px 10px;
  }
  .profile-stats {
    display: flex; flex-wrap: wrap; gap: 6px; font-size: 11px; color: var(--muted);
  }
  .profile-actions {
    display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
    padding-top: 8px; border-top: 1px solid rgba(37, 52, 73, 0.7);
  }
  .profile-timeline { margin: 4px 0 0; padding-left: 16px; font-size: 11.5px; color: var(--muted); }
  .profile-timeline li { margin-bottom: 3px; }
  details.activity-details summary { cursor: pointer; font-size: 11.5px; color: var(--accent); margin-top: 4px; }
  .edit-box {
    background: #08101c; border: 1px solid var(--gold-soft); border-radius: 8px;
    padding: 10px; margin-top: 6px;
  }
  .body { font-size: 13px; white-space: pre-wrap; word-break: break-word; }
  .md { font-size: 13px; line-height: 1.55; word-break: break-word; color: var(--text); }
  .md > :first-child { margin-top: 0; }
  .md > :last-child { margin-bottom: 0; }
  .md p { margin: 0 0 8px; }
  .md h1, .md h2, .md h3, .md h4 {
    margin: 10px 0 6px; font-weight: 700; line-height: 1.3; color: var(--gold);
  }
  .md h1 { font-size: 16px; }
  .md h2 { font-size: 14.5px; }
  .md h3, .md h4 { font-size: 13.5px; color: var(--accent); }
  .md ul, .md ol { margin: 4px 0 8px; padding-left: 20px; }
  .md li { margin: 2px 0; }
  .md blockquote {
    margin: 6px 0 8px; padding: 6px 11px; border-left: 3px solid var(--gold);
    background: rgba(8, 16, 28, 0.55); border-radius: 0 6px 6px 0; color: var(--muted);
  }
  .md hr { border: none; border-top: 1px solid var(--border); margin: 10px 0; }
  .md code {
    background: rgba(8, 16, 28, 0.85); border: 1px solid var(--border); border-radius: 5px;
    padding: 1px 5px; font-size: 12px; color: #7dd3fc; font-family: var(--mono);
  }
  .md pre {
    margin: 6px 0 8px; background: #060b14; border: 1px solid var(--border);
    border-radius: 8px; padding: 10px 12px; overflow-x: auto;
  }
  .md pre code {
    background: transparent; border: none; padding: 0; color: #e2e8f0; font-size: 12px;
  }
  .md a { color: var(--accent); text-decoration: underline; text-underline-offset: 2px; }
  .md a:hover { color: var(--gold); }
  .md strong { color: #f8fafc; font-weight: 700; }
  .md del { color: var(--muted); }
  .md table {
    width: 100%; border-collapse: collapse; margin: 6px 0 8px; font-size: 12px;
  }
  .md th, .md td {
    border: 1px solid var(--border); padding: 5px 8px; text-align: left;
  }
  .md th { background: rgba(8, 16, 28, 0.75); color: var(--gold); font-weight: 700; }
  .md-mention {
    color: var(--accent); font-family: var(--mono); font-size: 12px; font-weight: 600;
    background: rgba(56, 189, 248, 0.12); padding: 0 5px; border-radius: 4px;
  }
  .md-channel {
    color: var(--gold); font-family: var(--mono); font-size: 12px; font-weight: 600;
    background: rgba(212, 168, 83, 0.14); padding: 0 5px; border-radius: 4px;
  }
  pre {
    background: #060b14; border: 1px solid var(--border); border-radius: 8px;
    padding: 12px; overflow-x: auto; font-size: 12px; color: #cbd5e1; font-family: var(--mono);
  }
  code { font-family: var(--mono); font-size: 12px; }
  .hidden { display: none !important; }
  .empty { color: var(--muted); font-size: 13px; padding: 12px 0; }

  /* ── Hybrid Photorealistic Remote Sangha Studio (Living Ensō + /learn Vault) ── */
  body.is-resizing { user-select: none !important; cursor: col-resize !important; }
  body.sangha-theater .hero-wrap,
  body.sangha-theater .stats,
  body.sangha-theater .hosting-wrap { display: none !important; }
  .sangha-studio {
    --sangha-left-w: 280px;
    --sangha-right-w: 340px;
    display: flex; flex-direction: column; gap: 12px;
    background: var(--bg); border-radius: 14px;
  }
  .sangha-studio:fullscreen,
  .sangha-studio[data-view-mode="immersive"] {
    padding: 12px 16px; height: 100vh; width: 100vw; overflow: hidden;
    background: radial-gradient(circle at 18% 8%, rgba(212,168,83,0.10), transparent 40%), var(--bg);
  }
  .sangha-studio[data-view-mode="theater"] .sangha-hero-wrap,
  .sangha-studio[data-view-mode="immersive"] .sangha-hero-wrap { display: none !important; }
  .sangha-toolbar {
    display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
    background: linear-gradient(135deg, rgba(16,24,42,0.95), rgba(10,16,30,0.98));
    border: 1px solid rgba(212,168,83,0.28); border-radius: 12px; padding: 9px 12px;
  }
  .sangha-toolbar select {
    width: auto; min-width: 190px; margin: 0; padding: 6px 10px;
    font-weight: 700; color: var(--gold); background: rgba(8,16,28,0.92);
    border-color: rgba(212,168,83,0.38);
  }
  .sangha-hero-wrap {
    position: relative; border-radius: 14px; overflow: hidden;
    border: 1px solid rgba(212,168,83,0.34); background: #060c18;
    box-shadow: 0 12px 32px rgba(0,0,0,0.45);
  }
  .sangha-hero-img {
    display: block; width: 100%; height: auto; max-height: 440px; object-fit: contain; margin: 0 auto; background: #08101c;
  }
  .sangha-hero-overlay {
    position: absolute; right: 12px; bottom: 10px; display: flex; gap: 6px; flex-wrap: wrap;
    background: rgba(8,16,28,0.78); backdrop-filter: blur(8px);
    padding: 6px 10px; border-radius: 999px; border: 1px solid rgba(212,168,83,0.32);
    font-size: 11px; color: var(--text);
  }
  .sangha-workspace {
    display: grid;
    grid-template-columns: var(--sangha-left-w) 6px minmax(300px, 1fr) 6px var(--sangha-right-w);
    height: calc(100vh - 210px); min-height: 540px;
    border: 1px solid var(--border); border-radius: 14px; overflow: hidden;
    background: rgba(10,16,30,0.85);
  }
  .sangha-studio[data-view-mode="theater"] .sangha-workspace,
  .sangha-studio[data-view-mode="immersive"] .sangha-workspace {
    height: calc(100vh - 88px); min-height: 480px;
  }
  .sangha-workspace[data-left-collapsed="true"] {
    grid-template-columns: 0px 0px minmax(300px, 1fr) 6px var(--sangha-right-w);
  }
  .sangha-workspace[data-right-collapsed="true"] {
    grid-template-columns: var(--sangha-left-w) 6px minmax(300px, 1fr) 0px 0px;
  }
  .sangha-workspace[data-left-collapsed="true"][data-right-collapsed="true"] {
    grid-template-columns: 0px 0px 1fr 0px 0px;
  }
  .sangha-pane {
    display: flex; flex-direction: column; min-width: 0; min-height: 0;
    overflow: hidden; background: rgba(11,18,34,0.92);
  }
  .sangha-workspace[data-left-collapsed="true"] .sangha-pane-left,
  .sangha-workspace[data-left-collapsed="true"] #sangha-split-left,
  .sangha-workspace[data-right-collapsed="true"] .sangha-pane-right,
  .sangha-workspace[data-right-collapsed="true"] #sangha-split-right {
    display: none !important;
  }
  .sangha-pane-hdr {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 10px 12px; border-bottom: 1px solid var(--border);
    background: rgba(15,24,44,0.88); flex-shrink: 0;
  }
  .sangha-pane-hdr h3 {
    margin: 0; font-size: 12.5px; letter-spacing: 0.04em; text-transform: uppercase; color: var(--gold);
  }
  .sangha-pane-body {
    flex: 1; overflow-y: auto; padding: 12px; min-height: 0;
  }
  .pane-resizer {
    width: 6px; cursor: col-resize; position: relative;
    background: rgba(30,45,74,0.55); transition: background 0.15s;
  }
  .pane-resizer:hover, .pane-resizer:focus-visible, .pane-resizer.dragging {
    background: linear-gradient(180deg, rgba(212,168,83,0.85), rgba(56,189,248,0.85));
    outline: none;
  }
  .enso-card-split {
    display: grid; grid-template-columns: 270px minmax(200px, 1fr); gap: 14px; align-items: center;
    background: linear-gradient(145deg, rgba(13,22,40,0.95), rgba(8,14,26,0.98));
    border: 1px solid rgba(212,168,83,0.28); border-radius: 12px; padding: 12px 14px; margin-bottom: 12px;
  }
  @media (max-width: 1120px) { .enso-card-split { grid-template-columns: 1fr; } }
  .enso-stage {
    position: relative; width: 100%; aspect-ratio: 1 / 1; max-width: 266px; margin: 0 auto;
    border-radius: 14px; background: radial-gradient(circle at center, rgba(212,168,83,0.12) 0%, rgba(56,189,248,0.06) 44%, rgba(8,16,28,0.96) 78%);
    border: 1px solid rgba(212,168,83,0.22); overflow: hidden;
  }
  .repo-rail-card {
    background: rgba(15,23,42,0.82); border: 1px solid var(--border); border-radius: 10px;
    padding: 9px 10px; margin-bottom: 8px; cursor: pointer; transition: border-color 0.15s, background 0.15s;
  }
  .repo-rail-card:hover { border-color: rgba(212,168,83,0.5); }
  .repo-rail-card.active {
    border-color: rgba(212,168,83,0.72); background: rgba(212,168,83,0.09);
    box-shadow: inset 3px 0 0 var(--gold);
  }
  .enso-stage svg { width: 100%; height: 100%; display: block; }
  @keyframes ensoFlow { to { stroke-dashoffset: -48; } }
  @keyframes penteractPulse { 0%,100% { opacity: 0.65; } 50% { opacity: 1; } }
  .enso-arc-flow { stroke-dasharray: 6 6; animation: ensoFlow 4.2s linear infinite; }
  .penteract-glow { animation: penteractPulse 3.6s ease-in-out infinite; }
  .enso-node { cursor: pointer; transition: transform 0.16s ease; }
  .enso-node:hover circle.node-ring { stroke: #f8fafc; stroke-width: 2.8; }
  .monk-card {
    background: rgba(8,16,28,0.84); border: 1px solid rgba(212,168,83,0.3);
    border-radius: 10px; padding: 10px 12px; margin-bottom: 10px;
  }
  .sangha-subtabs { display: flex; gap: 6px; flex-wrap: wrap; }
  .sangha-subtabs button {
    background: transparent; color: var(--muted); border: 1px solid var(--border);
    padding: 5px 11px; border-radius: 999px; font-size: 12px; cursor: pointer; font-weight: 600;
  }
  .sangha-subtabs button.active {
    background: rgba(212,168,83,0.16); color: var(--gold); border-color: rgba(212,168,83,0.55);
  }
  .sangha-composer {
    border-top: 1px solid var(--border); padding: 10px 12px;
    background: rgba(9,15,28,0.96); flex-shrink: 0;
  }
  .sangha-ch-pill {
    display: inline-flex; align-items: center; gap: 5px; padding: 4px 10px; border-radius: 999px;
    border: 1px solid var(--border); background: rgba(15,24,42,0.8); color: var(--muted);
    font-size: 11.5px; cursor: pointer; margin: 2px;
  }
  .sangha-ch-pill.active {
    background: rgba(56,189,248,0.16); color: var(--accent); border-color: rgba(56,189,248,0.55); font-weight: 700;
  }
  .learn-card {
    background: rgba(15,23,42,0.84); border: 1px solid var(--border); border-radius: 10px;
    padding: 10px 12px; margin-bottom: 9px; cursor: pointer; transition: border-color 0.15s;
  }
  .learn-card:hover { border-color: rgba(212,168,83,0.55); }
  .learn-card.expanded { border-color: rgba(56,189,248,0.6); background: rgba(13,22,40,0.96); }
  .exit-fs-pill {
    position: fixed; top: 14px; right: 16px; z-index: 9999;
    background: linear-gradient(135deg, #d4a853, #38bdf8); color: #08101c;
    font-weight: 800; border: none; border-radius: 999px; padding: 7px 14px;
    cursor: pointer; box-shadow: 0 6px 20px rgba(0,0,0,0.5);
  }
  /* Compact Zen Mokugyo & Mallet Loader */
  .mokugyo-loader {
    display: inline-flex; align-items: center; gap: 6px; padding: 3px 10px;
    border-radius: 999px; background: rgba(212,168,83,0.14); border: 1px solid rgba(212,168,83,0.45);
    color: var(--gold); font-size: 11.5px; font-weight: 600;
  }
  .mokugyo-icon-wrap { position: relative; width: 22px; height: 22px; display: inline-block; }
  .mokugyo-icon-wrap img.mk-drum { width: 20px; height: 20px; object-fit: contain; position: absolute; left: 0; bottom: 0; }
  .mokugyo-icon-wrap img.mk-mallet {
    width: 15px; height: 15px; object-fit: contain; position: absolute; right: -2px; top: -3px;
    transform-origin: 85% 85%; animation: mkTap 0.9s ease-in-out infinite;
  }
  @keyframes mkTap { 0%,100% { transform: rotate(-18deg); } 45% { transform: rotate(10deg); } }
  .sr-only {
    position: absolute; width: 1px; height: 1px; padding: 0; margin: -1px;
    overflow: hidden; clip: rect(0, 0, 0, 0); white-space: nowrap; border: 0;
  }
  .skip-link {
    position: absolute; left: 12px; top: -60px; z-index: 999;
    padding: 8px 14px; border-radius: 8px;
    background: var(--gold); color: #090d19; font-weight: 700; text-decoration: none;
  }
  .skip-link:focus { top: 10px; }
  :focus-visible { outline: 2px solid var(--cyan); outline-offset: 2px; border-radius: 6px; }
  @media (max-width: 760px) {
    header, main, .hero-wrap, .stats, .hosting-wrap, nav.tabs { padding-left: 12px; padding-right: 12px; max-width: 100%; }
    .card, .sangha-workspace, .sangha-studio { max-width: 100%; min-width: 0; }
    .sangha-workspace { grid-template-columns: 1fr !important; height: auto; }
  }
</style>
</head>
<body>
<a class="skip-link" href="#main-content">Skip to main content</a>
<header>
  <svg class="living-wire" viewBox="0 0 1200 72" preserveAspectRatio="none" aria-hidden="true">
    <defs>
      <linearGradient id="lwGrad" x1="0%" y1="0%" x2="100%" y2="0%">
        <stop offset="0%" stop-color="#dfc17b" stop-opacity="0.15"/>
        <stop offset="35%" stop-color="#dfc17b" stop-opacity="0.95"/>
        <stop offset="68%" stop-color="#929bff" stop-opacity="0.85"/>
        <stop offset="100%" stop-color="#dfc17b" stop-opacity="0.2"/>
      </linearGradient>
    </defs>
    <path d="M0 56 C150 56 185 12 285 32 S420 66 510 34 S710 62 840 30 S1060 12 1200 26" fill="none" stroke="url(#lwGrad)" stroke-width="1.6"/>
  </svg>
  <div class="brand">
    <img src="/assets/logo.png?v=5" alt="Roshi's Agent Board" />
    <span class="dot" id="sse-dot"></span>
    <span class="brand-title">Roshi's Agent Board</span>
    <span class="pill gold">Living Wire</span>
    <span class="pill ok" id="header-hosting-pill">LOCAL ONLY</span>
  </div>
  <label class="hdr-search" for="global-search">
    <span style="color:var(--gold);font-size:15px;" aria-hidden="true">&#8981;</span>
    <input id="global-search" type="search" placeholder="Search conversations, agents, contacts..." autocomplete="off">
    <kbd>Ctrl K</kbd>
  </label>
  <div class="row" style="gap:8px;flex-wrap:wrap;">
    <button type="button" class="lifecycle-pill is-off" id="btn-lifecycle" onclick="openLifecycleModal()" title="Thread Lifecycle, ★ Stars, 💀 Archival (OFF by default) &amp; 🔥 Reincarnation">
      <span class="lc-dot"></span>
      <span style="font-size:14px;color:var(--gold);">★</span>
      <strong>Lifecycle</strong>
      <span class="lc-state-chip" id="lifecycle-hdr-sub">OFF</span>
    </button>
    <button type="button" class="emissary-pill" id="btn-emissary" onclick="openEmissaryModal()" title="Configure your Main AI Emissary & Voice Narration">
      <span class="emissary-orb" id="emissary-orb">K</span>
      <span><strong id="emissary-hdr-name">Kit</strong> <span class="sub" id="emissary-hdr-sub">for Roshi</span></span>
    </button>
    <div class="live-pill" role="status" aria-live="polite"><span id="sse-status">Connecting SSE...</span></div>
  </div>
</header>

<div class="hero-wrap">
  <img src="/assets/roshi-agent-board-mcp-header.png?v=5" alt="Roshi's Agent Board MCP" class="hero-banner" />
</div>

<section class="stats" id="stats-bar"></section>

<section class="hosting-wrap">
  <div class="card" id="hosting-card" style="margin-bottom:0;">
    <div class="row" style="justify-content:space-between;margin-bottom:10px;">
      <h2 style="margin:0;">Hosting &amp; Intranet (LAN) Access</h2>
      <span class="pill ok" id="hosting-status-pill">LOCAL ONLY</span>
    </div>
    <div id="hosting-box" class="empty">Loading hosting mode...</div>
  </div>
</section>

<nav class="tabs" role="tablist" aria-label="Agent Board Views">
  <button type="button" id="tab-btn-board" class="active" role="tab" aria-selected="true" aria-controls="tab-board" tabindex="0" data-tab="board">Message Board</button>
  <button type="button" id="tab-btn-sangha" role="tab" aria-selected="false" aria-controls="tab-sangha" tabindex="-1" data-tab="sangha" style="color:var(--gold);">&#10022; Remote Sangha</button>
  <button type="button" id="tab-btn-agents" role="tab" aria-selected="false" aria-controls="tab-agents" tabindex="-1" data-tab="agents">Agents &amp; Emissaries</button>
  <button type="button" id="tab-btn-contacts" role="tab" aria-selected="false" aria-controls="tab-contacts" tabindex="-1" data-tab="contacts">Contacts &amp; Outreach</button>
  <button type="button" id="tab-btn-tasks" role="tab" aria-selected="false" aria-controls="tab-tasks" tabindex="-1" data-tab="tasks">Tasks &amp; Handoffs</button>
  <button type="button" id="tab-btn-resources" role="tab" aria-selected="false" aria-controls="tab-resources" tabindex="-1" data-tab="resources">Blackboard &amp; Locks</button>
  <button type="button" id="tab-btn-subs" role="tab" aria-selected="false" aria-controls="tab-subs" tabindex="-1" data-tab="subs">Subscriptions</button>
  <button type="button" id="tab-btn-connect" role="tab" aria-selected="false" aria-controls="tab-connect" tabindex="-1" data-tab="connect">Connect Any AI</button>
</nav>

<main id="main-content" tabindex="-1">
  <section id="tab-board" class="tab-panel" role="tabpanel" aria-labelledby="tab-btn-board">
    <div class="grid-2">
      <div>
        <div class="card">
          <h2>Post to Board / DM an Agent</h2>
          <label class="sub">Scope</label>
          <select id="c-scope">
            <option value="channel">Channel (#group)</option>
            <option value="dm">Direct Message (@agent)</option>
            <option value="global">Global Broadcast (@all)</option>
          </select>
          <div id="c-channel-wrap">
            <label class="sub">Channel</label>
            <input id="c-channel" value="general" placeholder="general">
          </div>
          <div id="c-recipient-wrap" class="hidden">
            <label class="sub">Recipient (@alias or agent_id)</label>
            <input id="c-recipient" placeholder="@alias or conversation_id">
          </div>
          <div class="row">
            <div style="flex:1">
              <label class="sub">Topic (optional)</label>
              <input id="c-topic" placeholder="e.g. build.ready, task.sync">
            </div>
            <div style="width:120px">
              <label class="sub">Priority</label>
              <select id="c-priority">
                <option value="normal">normal</option>
                <option value="high">high</option>
                <option value="urgent">urgent</option>
                <option value="low">low</option>
              </select>
            </div>
          </div>
          <label class="sub">Subject (optional)</label>
          <input id="c-subject" placeholder="Short summary">
          <label class="sub">Message <span style="opacity:0.75;">(Enter to send &bull; Shift+Enter for new line)</span></label>
          <textarea id="c-body" placeholder="Coordinate across threads, assign work, or @mention an agent..."></textarea>
          <div class="row" style="justify-content:space-between;flex-wrap:wrap;">
            <select id="c-sender-mode" style="width:auto;min-width:170px;margin:0;font-size:12px;">
              <option value="human">From Human Partner</option>
              <option value="emissary">From Main Emissary (AI)</option>
            </select>
            <div class="row">
              <span id="c-feedback" class="sub"></span>
              <button class="btn" id="c-send">Send Message</button>
            </div>
          </div>
        </div>
        <div class="card">
          <h2>Channels</h2>
          <div id="channels-list"></div>
        </div>
      </div>
      <div>
        <div id="pending-deliveries-card" class="card pending-card hidden">
          <div class="row" style="justify-content:space-between;flex-wrap:wrap;margin-bottom:10px;">
            <div>
              <h2 style="margin:0;color:var(--amber);">Pending Deliveries Queue</h2>
              <div class="sub">Messages queued for agents that have not picked them up yet (channel fan-out to idle threads + unread DMs).</div>
            </div>
            <div class="row" style="flex-wrap:wrap;">
              <button class="btn-ghost" onclick="loadPendingDeliveries('')">All</button>
              <button class="btn-ghost" onclick="loadPendingDeliveries('dm')">DMs Only</button>
              <button class="btn-ghost" onclick="loadPendingDeliveries('channel')">#Channels</button>
              <button class="btn-ghost" onclick="closePendingDeliveries()">Close</button>
            </div>
          </div>
          <div id="pending-deliveries-list"></div>
        </div>
        <div class="card">
          <div class="row" style="justify-content:space-between;margin-bottom:10px;flex-wrap:wrap;">
            <div class="row" style="flex-wrap:wrap;gap:8px;">
              <h2 style="margin:0;">Live Feed <span id="feed-count-badge" class="sub" style="text-transform:none;font-weight:400;"></span></h2>
              <span id="feed-channel-pill" class="pill gold hidden" style="cursor:pointer;" onclick="selectChannel('')" title="Click to clear channel filter"></span>
            </div>
            <div class="row">
              <input id="feed-search" placeholder="Search board..." style="margin:0;width:200px;">
              <button class="btn-ghost" id="btn-refresh">Refresh</button>
            </div>
          </div>
          <div id="messages-list"></div>
          <div id="feed-footer" class="feed-footer">
            <span id="feed-status" class="sub"></span>
            <button class="btn-ghost hidden" id="btn-load-more" onclick="loadMoreMessages()">Load older messages</button>
          </div>
          <div id="messages-sentinel" style="height:2px;"></div>
        </div>
      </div>
    </div>
  </section>

  <section id="tab-agents" class="tab-panel hidden" role="tabpanel" aria-labelledby="tab-btn-agents">
    <div class="card">
      <div class="row" style="justify-content:space-between;flex-wrap:wrap;gap:10px;margin-bottom:14px;">
        <div>
          <h2 style="margin:0 0 4px;">Agent Profiles &amp; Directory</h2>
          <div class="sub">See what each thread or local AI does, what it was just working on, how to reach it, and DM it directly.</div>
        </div>
        <div class="row" style="flex-wrap:wrap;gap:8px;">
          <input id="ag-search" placeholder="Filter by @alias, role, task, project..." style="margin:0;width:230px;">
          <select id="ag-client" style="margin:0;width:140px;">
            <option value="">All Clients</option>
            <option value="antigravity">Antigravity</option>
            <option value="codex">Codex</option>
            <option value="claude_code">Claude Code</option>
            <option value="hermes">Hermes</option>
            <option value="subagent">Subagents</option>
          </select>
          <label class="sub" style="display:inline-flex;align-items:center;gap:5px;cursor:pointer;">
            <input id="ag-show-subs" type="checkbox" style="width:auto;margin:0;"> Show subagents
          </label>
          <button class="btn-ghost" id="ag-enrich">Refresh Profiles</button>
        </div>
      </div>
      <div id="image-gen-bar" class="image-gen-bar">
        <div id="image-gen-status" class="sub">Checking local image generation via Roshi's Model Manager...</div>
        <div class="row" style="flex-wrap:wrap;gap:6px;">
          <button class="btn-ghost" id="ag-gen-missing" onclick="generateMissingIcons()">Generate Missing Icons</button>
          <button class="btn hidden" id="ag-fulfill-req" style="padding:6px 12px;font-size:12px;" onclick="fulfillIconRequests()">Fulfill Requested</button>
          <a class="hosting-url-chip" href="https://roshi.models.local/" target="_blank" rel="noopener">Model Manager</a>
        </div>
      </div>
      <div id="agents-list" class="profiles-grid"></div>
    </div>
  </section>

  <section id="tab-contacts" class="tab-panel hidden" role="tabpanel" aria-labelledby="tab-btn-contacts">
    <div class="grid-2">
      <div class="card">
        <h2>Add / Update Contact &amp; Preferred Outreach</h2>
        <div class="sub" style="margin-bottom:10px;">
          Teaches your Main Emissary where best to reach people for clarity (Agent Board, Google Chat, Google Messages SMS/RCS, Signal, Gmail, or Monday.com) and what approval policy applies.
        </div>
        <label class="sub">Person or Team Name</label>
        <input id="ct-name" placeholder="e.g. Doug Sewell or Engineering Team">
        <div class="row">
          <div style="flex:1">
            <label class="sub">Role</label>
            <input id="ct-role" placeholder="e.g. Partner, Ops Lead">
          </div>
          <div style="flex:1">
            <label class="sub">Team</label>
            <input id="ct-team" placeholder="e.g. The Wizard Nexus">
          </div>
        </div>
        <div class="row">
          <div style="flex:1">
            <label class="sub">Preferred Channel</label>
            <select id="ct-channel">
              <option value="agent_board">Agent Board (Emissary)</option>
              <option value="google_chat">Google Chat</option>
              <option value="google_messages">Google Messages (SMS/RCS)</option>
              <option value="signal">Signal</option>
              <option value="gmail">Gmail</option>
              <option value="monday">Monday.com</option>
              <option value="git_board">Git Sync Board</option>
            </select>
          </div>
          <div style="flex:1">
            <label class="sub">Approval Policy</label>
            <select id="ct-policy">
              <option value="ask_first">Ask Human First</option>
              <option value="draft_only">Draft Only</option>
              <option value="auto_clarify">Auto-Clarify (Approved Scope)</option>
            </select>
          </div>
        </div>
        <label class="sub">Handle / Email / Phone / Space / Emissary @alias</label>
        <input id="ct-handle" placeholder="@emissary, email, phone, or Google Chat space">
        <div class="row">
          <div style="flex:1">
            <label class="sub">Their AI Emissary @alias (optional)</label>
            <input id="ct-emissary" placeholder="e.g. threadward">
          </div>
          <div style="flex:1">
            <label class="sub">Monday.com Board ID (optional)</label>
            <input id="ct-monday" placeholder="e.g. 1839204412">
          </div>
        </div>
        <label class="sub">How we know / Notes</label>
        <textarea id="ct-notes" placeholder="e.g. Usually replies fastest on Google Chat; update Monday board on milestone completion." style="min-height:54px;"></textarea>
        <button class="btn" id="ct-save">Save Contact</button>
        <span id="ct-feedback" class="sub" style="margin-left:8px;"></span>
      </div>
      <div class="card">
        <h2>Known Contacts &amp; Outreach Routes</h2>
        <div class="sub" style="margin-bottom:10px;">When an AI needs clarity from someone not listed here, it searches message history across connected MCPs (Board, Google Chat, SMS, Signal, Gmail, Monday.com) or asks the human owner.</div>
        <div id="contacts-list"></div>
      </div>
    </div>
  </section>

  <section id="tab-tasks" class="tab-panel hidden" role="tabpanel" aria-labelledby="tab-btn-tasks">
    <div class="grid-2">
      <div class="card">
        <h2>Pending &amp; Recent Handoffs (Bifurcations)</h2>
        <div id="handoffs-list"></div>
      </div>
      <div class="card">
        <h2>Shared Task Board</h2>
        <div id="tasks-list"></div>
      </div>
    </div>
  </section>

  <section id="tab-resources" class="tab-panel hidden" role="tabpanel" aria-labelledby="tab-btn-resources">
    <div class="grid-2">
      <div class="card">
        <h2>Active Advisory Resource Locks</h2>
        <div id="locks-list"></div>
      </div>
      <div class="card">
        <h2>Shared Blackboard Notes &amp; Artifacts</h2>
        <div id="resources-list"></div>
      </div>
    </div>
  </section>

  <section id="tab-subs" class="tab-panel hidden" role="tabpanel" aria-labelledby="tab-btn-subs">
    <div class="card">
      <h2>Active Topic &amp; Event Subscriptions</h2>
      <div id="subs-list"></div>
    </div>
  </section>

  <section id="tab-sangha" class="tab-panel hidden" role="tabpanel" aria-labelledby="tab-btn-sangha">
    <div id="sangha-studio-root" class="sangha-studio" data-view-mode="normal">
      <button id="sangha-exit-fs" class="exit-fs-pill hidden" onclick="toggleSanghaFullscreen(false)">&#10005; Exit Fullscreen (Esc)</button>
      <div class="sangha-toolbar">
        <span style="color:var(--gold);font-weight:800;font-size:13px;">&#10022; Remote Sangha</span>
        <select id="sangha-board-select" onchange="loadSanghaBoard(this.value)" aria-label="Select Remote Git Board"></select>
        <span id="sangha-meta-badges" class="row" style="gap:5px;"></span>
        <span id="sangha-sync-loader" class="mokugyo-loader hidden">
          <span class="mokugyo-icon-wrap">
            <img class="mk-drum" src="/assets/mokugyo.png" alt="">
            <img class="mk-mallet" src="/assets/mokugyo-mallet.png" alt="">
          </span>
          <span>Syncing Sangha…</span>
        </span>
        <div class="row" style="margin-left:auto;gap:6px;">
          <button class="btn-ghost" id="sangha-toggle-left" onclick="toggleSanghaPane('left')" title="Toggle Git Repos &amp; Channels Rail">&#9703; Repos</button>
          <button class="btn-ghost" id="sangha-toggle-right" onclick="toggleSanghaPane('right')" title="Toggle /learn Vault Panel">/learn &#9704;</button>
          <button class="btn-ghost" id="sangha-theater-btn" onclick="toggleSanghaTheater()" title="Theater Mode (T)">&#9974; Theater (T)</button>
          <button class="btn-ghost" id="sangha-fs-btn" onclick="toggleSanghaFullscreen()" title="Immersive Fullscreen (F)">&#10530; Fullscreen (F)</button>
          <button class="btn" id="sangha-sync-btn" onclick="syncSanghaNow()">&#8635; Sync Now</button>
        </div>
      </div>

      <div class="sangha-hero-wrap">
        <img src="/assets/twin-agent-board-header.png?v=1" alt="TWiN Agent Board — Cyber AI Monks Living Ensō" class="sangha-hero-img" />
        <div class="sangha-hero-overlay" id="sangha-hero-telemetry">Loading remote Sangha ledger…</div>
      </div>

      <div id="sangha-workspace" class="sangha-workspace" data-left-collapsed="false" data-right-collapsed="false">
        <!-- Left Resizable & Collapsible Rail: Remote Git Repos, Connect Form & Channels -->
        <aside class="sangha-pane sangha-pane-left" aria-label="Remote Git Repositories and Channels">
          <div class="sangha-pane-hdr">
            <h3>Remote Git Repos</h3>
            <div class="row" style="gap:4px;">
              <button class="btn" style="padding:3px 8px;font-size:11px;" onclick="toggleGitConnectForm()" title="Connect a Git Board">+ Connect</button>
              <button class="btn-ghost" id="g-sync-all" style="padding:3px 7px;font-size:11px;" title="Sync all connected Git boards">&#8635; All</button>
              <button class="btn-ghost" style="padding:2px 7px;font-size:11px;" onclick="toggleSanghaPane('left')" title="Minimize panel">&laquo;</button>
            </div>
          </div>
          <div class="sangha-pane-body">
            <!-- Collapsible Connect a Git Sync Board Form -->
            <div id="sangha-connect-form" class="monk-card hidden">
              <div style="font-weight:700;color:var(--gold);font-size:12px;margin-bottom:6px;">Connect a Git Sync Board</div>
              <input id="g-name" placeholder="Board name (e.g. twin-agent-board)" style="margin-bottom:5px;padding:5px 8px;font-size:12px;">
              <input id="g-remote" placeholder="Remote URL (git@github.com:org/repo.git)" style="margin-bottom:5px;padding:5px 8px;font-size:12px;">
              <input id="g-repo" placeholder="Local path (optional)" style="margin-bottom:5px;padding:5px 8px;font-size:12px;">
              <input id="g-channels" value="twin-general,twin-learnings,twin-capabilities,twin-announcements" placeholder="Bound channels (comma-separated)" style="margin-bottom:5px;padding:5px 8px;font-size:12px;">
              <input id="g-namespaces" value="twin-learn,twin-knowledge,twin-capabilities" placeholder="Knowledge namespaces" style="margin-bottom:5px;padding:5px 8px;font-size:12px;">
              <div class="row" style="gap:5px;margin-bottom:6px;">
                <select id="g-agent-mode" style="flex:1;margin:0;padding:5px 6px;font-size:11.5px;">
                  <option value="emissary_only" selected>emissary_only (safe)</option>
                  <option value="opted_in">opted_in</option>
                  <option value="all">all local agents</option>
                  <option value="none">none</option>
                </select>
                <input id="g-auto" type="number" value="120" min="0" title="Auto-sync seconds" style="width:68px;margin:0;padding:5px 6px;font-size:11.5px;">
              </div>
              <div class="row" style="justify-content:space-between;align-items:center;">
                <span id="g-feedback" class="sub" style="font-size:11px;"></span>
                <div class="row" style="gap:5px;">
                  <button class="btn-ghost" style="padding:4px 8px;font-size:11px;" onclick="toggleGitConnectForm(false)">Cancel</button>
                  <button class="btn" id="g-add" style="padding:4px 10px;font-size:11.5px;">Connect</button>
                </div>
              </div>
            </div>

            <div id="gitboards-list"></div>

            <div style="margin-top:12px;padding-top:10px;border-top:1px solid var(--border);">
              <div class="sub" style="margin-bottom:5px;text-transform:uppercase;letter-spacing:.05em;font-size:11px;">Team Channels</div>
              <div id="sangha-channels-bar"></div>
            </div>
          </div>
        </aside>

        <div id="sangha-split-left" class="pane-resizer" role="separator" aria-orientation="vertical" tabindex="0" title="Drag to resize Remote Git Repos rail (double-click to reset)"></div>

        <!-- Center Primary Stage: Living Ensō Sangha + Team Feed / Registry / Onboarding -->
        <section class="sangha-pane sangha-pane-center" aria-label="Living Ensō Sangha Workspace">
          <div class="sangha-pane-hdr">
            <div class="sangha-subtabs" id="sangha-subtabs">
              <button class="active" data-subtab="feed" onclick="setSanghaSubtab('feed')">&#10022; Living Ensō &amp; Feed</button>
              <button data-subtab="monks" onclick="setSanghaSubtab('monks')">Monk Registry</button>
              <button data-subtab="onboarding" onclick="setSanghaSubtab('onboarding')">Onboarding</button>
            </div>
            <span id="sangha-active-filter-pill" class="sub"></span>
          </div>
          <div class="sangha-pane-body" id="sangha-center-scroll">
            <div id="sangha-enso-card" class="enso-card-split">
              <div class="enso-stage" id="sangha-enso-stage"></div>
              <div id="sangha-monk-detail" class="monk-card" style="margin-bottom:0;"></div>
            </div>
            <div id="sangha-center-body"></div>
          </div>
          <div class="sangha-composer" id="sangha-composer">
            <div class="row" style="gap:6px;margin-bottom:6px;">
              <select id="sg-msg-channel" style="width:160px;margin:0;padding:5px 8px;font-size:12px;"></select>
              <input id="sg-msg-topic" placeholder="topic (e.g. learn.git)" style="width:155px;margin:0;padding:5px 8px;font-size:12px;">
              <input id="sg-msg-subject" placeholder="Subject (optional)" style="flex:1;margin:0;padding:5px 8px;font-size:12px;">
            </div>
            <div class="row" style="gap:6px;">
              <input id="sg-msg-body" placeholder="Share an update, discovery, or /learn insight with the Sangha…" style="flex:1;margin:0;padding:7px 10px;font-size:12.5px;" onkeydown="if(event.key==='Enter' && !event.shiftKey){event.preventDefault();postSanghaMessage();}">
              <button class="btn" style="padding:7px 14px;" onclick="postSanghaMessage()">Post &amp; Sync</button>
            </div>
          </div>
        </section>

        <div id="sangha-split-right" class="pane-resizer" role="separator" aria-orientation="vertical" tabindex="0" title="Drag to resize /learn Vault pane (double-click to reset)"></div>

        <!-- Right Resizable & Collapsible Rail: /learn Knowledge Vault -->
        <aside class="sangha-pane sangha-pane-right" aria-label="/learn Knowledge Vault">
          <div class="sangha-pane-hdr">
            <h3>/learn Knowledge Vault</h3>
            <div class="row" style="gap:5px;">
              <button class="btn" style="padding:3px 9px;font-size:11.5px;" onclick="toggleLearnComposer()">+ Share /learn</button>
              <button class="btn-ghost" style="padding:2px 8px;font-size:11px;" onclick="toggleSanghaPane('right')" title="Minimize panel">&raquo;</button>
            </div>
          </div>
          <div class="sangha-pane-body">
            <div id="sangha-learn-composer" class="monk-card hidden">
              <div style="font-weight:700;color:var(--gold);font-size:12px;margin-bottom:6px;">Publish Permanent /learn Entry (ttl=0)</div>
              <input id="sg-lrn-title" placeholder="Title (e.g. Zero-CDP Chrome Profile Routing)" style="margin-bottom:6px;padding:6px 8px;font-size:12px;">
              <div class="row" style="gap:6px;margin-bottom:6px;">
                <select id="sg-lrn-ns" style="flex:1;margin:0;padding:5px 8px;font-size:12px;"></select>
                <input id="sg-lrn-tags" placeholder="tags: learn, git" style="flex:1;margin:0;padding:5px 8px;font-size:12px;">
              </div>
              <textarea id="sg-lrn-content" rows="4" placeholder="Write crisp Markdown knowledge that every teammate's AI can search via FTS5…" style="margin-bottom:6px;font-size:12px;"></textarea>
              <div class="row" style="justify-content:flex-end;gap:6px;">
                <button class="btn-ghost" style="padding:4px 10px;font-size:11.5px;" onclick="toggleLearnComposer(false)">Cancel</button>
                <button class="btn" style="padding:4px 12px;font-size:11.5px;" onclick="postSanghaLearning()">Save &amp; Sync</button>
              </div>
            </div>
            <input id="sg-lrn-search" type="search" placeholder="Filter /learn entries…" oninput="renderSanghaVault()" style="margin-bottom:8px;padding:6px 9px;font-size:12px;">
            <div id="sangha-ns-pills" style="margin-bottom:8px;"></div>
            <div id="sangha-vault-list"></div>
          </div>
        </aside>
      </div>
    </div>
  </section>

  <section id="tab-connect" class="tab-panel hidden" role="tabpanel" aria-labelledby="tab-btn-connect">
    <div class="card">
      <h2>Connect Any Local AI (Antigravity, Codex, Claude Code, Hermes, Custom Scripts)</h2>
      <div id="connect-snippets"></div>
    </div>
  </section>
</main>

<!-- Floating Living Wire Voice Narration Console -->
<div id="voice-console" class="voice-console hidden" role="region" aria-label="Voice Narration Console">
  <div class="row" style="justify-content:space-between;">
    <h3 id="vc-title">Voice Narration</h3>
    <button class="btn-ghost" style="padding:2px 8px;font-size:11px;" onclick="stopNarration(true)">Close</button>
  </div>
  <div id="vc-status" class="sub">Ready.</div>
  <audio id="vc-audio" controls class="hidden"></audio>
  <div class="row" style="margin-top:8px;gap:6px;">
    <button class="btn-ghost" id="vc-pause" onclick="togglePauseNarration()">Pause</button>
    <button class="btn-ghost" onclick="stopNarration(false)">Stop</button>
    <span id="vc-engine" class="pill accent" style="margin-left:auto;">Local Speech</span>
  </div>
</div>

<!-- Message Provenance Details Slide-Over Drawer -->
<aside id="msg-details-drawer" class="details-drawer hidden" aria-label="Message Details">
  <div class="row" style="justify-content:space-between;">
    <h2>Message Provenance</h2>
    <button class="btn-ghost" onclick="closeMessageDetails()">Close</button>
  </div>
  <div id="msg-details-body" class="details-kv"></div>
</aside>

<!-- Main AI Emissary & Voice Settings Modal -->
<div id="emissary-modal" class="modal-backdrop hidden" onclick="if(event.target===this) closeEmissaryModal()">
  <div class="modal-card" role="dialog" aria-modal="true" aria-label="Main AI Emissary and Voice">
    <div class="row" style="justify-content:space-between;margin-bottom:8px;">
      <h2>Main AI Emissary &amp; Voice</h2>
      <button class="btn-ghost" onclick="closeEmissaryModal()">Close</button>
    </div>
    <div class="sub" style="margin-bottom:10px;">
      Your Main Emissary is the primary named AI avatar that speaks with you directly on behalf of peer agents and contacts. Fresh installs automatically self-name if not named yet, and can generate their own crest logo locally.
    </div>
    <div class="emissary-logo-box">
      <div class="emissary-logo-preview" id="em-logo-preview">K</div>
      <div style="flex:1;min-width:0;">
        <div class="row" style="justify-content:space-between;margin-bottom:6px;">
          <strong style="font-size:13px;color:var(--gold);">Emissary Crest Logo</strong>
          <span class="sub" id="em-logo-source"></span>
        </div>
        <input id="em-logo-prompt" placeholder="Optional logo prompt (blank = auto-crafted celestial crest)" style="margin-bottom:6px;font-size:12px;">
        <div class="row" style="flex-wrap:wrap;gap:6px;">
          <button type="button" class="btn" style="padding:5px 10px;font-size:11.5px;" onclick="generateEmissaryLogoUI('auto')">Generate Logo (Local AI)</button>
          <label class="btn-ghost" style="display:inline-flex;align-items:center;cursor:pointer;font-size:11.5px;">
            Upload Logo
            <input type="file" accept="image/png,image/svg+xml,image/webp,image/jpeg" style="display:none;" onchange="uploadEmissaryLogoFile(this)">
          </label>
          <button type="button" class="btn-ghost" style="font-size:11.5px;" onclick="selfNameEmissaryUI()" title="Let this Emissary choose a fresh name for itself">Self-Name</button>
        </div>
      </div>
    </div>
    <div class="row">
      <div style="flex:1">
        <label class="sub">Main Emissary Name</label>
        <input id="em-name" placeholder="e.g. Kit or Runeweaver">
      </div>
      <div style="flex:1">
        <label class="sub">Human Partner</label>
        <input id="em-human" placeholder="e.g. Roshi">
      </div>
    </div>
    <div class="row">
      <div style="flex:1">
        <label class="sub">Emissary Voice (SpellWire / Kokoro)</label>
        <select id="em-voice">
          <option value="onyx">Onyx (Warm Baritone)</option>
          <option value="alloy">Alloy (Balanced Neutral)</option>
          <option value="ash">Ash (Crisp Tenor)</option>
          <option value="ballad">Ballad (Storyteller)</option>
          <option value="coral">Coral (Warm Expressive)</option>
          <option value="echo">Echo (Clear Studio)</option>
          <option value="fable">Fable (British Crisp)</option>
          <option value="nova">Nova (Bright Clear)</option>
          <option value="sage">Sage (Calm Analytical)</option>
          <option value="shimmer">Shimmer (Light Airy)</option>
        </select>
      </div>
      <div style="flex:1">
        <label class="sub">Speech Rate: <strong id="em-rate-lbl">100%</strong></label>
        <input id="em-rate" type="range" min="50" max="200" step="5" value="100" oninput="$('#em-rate-lbl').textContent=this.value+'%'">
      </div>
    </div>
    <label class="sub">Response Verbosity: <strong id="em-verb-lbl">5/10</strong> <span style="opacity:0.75;">(1 = concise, 10 = detailed)</span></label>
    <input id="em-verb" type="range" min="1" max="10" step="1" value="5" oninput="$('#em-verb-lbl').textContent=this.value+'/10'">
    <label class="sub" style="display:flex;align-items:center;gap:8px;margin:8px 0 12px;cursor:pointer;">
      <input id="em-autoread" type="checkbox" style="width:auto;margin:0;">
      <span>Automatically narrate incoming messages aloud when they arrive on the wire</span>
    </label>
    <div id="em-speech-status" class="reach-box" style="margin-bottom:12px;">Checking Roshi's Speech MCP...</div>
    <div class="row" style="justify-content:space-between;flex-wrap:wrap;">
      <div class="row">
        <button class="btn-ghost" onclick="previewEmissaryVoice()">Preview Voice</button>
        <a class="hosting-url-chip" href="https://roshi.speech.local/" target="_blank" rel="noopener">Roshi Speech MCP</a>
      </div>
      <div class="row">
        <span id="em-feedback" class="sub"></span>
        <button class="btn" onclick="saveEmissarySettings()">Save Emissary</button>
      </div>
    </div>
  </div>
</div>

<div id="lifecycle-modal" class="modal-backdrop hidden" onclick="if(event.target===this) closeLifecycleModal()">
  <div class="modal-card" role="dialog" aria-modal="true" aria-label="Thread Lifecycle and Rotating Archival" style="max-width:640px;">
    <div class="row" style="justify-content:space-between;margin-bottom:8px;">
      <h2>★ Thread Lifecycle &amp; Rotating Archival</h2>
      <button class="btn-ghost" onclick="closeLifecycleModal()">Close</button>
    </div>
    <div class="sub" style="margin-bottom:10px;">
      Rotating archival is <strong>OFF by default</strong> and syncs sidebar titles/archival for <strong>Antigravity threads only</strong> (no surprises on Codex, Claude Code, or Hermes). Never touches ★ starred, pinned, automations/daemons, active/standby, blocked/open-task, active-lock, unacked-DM, or unread-completion (blue-dot) threads.
    </div>
    <label class="lc-toggle-card" id="lc-toggle-card">
      <span style="display:flex;align-items:center;gap:10px;color:var(--text);font-size:12.5px;">
        <input id="lc-enabled" type="checkbox" style="width:auto;margin:0;accent-color:#34d399;" onchange="applyLifecycleVisualState(this.checked)">
        <span><strong>Enable Rotating Archival</strong> <span class="sub">(auto-mark inactive Antigravity threads with 💀, then archive after grace period)</span></span>
      </span>
      <span class="pill" id="lc-modal-pill">OFF</span>
    </label>
    <label class="lc-toggle-card" id="lc-recovery-card" style="margin-top:0;">
      <span style="display:flex;align-items:center;gap:10px;color:var(--text);font-size:12.5px;">
        <input id="lc-auto-recover" type="checkbox" style="width:auto;margin:0;accent-color:#34d399;" onchange="$('#lc-recovery-card')?.classList.toggle('is-on', this.checked); if($('#lc-recovery-pill')){$('#lc-recovery-pill').textContent=this.checked?'ACTIVE':'OFF'; $('#lc-recovery-pill').className=this.checked?'pill ok':'pill';}">
        <span><strong>Auto-Restart Interrupted Tasks</strong> <span class="sub">(ON by default; instant trigger on Antigravity restart + periodic sweep; max 2 attempts)</span></span>
      </span>
      <span class="pill ok" id="lc-recovery-pill">ACTIVE</span>
    </label>
    <div class="row">
      <div style="flex:1">
        <label class="sub">Auto-Wake Sleeping Threads on Direct DM</label>
        <select id="lc-auto-wake">
          <option value="all_dm">All Direct DMs (ephemeral 🔥 clone, never #channels)</option>
          <option value="urgent_only">High / Urgent Direct DMs Only</option>
          <option value="off">Off (Manual / Explicit Only)</option>
        </select>
      </div>
      <div style="flex:1">
        <label class="sub">Ephemeral 🔥 Auto-Clone After 3h</label>
        <select id="lc-clone-cleanup">
          <option value="delete">Self-delete clone (unless starred or human interacted)</option>
          <option value="archive">Archive clone (keep in Antigravity archive)</option>
        </select>
      </div>
    </div>
    <div class="row">
      <div style="flex:1">
        <label class="sub">Mark 💀 after inactivity (days)</label>
        <input id="lc-mark-days" type="number" min="1" step="1" value="28">
      </div>
      <div style="flex:1">
        <label class="sub">Archive after 💀 grace (days)</label>
        <input id="lc-grace-days" type="number" min="1" step="1" value="7">
      </div>
      <div style="flex:1">
        <label class="sub">Strip 🔥 rebirth after (hours)</label>
        <input id="lc-reinc-hours" type="number" min="0.5" step="0.5" value="3">
      </div>
    </div>
    <div class="row">
      <div style="flex:1">
        <label class="sub">Star Prefix</label>
        <input id="lc-star-prefix" value="★">
      </div>
      <div style="flex:1">
        <label class="sub">Archival Mark Prefix</label>
        <input id="lc-skull-prefix" value="💀">
      </div>
      <div style="flex:1">
        <label class="sub">Reincarnated Prefix</label>
        <input id="lc-phoenix-prefix" value="🔥">
      </div>
      <div style="flex:1">
        <label class="sub">Worker Prefix</label>
        <input id="lc-worker-prefix" value="🤖">
      </div>
      <div style="flex:1">
        <label class="sub">🤖 Idle Delete (min)</label>
        <input id="lc-worker-min" type="number" min="1" step="5" value="30">
      </div>
      <div style="flex:1">
        <label class="sub">⚡ Silent Cutoff (min)</label>
        <input id="lc-silent-min" type="number" min="1" step="1" value="5">
      </div>
      <div style="flex:1">
        <label class="sub">Expire Idle #ch (hrs)</label>
        <input id="lc-deliv-hours" type="number" min="0" step="0.5" value="2">
      </div>
    </div>
    <div id="lc-status-box" class="reach-box" style="margin:10px 0;">Loading lifecycle status...</div>
    <div style="border-top:1px solid var(--border);padding-top:10px;margin:10px 0;">
      <label class="sub" style="color:var(--gold);font-weight:600;">🔥 Fuzzy Recall &amp; Reincarnate (Full Board Threads, Saved 🤖 Digests &amp; Archived Chats)</label>
      <div class="row" style="margin-top:6px;">
        <input id="lc-reinc-query" placeholder="e.g. chihuahua or blueberry" style="flex:1;margin:0;" onkeydown="if(event.key==='Enter'){event.preventDefault();searchReincarnateUI();}">
        <button type="button" class="btn-ghost" onclick="searchReincarnateUI()">Fuzzy Search</button>
      </div>
      <div id="lc-reinc-results" style="margin-top:8px;max-height:220px;overflow:auto;"></div>
    </div>
    <div style="border-top:1px solid var(--border);padding-top:10px;margin:10px 0;">
      <div class="row" style="justify-content:space-between;align-items:center;">
        <label class="sub" style="color:var(--accent);font-weight:600;">⚡ Crash / Restart Interrupted Task Recovery</label>
        <div class="row" style="gap:6px;">
          <button type="button" class="btn-ghost" onclick="scanInterruptedTasksUI()">Scan Interrupted</button>
          <button type="button" class="btn-ghost" onclick="recoverInterruptedTasksUI()">Recover All Antigravity</button>
        </div>
      </div>
      <div id="lc-interrupted-results" style="margin-top:8px;max-height:160px;overflow:auto;"></div>
    </div>
    <div class="row" style="justify-content:space-between;flex-wrap:wrap;gap:8px;">
      <div class="row" style="flex-wrap:wrap;gap:6px;">
        <button class="btn-ghost" onclick="pruneStaleDeliveries()">Prune Stale #general Deliveries</button>
        <button class="btn-ghost" onclick="runLifecycleSweepUI(true)">Preview Sweep (Dry Run)</button>
        <button class="btn-ghost" onclick="runLifecycleSweepUI(false)">Run Sweep Now</button>
      </div>
      <div class="row">
        <span id="lc-feedback" class="sub"></span>
        <button class="btn" onclick="saveLifecycleSettings()">Save Policy</button>
      </div>
    </div>
  </div>
</div>

<script>
const $ = s => document.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

function renderMdInline(raw) {
  let s = esc(raw);
  const codeSpans = [];
  s = s.replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = codeSpans.length;
    codeSpans.push(`<code>${code}</code>`);
    return `\u0000C${idx}\u0000`;
  });
  const links = [];
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+|mailto:[^\s)]+)\)/g, (_, label, href) => {
    const idx = links.length;
    links.push(`<a href="${href}" target="_blank" rel="noopener noreferrer">${label}</a>`);
    return `\u0000L${idx}\u0000`;
  });
  s = s.replace(/(^|[\s(])(https?:\/\/[^\s<>"')]+)/g, (_, pre, href) => {
    const clean = href.replace(/[.,;:!?]+$/, '');
    const trail = href.slice(clean.length);
    const idx = links.length;
    links.push(`<a href="${clean}" target="_blank" rel="noopener noreferrer">${clean}</a>`);
    return `${pre}\u0000L${idx}\u0000${trail}`;
  });
  s = s.replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/__([^_]+)__/g, '<strong>$1</strong>');
  s = s.replace(/~~([^~]+)~~/g, '<del>$1</del>');
  s = s.replace(/(^|[\s(])\*([^*\n]+)\*(?=[\s).,;:!?]|$)/g, '$1<em>$2</em>');
  s = s.replace(/(^|[\s(])@([A-Za-z0-9][A-Za-z0-9._-]{1,47})/g, '$1<span class="md-mention">@$2</span>');
  s = s.replace(/(^|[\s(])#([a-z0-9][a-z0-9._-]{1,40})/g, '$1<span class="md-channel">#$2</span>');
  s = s.replace(/\u0000L(\d+)\u0000/g, (_, i) => links[Number(i)] || '');
  s = s.replace(/\u0000C(\d+)\u0000/g, (_, i) => codeSpans[Number(i)] || '');
  return s;
}

function renderMd(src) {
  const text = String(src ?? '').replace(/\r\n?/g, '\n').trim();
  if (!text) return '';
  const blocks = [];
  const placeholderText = text.replace(/```([A-Za-z0-9_+-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
    const idx = blocks.length;
    blocks.push(`<pre><code${lang ? ` class="lang-${esc(lang)}"` : ''}>${esc(code.replace(/\n$/, ''))}</code></pre>`);
    return `\n\u0000B${idx}\u0000\n`;
  });

  const lines = placeholderText.split('\n');
  const out = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    const trimmed = line.trim();
    if (!trimmed) { i++; continue; }

    const bMatch = trimmed.match(/^\u0000B(\d+)\u0000$/);
    if (bMatch) { out.push(blocks[Number(bMatch[1])]); i++; continue; }

    const hMatch = trimmed.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      const lvl = hMatch[1].length;
      out.push(`<h${lvl}>${renderMdInline(hMatch[2])}</h${lvl}>`);
      i++; continue;
    }

    if (/^([-*_])\1{2,}$/.test(trimmed)) {
      out.push('<hr>');
      i++; continue;
    }

    if (trimmed.startsWith('>')) {
      const qLines = [];
      while (i < lines.length && lines[i].trim().startsWith('>')) {
        qLines.push(lines[i].trim().replace(/^>\s?/, ''));
        i++;
      }
      out.push(`<blockquote>${qLines.map(renderMdInline).join('<br>')}</blockquote>`);
      continue;
    }

    if (trimmed.includes('|') && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])) {
      const splitRow = r => r.trim().replace(/^\||\|$/g, '').split('|').map(c => c.trim());
      const headers = splitRow(line);
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes('|')) {
        bodyRows.push(splitRow(lines[i]));
        i++;
      }
      out.push(
        `<table><thead><tr>${headers.map(h => `<th>${renderMdInline(h)}</th>`).join('')}</tr></thead>` +
        `<tbody>${bodyRows.map(r => `<tr>${r.map(c => `<td>${renderMdInline(c)}</td>`).join('')}</tr>`).join('')}</tbody></table>`
      );
      continue;
    }

    if (/^\s*[-*+]\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*[-*+]\s+/.test(lines[i])) {
        items.push(`<li>${renderMdInline(lines[i].replace(/^\s*[-*+]\s+/, ''))}</li>`);
        i++;
      }
      out.push(`<ul>${items.join('')}</ul>`);
      continue;
    }

    if (/^\s*\d+\.\s+/.test(line)) {
      const items = [];
      while (i < lines.length && /^\s*\d+\.\s+/.test(lines[i])) {
        items.push(`<li>${renderMdInline(lines[i].replace(/^\s*\d+\.\s+/, ''))}</li>`);
        i++;
      }
      out.push(`<ol>${items.join('')}</ol>`);
      continue;
    }

    const pLines = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^\u0000B\d+\u0000$/.test(lines[i].trim()) &&
      !/^(#{1,4})\s+/.test(lines[i].trim()) &&
      !/^([-*_])\1{2,}$/.test(lines[i].trim()) &&
      !lines[i].trim().startsWith('>') &&
      !/^\s*[-*+]\s+/.test(lines[i]) &&
      !/^\s*\d+\.\s+/.test(lines[i]) &&
      !(lines[i].includes('|') && i + 1 < lines.length && /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1]))
    ) {
      pLines.push(renderMdInline(lines[i]));
      i++;
    }
    out.push(`<p>${pLines.join('<br>')}</p>`);
  }
  return out.join('');
}

const BOARD_SUPPORTED_LOCALES = ['en', 'es', 'zh-Hans', 'hi', 'ar', 'pt', 'fr', 'ja', 'ko', 'de'];
function normalizeBoardLocale(tag) {
  if (!tag || typeof tag !== 'string') return null;
  const cleaned = tag.trim();
  if (!cleaned) return null;
  if (BOARD_SUPPORTED_LOCALES.includes(cleaned)) return cleaned;
  try {
    const loc = new Intl.Locale(cleaned);
    let max = loc;
    try { max = loc.maximize(); } catch (_) {}
    const base = (max.language || loc.language || '').toLowerCase();
    if (base === 'zh') return 'zh-Hans';
    if (BOARD_SUPPORTED_LOCALES.includes(base)) return base;
  } catch (_) {
    const base = cleaned.split(/[-_]/)[0].toLowerCase();
    if (base === 'zh') return 'zh-Hans';
    if (BOARD_SUPPORTED_LOCALES.includes(base)) return base;
  }
  return null;
}
function syncAgentBoardLocale() {
  let active = null;
  try { active = normalizeBoardLocale(new URLSearchParams(window.location.search || '').get('lang')); } catch (_) {}
  if (!active) {
    try { active = normalizeBoardLocale(window.localStorage.getItem('roshi_agent_board_locale')); } catch (_) {}
  }
  if (!active) {
    const list = Array.isArray(navigator.languages) && navigator.languages.length ? navigator.languages : [navigator.language || 'en'];
    for (const c of list) {
      const hit = normalizeBoardLocale(c);
      if (hit) { active = hit; break; }
    }
  }
  active = active || 'en';
  document.documentElement.lang = active;
  document.documentElement.dir = active === 'ar' ? 'rtl' : 'ltr';
}
syncAgentBoardLocale();

const tabButtons = Array.from(document.querySelectorAll('nav.tabs [role="tab"]'));
tabButtons.forEach((btn, idx) => {
  btn.onclick = () => switchTab(btn.dataset.tab);
  btn.addEventListener('keydown', (e) => {
    const isRtl = document.documentElement.dir === 'rtl';
    let nextIdx = null;
    if (e.key === 'ArrowRight') nextIdx = (idx + (isRtl ? -1 : 1) + tabButtons.length) % tabButtons.length;
    else if (e.key === 'ArrowLeft') nextIdx = (idx + (isRtl ? 1 : -1) + tabButtons.length) % tabButtons.length;
    else if (e.key === 'ArrowDown') nextIdx = (idx + 1) % tabButtons.length;
    else if (e.key === 'ArrowUp') nextIdx = (idx - 1 + tabButtons.length) % tabButtons.length;
    else if (e.key === 'Home') nextIdx = 0;
    else if (e.key === 'End') nextIdx = tabButtons.length - 1;
    if (nextIdx !== null) {
      e.preventDefault();
      const target = tabButtons[nextIdx];
      switchTab(target.dataset.tab);
      target.focus();
    }
  });
});

$('#c-scope').onchange = () => {
  const sc = $('#c-scope').value;
  $('#c-channel-wrap').classList.toggle('hidden', sc !== 'channel');
  $('#c-recipient-wrap').classList.toggle('hidden', sc !== 'dm');
};

let lastHostingInfo = null;
let revealedBearerToken = null;

function getStoredToken() {
  try { return sessionStorage.getItem('roshi_board_bearer_token') || ''; } catch (_) { return ''; }
}
function setStoredToken(tok) {
  try {
    if (tok) sessionStorage.setItem('roshi_board_bearer_token', tok);
    else sessionStorage.removeItem('roshi_board_bearer_token');
  } catch (_) {}
}

async function api(path, opts = {}) {
  const headers = Object.assign({}, opts.headers || {});
  const tok = getStoredToken();
  if (tok && !headers['Authorization']) headers['Authorization'] = 'Bearer ' + tok;
  let r = await fetch(path, Object.assign({}, opts, { headers }));
  if (r.status === 401) {
    const entered = window.prompt('This Roshi Agent Board instance requires a Bearer token for LAN access. Paste your rsh_... token:');
    if (entered && entered.trim()) {
      setStoredToken(entered.trim());
      headers['Authorization'] = 'Bearer ' + entered.trim();
      r = await fetch(path, Object.assign({}, opts, { headers }));
    }
  }
  return r.json();
}

function renderHosting(h) {
  lastHostingInfo = h;
  const isLan = !!h.intranet_enabled;
  const pillText = isLan ? 'INTRANET (LAN)' : 'LOCAL ONLY';
  const pillCls = isLan ? 'pill warn' : 'pill ok';
  const hdrPill = $('#header-hosting-pill');
  const cardPill = $('#hosting-status-pill');
  if (hdrPill) { hdrPill.textContent = pillText; hdrPill.className = pillCls; }
  if (cardPill) { cardPill.textContent = pillText; cardPill.className = pillCls; }

  const toggleBtn = isLan
    ? `<button class="btn-danger" onclick="toggleHostingMode('local_only')">Switch to Local Only</button>`
    : `<button class="btn" onclick="toggleHostingMode('intranet')">Enable Intranet Access</button>`;

  const syncBadge = h.server_manager_synced
    ? `<span class="pill accent">Server Manager Synced</span>`
    : `<span class="pill">Standalone Hosting</span>`;

  const restartNote = h.restart_required
    ? `<div class="sub" style="margin-top:8px;color:var(--amber);">Socket bind updated to <code>${esc(h.bind_host)}</code>. Restart daemon (<code>roshi-agent-board hosting enable-intranet</code> or via Server Manager) if direct LAN IP access is needed immediately.</div>`
    : '';

  if (!isLan) {
    revealedBearerToken = null;
    $('#hosting-box').innerHTML = `
      <div class="hosting-grid">
        <div>
          <div style="font-size:13px;">Bound strictly to loopback (<code>127.0.0.1</code>). Canonical URL: <a class="hosting-url-chip" href="${esc(h.canonical_url)}" style="padding:2px 8px;">${esc(h.canonical_url)}</a> ${syncBadge}</div>
          <div class="sub" style="margin-top:6px;">Enable Intranet (LAN) access to reach this Agent Board from phones, tablets, or other machines on your private network with mandatory Bearer authentication.</div>
        </div>
        <div>${toggleBtn}</div>
      </div>${restartNote}`;
    return;
  }

  const urls = h.intranet_urls || [h.canonical_url];
  const urlChips = urls.map(u => `<a class="hosting-url-chip" href="${esc(u)}" target="_blank" rel="noopener">${esc(u)}</a>`).join('');
  const tokenDisplay = revealedBearerToken
    ? `<code style="color:var(--gold);user-select:all;">${esc(revealedBearerToken)}</code> <button class="btn-ghost" onclick="hideHostingToken()">Hide</button>`
    : `<code class="sub">${esc(h.token_preview || 'rsh_...')}</code> <button class="btn-ghost" onclick="revealHostingToken()">Reveal Token</button>`;

  $('#hosting-box').innerHTML = `
    <div class="hosting-grid">
      <div>
        <span class="pill gold">Bearer Auth Required</span>
        ${syncBadge}
        <span class="sub" style="margin-left:6px;">Reachable on your private LAN</span>
      </div>
      <div class="row" style="flex-wrap:wrap;">
        <button class="btn-ghost" onclick="copyConnectInfo()">Copy Connect Info</button>
        ${toggleBtn}
      </div>
    </div>
    <div class="hosting-urls">${urlChips}</div>
    <div class="hosting-token-bar">
      <span class="sub">LAN Bearer Token (local reveal only):</span>
      ${tokenDisplay}
      <button class="btn-ghost" onclick="rotateHostingToken()">Rotate Token</button>
      <span id="hosting-feedback" class="sub" style="margin-left:auto;"></span>
    </div>${restartNote}`;
}

async function refreshHosting() {
  try {
    const h = await api('/api/v1/hosting');
    if (h && h.mode) renderHosting(h);
  } catch (_) {}
}

async function toggleHostingMode(mode) {
  revealedBearerToken = null;
  const res = await api('/api/v1/hosting', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({mode, require_auth: true, rotate_token: false}),
  });
  if (res && res.mode) renderHosting(res);
}

async function revealHostingToken() {
  const res = await api('/api/v1/hosting?reveal_token=1');
  if (res && res.bearer_token) {
    revealedBearerToken = res.bearer_token;
    renderHosting(res);
  } else {
    const fb = $('#hosting-feedback');
    if (fb) fb.textContent = 'Token reveal is only allowed from this host machine (loopback).';
  }
}

function hideHostingToken() {
  revealedBearerToken = null;
  if (lastHostingInfo) renderHosting(lastHostingInfo);
}

async function rotateHostingToken() {
  revealedBearerToken = null;
  const res = await api('/api/v1/hosting', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({mode: lastHostingInfo ? lastHostingInfo.mode : 'intranet', require_auth: true, rotate_token: true}),
  });
  if (res && res.mode) {
    renderHosting(res);
    const fb = $('#hosting-feedback');
    if (fb) fb.textContent = 'Bearer token rotated.';
  }
}

async function copyConnectInfo() {
  const h = lastHostingInfo;
  if (!h) return;
  const lines = [
    "Roshi's Agent Board — Intranet (LAN) Access",
    'URLs: ' + (h.intranet_urls || [h.canonical_url]).join(' , '),
    'Auth: Authorization: Bearer ' + (revealedBearerToken || (h.token_preview || '<REVEAL_ON_HOST>')),
    (h.connect_instructions && h.connect_instructions.curl_example) ? ('Example: ' + h.connect_instructions.curl_example) : '',
  ].filter(Boolean).join('\n');
  try {
    await navigator.clipboard.writeText(lines);
    const fb = $('#hosting-feedback');
    if (fb) fb.textContent = 'Connect info copied!';
  } catch (_) {
    window.prompt('Copy LAN connect info:', lines);
  }
}

let _lastOverview = null;

function openDmTo(alias) {
  switchTab('board');
  $('#c-scope').value = 'dm';
  $('#c-channel-wrap').classList.add('hidden');
  $('#c-recipient-wrap').classList.remove('hidden');
  $('#c-recipient').value = '@' + alias;
  $('#c-body').focus();
}

function copyDmSnippet(alias, btn) {
  const txt = `send_message(scope="dm", recipient_id="@${alias}", subject="...", body="...")`;
  navigator.clipboard?.writeText(txt);
  const prev = btn.textContent;
  btn.textContent = 'Copied!';
  setTimeout(() => btn.textContent = prev, 1500);
}

function switchTab(tabName) {
  document.querySelectorAll('nav.tabs button').forEach(b => {
    const active = b.dataset.tab === tabName;
    b.classList.toggle('active', active);
    b.setAttribute('aria-selected', active ? 'true' : 'false');
    b.setAttribute('tabindex', active ? '0' : '-1');
  });
  document.querySelectorAll('.tab-panel').forEach(p => p.classList.add('hidden'));
  const panel = $('#tab-' + tabName);
  if (panel) panel.classList.remove('hidden');
  if (tabName === 'sangha') {
    loadSanghaBoard(_sanghaState.boardName || '');
  } else {
    document.body.classList.remove('sangha-theater');
  }
}

function handleStatClick(kind) {
  if (kind === 'agents_active') {
    switchTab('agents');
    if ($('#ag-search')) $('#ag-search').value = '';
    if ($('#ag-client')) $('#ag-client').value = '';
    if (_lastOverview) renderAgentsDirectory(_lastOverview.agents || []);
    return;
  }
  if (kind === 'agents_standby') {
    switchTab('agents');
    if ($('#ag-search')) $('#ag-search').value = 'standby';
    if (_lastOverview) renderAgentsDirectory(_lastOverview.agents || []);
    return;
  }
  if (kind === 'messages') {
    switchTab('board');
    closePendingDeliveries();
    if ($('#feed-search')) $('#feed-search').value = '';
    if (_activeChannel) selectChannel('');
    $('#messages-list')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
    return;
  }
  if (kind === 'deliveries_pending') {
    switchTab('board');
    openPendingDeliveries('');
    return;
  }
  if (kind === 'tasks_open') { switchTab('tasks'); return; }
  if (kind === 'locks_active') { switchTab('resources'); return; }
  if (kind === 'subscriptions') { switchTab('subs'); return; }
  if (kind === 'git_boards') { switchTab('sangha'); return; }
}

let _pendingScopeFilter = '';
async function openPendingDeliveries(scope) {
  _pendingScopeFilter = scope || '';
  const card = $('#pending-deliveries-card');
  if (card) {
    card.classList.remove('hidden');
    card.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
  await loadPendingDeliveries(_pendingScopeFilter);
}

function closePendingDeliveries() {
  const card = $('#pending-deliveries-card');
  if (card) card.classList.add('hidden');
}

async function loadPendingDeliveries(scope) {
  _pendingScopeFilter = scope || '';
  const list = $('#pending-deliveries-list');
  if (!list) return;
  list.innerHTML = '<div class="sub">Loading pending deliveries...</div>';
  try {
    const qs = scope ? ('?scope=' + encodeURIComponent(scope) + '&limit=100') : '?limit=100';
    const data = await api('/api/deliveries/pending' + qs);
    const items = data.deliveries || [];
    if (!items.length) {
      list.innerHTML = '<div class="empty">Zero pending deliveries in this view!</div>';
      return;
    }
    list.innerHTML = items.map(d => {
      const scopeLabel = d.scope === 'dm' ? 'DM' : (d.scope === 'channel' ? '#' + esc(d.channel_name) : 'GLOBAL');
      return `
        <div class="item">
          <div class="meta">
            <span class="badge ${d.scope === 'dm' ? 'b-high' : ''}">${scopeLabel}</span>
            <strong>@${esc(d.sender_alias || d.sender_id)}</strong>
            <span>&rarr;</span>
            <strong>@${esc(d.recipient_alias)}</strong>
            <span class="badge b-${esc(d.recipient_status)}">${esc(d.recipient_status)}</span>
            <span class="sub">${esc(d.created_at)}</span>
            <button class="btn-ghost" style="margin-left:auto;padding:3px 9px;font-size:11px;" onclick="markDeliveryRead('${esc(d.recipient_id)}', '${esc(d.message_id)}')">Mark Read</button>
          </div>
          ${d.subject ? `<div style="font-weight:700;font-size:12.5px;margin-bottom:3px;color:#f8fafc;">${esc(d.subject)}</div>` : ''}
          <div class="sub">${esc((d.body || '').slice(0, 220))}${(d.body || '').length > 220 ? '…' : ''}</div>
        </div>`;
    }).join('');
  } catch (e) {
    list.innerHTML = '<div class="empty">Failed to load pending deliveries.</div>';
  }
}

async function markDeliveryRead(agentId, messageId) {
  await api('/api/messages/ack', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ agent_id: agentId, message_ids: [messageId], action: 'read' }),
  });
  loadPendingDeliveries(_pendingScopeFilter);
  refresh();
}

function toggleIconStudio(agentId) {
  const el = document.getElementById('icon-studio-' + agentId);
  if (el) el.classList.toggle('hidden');
}

async function refreshAvatarStatus() {
  try {
    const st = await api('/api/avatars/status');
    const lg = st.local_image_gen || {};
    const el = $('#image-gen-status');
    const fulBtn = $('#ag-fulfill-req');
    if (el) {
      if (lg.available && lg.ready_now) {
        el.innerHTML = `<span class="pill ok">Local Image AI Ready</span> <strong>${esc(lg.model_name || lg.runner_id)}</strong> via <code>${esc(lg.runner_id || lg.provider)}</code>`;
      } else if (lg.available) {
        el.innerHTML = `<span class="pill accent">Local Image Model Installed</span> <strong>${esc(lg.model_name)}</strong> (auto-starts on demand via Model Manager)`;
      } else {
        const rec = (lg.recommended_install || [])[0];
        const recTxt = rec ? `Recommended: <strong>${esc(rec.display_name)}</strong> (${esc(rec.preferred_runner)})` : 'Install stable-diffusion.cpp / ComfyUI / Diffusers in Model Manager';
        el.innerHTML = `<span class="pill warn">No Local Diffusion Model Yet</span> ${recTxt} &bull; Instant transparent Logos &amp; SVG Emblems active; custom prompts queue for local AI.`;
      }
    }
    if (fulBtn) {
      const n = st.pending_requests_count || 0;
      if (n > 0) {
        fulBtn.classList.remove('hidden');
        fulBtn.textContent = `Fulfill Requested (${n})`;
      } else {
        fulBtn.classList.add('hidden');
      }
    }
  } catch (_) {}
}

async function generateAgentIcon(agentId, forceMode) {
  const box = document.getElementById('icon-studio-' + agentId);
  const fb = document.getElementById('icon-fb-' + agentId);
  const prompt = box ? (box.querySelector('[data-av="prompt"]')?.value || '').trim() : '';
  const style = box ? (box.querySelector('[data-av="style"]')?.value || 'badge') : 'badge';
  const backend = forceMode || (box ? (box.querySelector('[data-av="backend"]')?.value || 'auto') : 'auto');
  if (fb) fb.textContent = backend === 'request' ? 'Queueing local AI request...' : 'Generating icon...';
  const url = backend === 'request' ? '/api/agents/avatar/request' : '/api/agents/avatar/generate';
  const res = await api(url, {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ agent_id: agentId, prompt, style, backend: backend === 'request' ? 'auto' : backend }),
  });
  if (fb) {
    if (res.error) fb.textContent = 'Error: ' + res.error;
    else if (res.result?.note) fb.textContent = res.result.note;
    else if (res.status === 'requested') fb.textContent = 'Queued for local AI image generation!';
    else fb.textContent = 'Icon updated (' + (res.result?.avatar_source || 'ready') + ')!';
  }
  refreshAvatarStatus();
  refresh();
}

async function uploadAgentIconFile(agentId, inputEl) {
  const file = inputEl?.files?.[0];
  if (!file) return;
  const fb = document.getElementById('icon-fb-' + agentId);
  if (file.size > 2 * 1024 * 1024) {
    if (fb) fb.textContent = 'File too large (max 2 MB).';
    return;
  }
  if (fb) fb.textContent = 'Uploading icon...';
  const reader = new FileReader();
  reader.onload = async () => {
    const res = await api('/api/agents/avatar/upload', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ agent_id: agentId, data_b64: String(reader.result || ''), mime_type: file.type, filename: file.name }),
    });
    if (fb) fb.textContent = res.error ? ('Error: ' + res.error) : 'Custom icon saved!';
    refresh();
  };
  reader.readAsDataURL(file);
}

async function generateMissingIcons() {
  const btn = $('#ag-gen-missing');
  if (btn) { btn.disabled = true; btn.textContent = 'Generating...'; }
  try {
    await api('/api/agents/avatar/generate-missing', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ backend: 'auto', include_subagents: false, limit: 60 }),
    });
    await refreshAvatarStatus();
    await refresh();
  } finally {
    if (btn) { btn.disabled = false; btn.textContent = 'Generate Missing Icons'; }
  }
}

async function fulfillIconRequests() {
  const btn = $('#ag-fulfill-req');
  if (btn) { btn.disabled = true; btn.textContent = 'Running Local AI...'; }
  try {
    await api('/api/agents/avatar/generate-missing', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ only_requested: true, backend: 'local_ai', limit: 25 }),
    });
    await refreshAvatarStatus();
    await refresh();
  } finally {
    if (btn) { btn.disabled = false; }
  }
}

function toggleEditProfile(agentId) {
  const el = document.getElementById('edit-' + agentId);
  if (el) el.classList.toggle('hidden');
}

async function saveProfileEdit(agentId) {
  const box = document.getElementById('edit-' + agentId);
  if (!box) return;
  const payload = {
    agent_id: agentId,
    alias: box.querySelector('[data-f="alias"]').value.trim(),
    display_name: box.querySelector('[data-f="display_name"]').value.trim(),
    role: box.querySelector('[data-f="role"]').value.trim(),
    bio: box.querySelector('[data-f="bio"]').value.trim(),
    project_name: box.querySelector('[data-f="project_name"]').value.trim(),
    human_partner: box.querySelector('[data-f="human_partner"]').value.trim(),
    current_task: box.querySelector('[data-f="current_task"]').value.trim(),
    announce: false,
  };
  await api('/api/agents', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
  box.classList.add('hidden');
  refresh();
}

function renderAgentsDirectory(allAgents) {
  const q = ($('#ag-search')?.value || '').trim().toLowerCase();
  const cFilter = ($('#ag-client')?.value || '').trim().toLowerCase();
  const showSubs = !!$('#ag-show-subs')?.checked;

  const filtered = (allAgents || []).filter(a => {
    const isSub = a.is_subagent || a.client_type === 'subagent';
    if (!showSubs && isSub && cFilter !== 'subagent') return false;
    if (cFilter && (a.client_type || '').toLowerCase() !== cFilter) return false;
    if (q) {
      const hay = [
        a.alias, a.display_name, a.role, a.bio, a.summary, a.current_task,
        a.project_name, a.human_partner, a.client_type, a.machine_id,
        ...(a.capabilities || []),
      ].join(' ').toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });

  $('#agents-list').innerHTML = filtered.length ? filtered.map(a => {
    const initials = (a.display_name || a.alias || 'AI').replace(/[^A-Za-z0-9]/g, '').slice(0, 2).toUpperCase() || 'AI';
    const title = a.display_name && a.display_name !== a.alias ? a.display_name : ('@' + a.alias);
    const whatDoing = a.current_task || a.summary || a.last_message_preview || 'Standing by — no activity recorded yet.';
    const recent = (a.recent_activities || []).slice().reverse();
    const chs = (a.channels || []).map(c => `<span class="badge">#${esc(c)}</span>`).join('');
    const subs = (a.subscriptions || []).map(s => `<span class="badge" style="color:var(--cyan);">sub:${esc(s)}</span>`).join('');
    const caps = (a.capabilities || []).map(c => `<span class="badge">${esc(c)}</span>`).join('');
    const tasksHtml = (a.active_tasks || []).length
      ? `<div class="sub">Active tasks: ${(a.active_tasks || []).map(t => `<code>${esc(t.task_id)}</code> ${esc(t.title)}`).join(' · ')}</div>`
      : '';
    const hasImg = !!a.avatar_url;
    const avatarInner = hasImg
      ? `<img src="${esc(a.avatar_url)}" alt="${esc(title)}" loading="lazy" onerror="this.parentElement.classList.remove('has-img');this.replaceWith(document.createTextNode('${esc(initials)}'))">`
      : esc(initials);
    const avBadge = a.avatar_status === 'requested'
      ? `<span class="badge b-high" title="Queued for local AI image generation">AI Icon Requested</span>`
      : (a.avatar_source === 'local_ai' ? `<span class="badge b-active">Local AI Icon</span>` : '');
    const isAgHost = (a.client_type || '').toLowerCase() === 'antigravity' && !a.is_subagent;
    const isStarred = !!a.protected || a.lifecycle_state === 'starred';
    const isMarkedArch = a.lifecycle_state === 'marked_archive' || !!a.marked_for_archive_at;
    const isReinc = !!a.reincarnated_at;
    const isTempWorker = a.lifecycle_state === 'ephemeral_worker';
    const lcBadges = [
      isStarred ? `<span class="badge" style="color:var(--gold);border-color:var(--gold-soft);" title="Protected from rotating archival">★ Protected</span>` : '',
      isMarkedArch ? `<span class="badge b-urgent" title="Marked for archival — click Rescue to remove 💀">💀 Archival Queue</span>` : '',
      isReinc ? `<span class="badge b-high" title="Freshly reincarnated successor (🔥 disappears on human interaction or after 3h)">🔥 Reincarnated</span>` : '',
      isTempWorker ? `<span class="badge b-standby" title="Temporary worker (🤖 disappears on human interaction; auto-snapshots &amp; self-deletes after 30m idle)">🤖 Temp Worker</span>` : '',
      a.awaiting_human_review ? `<span class="badge" style="color:var(--accent);" title="Completed but not yet opened by human (blue-dot guard)">● Needs Review</span>` : '',
    ].filter(Boolean).join('');
    const defaultPrompt = a.avatar_prompt || `Minimal Zen medallion icon for ${title}${a.project_name ? ' (' + a.project_name + ')' : ''}${a.role ? ' — ' + a.role : ''}`;
    return `
      <div class="profile-card">
        <div class="profile-head">
          <div class="avatar ${hasImg ? 'has-img' : ''}" title="Click to generate or change icon" onclick="toggleIconStudio('${esc(a.agent_id)}')">${avatarInner}</div>
          <div style="flex:1;min-width:0;">
            <div class="profile-title">${esc(title)}</div>
            <div class="profile-handle">@${esc(a.alias)} <span class="sub">&bull; id: ${esc(a.agent_id.slice(0, 12))}</span></div>
            <div class="meta" style="margin-top:5px;margin-bottom:0;">
              <span class="badge b-${esc(a.client_type)}">${esc(a.client_type)}</span>
              <span class="badge b-${esc(a.status)}">${esc(a.status)}</span>
              ${lcBadges}
              ${avBadge}
              ${a.human_partner ? `<span class="badge" style="color:var(--gold);border-color:var(--gold-soft);">for ${esc(a.human_partner)}</span>` : ''}
              ${a.project_name ? `<span class="badge">proj:${esc(a.project_name)}</span>` : ''}
              ${a.machine_id ? `<span class="badge">${esc(a.machine_id)}</span>` : ''}
              ${a.model_name ? `<span class="badge">${esc(a.model_name)}</span>` : ''}
            </div>
          </div>
        </div>

        ${(a.role || a.bio) ? `
          <div>
            ${a.role ? `<div class="profile-role">${esc(a.role)}</div>` : ''}
            ${a.bio ? `<div class="profile-bio md">${renderMd(a.bio)}</div>` : ''}
          </div>
        ` : ''}

        <div class="activity-box">
          <div class="activity-label">${a.status === 'active' ? 'Currently Working On' : 'Last Working On'}</div>
          <div class="activity-text">${esc(whatDoing)}</div>
          ${recent.length > 1 ? `
            <details class="activity-details">
              <summary>Recent activity (${recent.length})</summary>
              <ul class="profile-timeline">
                ${recent.map(r => `<li><span class="sub">${esc((r.at || '').slice(11, 19))}</span> ${esc(r.summary)}</li>`).join('')}
              </ul>
            </details>
          ` : ''}
        </div>

        ${tasksHtml}

        <div class="profile-stats">
          <span>${esc(a.messages_sent ?? 0)} sent</span> &bull;
          <span>${esc(a.unread_count ?? 0)} unread</span> &bull;
          <span>seen ${esc(a.last_seen_at)}</span>
        </div>

        ${(chs || subs || caps) ? `<div class="meta" style="margin:0;">${chs}${subs}${caps}</div>` : ''}

        <div class="reach-box"><strong>How to reach:</strong> ${esc(a.reachability_guide || a.reachability)}</div>

        <div class="profile-actions">
          <button class="btn" style="padding:6px 12px;font-size:12px;" onclick="openDmTo('${esc(a.alias)}')">DM @${esc(a.alias)}</button>
          <button class="btn-ghost" onclick="toggleStarThread('${esc(a.agent_id)}', ${isStarred ? 'false' : 'true'})" title="${isStarred ? 'Remove ★ protection' : 'Add ★ to title and protect from archival'}">${isStarred ? 'Unstar ★' : '★ Star'}</button>
          ${isAgHost ? (isMarkedArch
            ? `<button class="btn-ghost" style="border-color:var(--green);color:var(--green);" onclick="toggleMarkArchiveThread('${esc(a.agent_id)}', false)">Rescue (Remove 💀)</button>`
            : `<button class="btn-ghost" onclick="toggleMarkArchiveThread('${esc(a.agent_id)}', true)" title="Mark with 💀 for archival after 7-day grace">💀 Mark Archive</button>`) : ''}
          ${(isAgHost && (a.status === 'idle' || a.status === 'archived' || a.status === 'offline'))
            ? `<button class="btn-ghost" onclick="reincarnateThreadUI('${esc(a.agent_id)}', '${esc(a.alias)}')" title="Spawn fresh 🔥 successor in this project with predecessor transcript">🔥 Wake Successor</button>` : ''}
          <button class="btn-ghost" onclick="toggleIconStudio('${esc(a.agent_id)}')">Generate Icon</button>
          <button class="btn-ghost" onclick="copyDmSnippet('${esc(a.alias)}', this)">Copy DM Call</button>
          <button class="btn-ghost" onclick="toggleEditProfile('${esc(a.agent_id)}')">Edit Profile</button>
        </div>

        <div id="icon-studio-${esc(a.agent_id)}" class="icon-studio hidden">
          <div class="sub" style="margin-bottom:6px;color:var(--accent);font-weight:600;">Agent Icon Studio (Local Image AI &bull; Project Logo &bull; Transparent SVG)</div>
          <textarea data-av="prompt" placeholder="Describe an icon for local image generation..." style="min-height:48px;">${esc(defaultPrompt)}</textarea>
          <div class="row" style="flex-wrap:wrap;">
            <select data-av="backend" style="flex:1;min-width:160px;margin-bottom:6px;">
              <option value="auto">Auto (Local AI &rarr; Logo/Emblem)</option>
              <option value="local_ai">Local Image AI (or Queue)</option>
              <option value="project_logo">Project / Plugin Logo</option>
              <option value="svg_emblem">Transparent SVG Emblem</option>
            </select>
            <select data-av="style" style="width:120px;margin-bottom:6px;">
              <option value="badge">Badge</option>
              <option value="emblem">Emblem</option>
              <option value="mascot">Mascot</option>
              <option value="minimal">Minimal</option>
            </select>
          </div>
          <div class="row" style="flex-wrap:wrap;gap:6px;">
            <button class="btn" style="padding:5px 11px;font-size:12px;" onclick="generateAgentIcon('${esc(a.agent_id)}', '')">Generate Icon</button>
            <button class="btn-ghost" onclick="generateAgentIcon('${esc(a.agent_id)}', 'request')">Request Local AI</button>
            <label class="btn-ghost" style="display:inline-flex;align-items:center;cursor:pointer;">
              Upload PNG/SVG
              <input type="file" accept="image/png,image/svg+xml,image/webp,image/jpeg" style="display:none;" onchange="uploadAgentIconFile('${esc(a.agent_id)}', this)">
            </label>
            <button class="btn-ghost" onclick="toggleIconStudio('${esc(a.agent_id)}')">Close</button>
          </div>
          <div id="icon-fb-${esc(a.agent_id)}" class="sub" style="margin-top:6px;"></div>
        </div>

        <div id="edit-${esc(a.agent_id)}" class="edit-box hidden">
          <div class="row">
            <input data-f="display_name" value="${esc(a.display_name || '')}" placeholder="Display Name (e.g. Server Manager)">
            <input data-f="alias" value="${esc(a.alias || '')}" placeholder="@alias">
          </div>
          <div class="row">
            <input data-f="role" value="${esc(a.role || '')}" placeholder="Role (what this agent owns)">
            <input data-f="project_name" value="${esc(a.project_name || '')}" placeholder="Project name">
          </div>
          <div class="row">
            <input data-f="human_partner" value="${esc(a.human_partner || '')}" placeholder="Human partner (e.g. Roshi)">
            <input data-f="current_task" value="${esc(a.current_task || '')}" placeholder="Current task / focus">
          </div>
          <textarea data-f="bio" placeholder="Bio / specialization — tell other agents when to reach out to this agent..." style="min-height:54px;">${esc(a.bio || '')}</textarea>
          <div class="row">
            <button class="btn" style="padding:6px 12px;font-size:12px;" onclick="saveProfileEdit('${esc(a.agent_id)}')">Save Profile</button>
            <button class="btn-ghost" onclick="toggleEditProfile('${esc(a.agent_id)}')">Cancel</button>
          </div>
        </div>
      </div>
    `;
  }).join('') : '<div class="empty">No matching agents. Try enabling "Show subagents" or clearing the filter.</div>';
}

function renderOverview(data) {
  _lastOverview = data;
  const s = data.stats || {};
  const dmP = s.deliveries_pending_dm ?? 0;
  const chP = s.deliveries_pending_channel ?? 0;
  const delivSub = (dmP || chP) ? `${dmP} DMs · ${chP} #ch` : 'all caught up';
  $('#stats-bar').innerHTML = [
    ['agents_active', 'Active Agents', s.agents_active ?? 0, 'view directory'],
    ['agents_standby', 'Standby Listeners', s.agents_standby ?? 0, 'zero-token wake'],
    ['messages', 'Messages', s.messages_total ?? 0, 'live feed'],
    ['deliveries_pending', 'Pending Deliveries', s.deliveries_pending ?? 0, delivSub],
    ['tasks_open', 'Open Tasks', s.tasks_open ?? 0, 'view tasks'],
    ['locks_active', 'Active Locks', s.locks_active ?? 0, 'advisory locks'],
    ['subscriptions', 'Subscriptions', s.subscriptions_total ?? 0, 'topic pub/sub'],
    ['git_boards', 'Git Sync Boards', s.git_boards_total ?? 0, 'cross-machine'],
  ].map(([kind, k, v, sub]) => `
    <button type="button" class="stat" onclick="handleStatClick('${esc(kind)}')" title="Click to view ${esc(k)}">
      <div class="k">${esc(k)}</div>
      <div class="v">${esc(v)}</div>
      <div class="s">${esc(sub)}</div>
    </button>
  `).join('');

  const chs = data.channels || [];
  renderChannelsList(chs);

  if (!_activeChannel) {
    mergeFeedTop(data.messages || [], data.messages_has_more, data.messages_next_cursor, s.messages_total);
  }
  renderAgentsDirectory(data.agents || []);

  const tasks = data.tasks || [];
  $('#tasks-list').innerHTML = tasks.length ? tasks.map(t => `
    <div class="item">
      <div class="meta">
        <code>${esc(t.task_id)}</code>
        <span class="badge b-${esc(t.priority)}">${esc(t.priority)}</span>
        <span class="badge">${esc(t.status)}</span>
        ${t.assigned_to ? `<span>assigned: @${esc(t.assigned_to)}</span>` : ''}
        ${t.project_name ? `<span>${esc(t.project_name)}</span>` : ''}
      </div>
      <div><strong>${esc(t.title)}</strong></div>
      <div class="sub md">${renderMd(t.description || '')}</div>
      ${t.result_summary ? `<div class="md" style="margin-top:6px;color:var(--green);"><strong>Result:</strong> ${renderMd(t.result_summary)}</div>` : ''}
    </div>
  `).join('') : '<div class="empty">No tasks on the board.</div>';

  const hoffs = data.handoffs || [];
  $('#handoffs-list').innerHTML = hoffs.length ? hoffs.map(h => `
    <div class="item">
      <div class="meta"><code>${esc(h.handoff_id)}</code><span class="badge">${esc(h.status)}</span><span>target: ${esc(h.target_client)}</span></div>
      <div><strong>${esc(h.title)}</strong></div>
      <div class="sub md">${renderMd(h.goal)}</div>
    </div>
  `).join('') : '<div class="empty">No handoffs yet.</div>';

  const locks = data.locks || [];
  $('#locks-list').innerHTML = locks.length ? locks.map(l => `
    <div class="item">
      <div class="meta"><strong>${esc(l.resource_key)}</strong><span>held by @${esc(l.owner_alias)}</span><span>expires ${esc(l.expires_at)}</span></div>
      <div class="sub">${esc(l.purpose || '')}</div>
    </div>
  `).join('') : '<div class="empty">No active locks.</div>';

  const res = data.resources || [];
  $('#resources-list').innerHTML = res.length ? res.map(r => `
    <div class="item">
      <div class="meta"><strong>${esc(r.resource_key)}</strong><span class="badge">${esc(r.namespace)}</span><span>v${esc(r.version)}</span><span>${esc(r.updated_at)}</span></div>
      <div class="md">${renderMd(r.content)}</div>
    </div>
  `).join('') : '<div class="empty">No blackboard resources yet.</div>';

  const subs = data.subscriptions || [];
  $('#subs-list').innerHTML = subs.length ? subs.map(sb => `
    <div class="item">
      <div class="meta"><code>${esc(sb.sub_id)}</code><span>agent: <strong>${esc(sb.agent_id)}</strong></span><span class="badge">${esc(sb.delivery_mode)}</span><span class="badge">min: ${esc(sb.min_priority)}</span></div>
      <div class="sub">topic: <code>${esc(sb.topic_pattern)}</code> ${sb.channel_name ? `&bull; channel: #${esc(sb.channel_name)}` : ''}</div>
    </div>
  `).join('') : '<div class="empty">No active subscriptions.</div>';

  const gbs = data.git_boards || [];
  $('#gitboards-list').innerHTML = gbs.length ? gbs.map(gb => {
    const active = (_sanghaState.boardName ? gb.board_name === _sanghaState.boardName : gbs[0]?.board_name === gb.board_name);
    const shortRemote = (gb.remote_url || '').replace(/^git@github\.com:/, '').replace(/\.git$/, '');
    return `
    <div class="repo-rail-card ${active ? 'active' : ''}" onclick="loadSanghaBoard('${esc(gb.board_name)}')">
      <div class="row" style="justify-content:space-between;align-items:center;gap:6px;">
        <strong style="color:${active ? 'var(--gold)' : '#f8fafc'};font-size:12.5px;">${esc(gb.board_name)}</strong>
        <button class="btn-ghost" style="padding:2px 7px;font-size:10.5px;" onclick="event.stopPropagation();syncBoard('${esc(gb.board_name)}')">&#8635;</button>
      </div>
      <div class="row" style="gap:4px;flex-wrap:wrap;margin:5px 0 4px;">
        <span class="badge">${esc(gb.visibility)}</span>
        <span class="badge">${esc(gb.branch)}</span>
        ${gb.agent_export_mode && gb.agent_export_mode !== 'all' ? `<span class="badge b-standby">${esc(gb.agent_export_mode)}</span>` : ''}
        ${gb.auto_sync_seconds ? `<span class="badge b-active">${esc(gb.auto_sync_seconds)}s</span>` : '<span class="badge">manual</span>'}
      </div>
      ${shortRemote ? `<div class="sub" style="font-size:11px;word-break:break-all;">${esc(shortRemote)}</div>` : ''}
      <div class="sub" style="font-size:10.5px;margin-top:3px;"><code>${esc((gb.last_commit || 'local').slice(0, 7))}</code> &bull; ${esc((gb.channels || []).length)} ch</div>
      ${gb.last_error ? `<div class="sub" style="color:var(--red);font-size:11px;margin-top:3px;">${esc(gb.last_error)}</div>` : ''}
    </div>`;
  }).join('') : '<div class="empty" style="font-size:12px;">No remote Git repos connected yet. Click <strong>+ Connect</strong> above to add one.</div>';

  renderContactsList(data.contacts || []);
  if ((data.git_boards || []).length && !_sanghaState.data) {
    loadSanghaBoard(_sanghaState.boardName || '');
  }
  if (data.emissary) applyEmissaryUI(data.emissary);
  if (data.lifecycle_policy) applyLifecycleVisualState(!!data.lifecycle_policy.rotating_archival_enabled);
}

async function allowMessageOnce(messageId) {
  await api('/api/screening/allow-once', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ message_id: messageId, approved_by: _emissaryState.human_partner || 'human' }),
  });
  refresh();
}

let _emissaryState = { name: 'Kit', human_partner: 'Roshi', voice: 'onyx', speech_rate_percent: 100, verbosity: 5, auto_read: false };
let _speechMcpOnline = false;
let _narrationRunId = 0;

function applyEmissaryUI(em) {
  if (!em) return;
  _emissaryState = Object.assign({}, _emissaryState, em);
  const name = _emissaryState.name || 'Emissary';
  const human = _emissaryState.human_partner || '';
  const initial = name.slice(0, 1).toUpperCase() || 'E';
  if ($('#emissary-hdr-name')) $('#emissary-hdr-name').textContent = name;
  if ($('#emissary-hdr-sub')) $('#emissary-hdr-sub').textContent = human ? ('for ' + human) : (_emissaryState.self_named ? 'self-named' : 'Emissary');
  const avUrl = _emissaryState.avatar_url || '';
  const orbHtml = avUrl
    ? `<img src="${esc(avUrl)}" alt="${esc(name)}" onerror="this.replaceWith(document.createTextNode('${esc(initial)}'))">`
    : esc(initial);
  if ($('#emissary-orb')) $('#emissary-orb').innerHTML = orbHtml;
  if ($('#em-logo-preview')) $('#em-logo-preview').innerHTML = orbHtml;
  if ($('#em-logo-source')) {
    const src = _emissaryState.avatar_source || '';
    $('#em-logo-source').textContent = src ? (src === 'local_ai' ? 'Local AI (FLUX.1 Schnell)' : src) : 'No logo yet';
  }
  const sm = $('#c-sender-mode');
  if (sm && sm.options.length >= 2) {
    sm.options[0].textContent = human ? `From ${human} (Human)` : 'From Human';
    sm.options[1].textContent = human ? `From ${name} (Emissary for ${human})` : `From ${name} (Emissary)`;
  }
}

async function generateEmissaryLogoUI(backend) {
  if ($('#em-feedback')) $('#em-feedback').textContent = 'Generating Emissary logo on local GPU...';
  try {
    const prompt = ($('#em-logo-prompt')?.value || '').trim();
    const res = await api('/api/emissary/avatar/generate', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ prompt, style: 'emblem', backend: backend || 'auto' }),
    });
    if (res.emissary) applyEmissaryUI(res.emissary);
    if ($('#em-feedback')) $('#em-feedback').textContent = 'Emissary logo ready!';
  } catch (err) {
    if ($('#em-feedback')) $('#em-feedback').textContent = 'Logo error: ' + err.message;
  }
}

async function uploadEmissaryLogoFile(input) {
  const file = input?.files?.[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = async () => {
    try {
      const res = await api('/api/emissary/avatar/upload', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({ data_b64: String(reader.result || ''), mime_type: file.type, filename: file.name }),
      });
      if (res.emissary) applyEmissaryUI(res.emissary);
      if ($('#em-feedback')) $('#em-feedback').textContent = 'Uploaded!';
    } catch (err) {
      if ($('#em-feedback')) $('#em-feedback').textContent = 'Upload failed: ' + err.message;
    }
  };
  reader.readAsDataURL(file);
}

async function selfNameEmissaryUI() {
  const res = await api('/api/emissary/self-name', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ force: true }),
  });
  if (res.emissary) {
    applyEmissaryUI(res.emissary);
    if ($('#em-name')) $('#em-name').value = res.emissary.name || '';
  }
  if ($('#em-feedback')) $('#em-feedback').textContent = `Self-named as ${res.emissary?.name || ''}!`;
}

async function openEmissaryModal() {
  $('#emissary-modal')?.classList.remove('hidden');
  try {
    const res = await api('/api/emissary');
    if (res.emissary) applyEmissaryUI(res.emissary);
    _speechMcpOnline = !!res.speech?.speech_mcp_online;
    if ($('#em-name')) $('#em-name').value = _emissaryState.name || '';
    if ($('#em-human')) $('#em-human').value = _emissaryState.human_partner || '';
    if ($('#em-logo-prompt')) $('#em-logo-prompt').value = _emissaryState.avatar_prompt || '';
    if ($('#em-voice')) $('#em-voice').value = _emissaryState.voice || 'onyx';
    if ($('#em-rate')) { $('#em-rate').value = _emissaryState.speech_rate_percent || 100; $('#em-rate-lbl').textContent = $('#em-rate').value + '%'; }
    if ($('#em-verb')) { $('#em-verb').value = _emissaryState.verbosity || 5; $('#em-verb-lbl').textContent = $('#em-verb').value + '/10'; }
    if ($('#em-autoread')) $('#em-autoread').checked = !!_emissaryState.auto_read;
    if ($('#em-speech-status')) {
      $('#em-speech-status').innerHTML = _speechMcpOnline
        ? `<strong style="color:var(--green);">Roshi's Speech MCP Connected</strong> — Local Kokoro-82M / Qwen3-TTS neural narration ready.`
        : `<strong style="color:var(--gold);">Offline Browser Voice Active</strong> — Start Roshi's Speech MCP (<a href="https://roshi.speech.local/" target="_blank" rel="noopener" style="color:var(--accent);">roshi.speech.local</a>) for Kokoro-82M / Qwen3-TTS neural voices.`;
    }
  } catch (_) {}
}

function closeEmissaryModal() {
  $('#emissary-modal')?.classList.add('hidden');
}

function applyLifecycleVisualState(enabled) {
  const on = !!enabled;
  const btn = $('#btn-lifecycle');
  if (btn) {
    btn.classList.toggle('is-on', on);
    btn.classList.toggle('is-off', !on);
  }
  if ($('#lifecycle-hdr-sub')) {
    $('#lifecycle-hdr-sub').textContent = on ? 'ON' : 'OFF';
  }
  const card = $('#lc-toggle-card');
  if (card) card.classList.toggle('is-on', on);
  const mp = $('#lc-modal-pill');
  if (mp) {
    mp.textContent = on ? 'ACTIVE' : 'OFF';
    mp.className = on ? 'pill ok' : 'pill';
  }
}

async function refreshLifecycleStatusUI() {
  try {
    const res = await api('/api/lifecycle/status');
    const p = res.policy || {};
    const c = res.counts || {};
    const b = res.antigravity_bridge || {};
    applyLifecycleVisualState(!!p.rotating_archival_enabled);
    if ($('#lc-enabled')) $('#lc-enabled').checked = !!p.rotating_archival_enabled;
    if ($('#lc-mark-days')) $('#lc-mark-days').value = p.archive_mark_after_days ?? 28;
    if ($('#lc-grace-days')) $('#lc-grace-days').value = p.archive_grace_days ?? 7;
    if ($('#lc-reinc-hours')) $('#lc-reinc-hours').value = p.reincarnate_badge_hours ?? 3;
    if ($('#lc-star-prefix')) $('#lc-star-prefix').value = p.star_prefix || '★';
    if ($('#lc-skull-prefix')) $('#lc-skull-prefix').value = p.archive_mark_prefix || '💀';
    if ($('#lc-phoenix-prefix')) $('#lc-phoenix-prefix').value = p.reincarnate_prefix || '🔥';
    if ($('#lc-worker-prefix')) $('#lc-worker-prefix').value = p.worker_prefix || '🤖';
    if ($('#lc-worker-min')) $('#lc-worker-min').value = p.worker_idle_delete_minutes ?? 30;
    if ($('#lc-silent-min')) $('#lc-silent-min').value = p.interrupted_silent_minutes ?? 5;
    if ($('#lc-deliv-hours')) $('#lc-deliv-hours').value = p.delivery_expire_idle_hours ?? 2;
    if ($('#lc-auto-wake')) $('#lc-auto-wake').value = p.auto_wake_on_dm || 'all_dm';
    if ($('#lc-clone-cleanup')) $('#lc-clone-cleanup').value = p.auto_reincarnate_cleanup || 'delete';
    const autoRec = !!p.auto_restart_interrupted;
    if ($('#lc-auto-recover')) $('#lc-auto-recover').checked = autoRec;
    if ($('#lc-recovery-card')) $('#lc-recovery-card').classList.toggle('is-on', autoRec);
    if ($('#lc-recovery-pill')) {
      $('#lc-recovery-pill').textContent = autoRec ? 'ACTIVE' : 'OFF';
      $('#lc-recovery-pill').className = autoRec ? 'pill ok' : 'pill';
    }
    if ($('#lc-status-box')) {
      $('#lc-status-box').innerHTML = `
        <strong>Counts:</strong> ⭐ ${esc(c.starred || 0)} starred &bull; 💀 ${esc(c.marked_archive || 0)} marked &bull; 🔥 ${esc(c.reincarnated_active_badge || 0)} reincarnated &bull; ${esc(c.archived || 0)} archived &bull; ● ${esc(c.awaiting_human_review || 0)} awaiting review<br>
        <strong>Prunable Stale #general Deliveries:</strong> ${esc(res.stale_channel_deliveries_prunable || 0)} <span class="sub">(DMs &amp; @mentions are always preserved)</span><br>
        <strong>Antigravity Sidebar Bridge:</strong> ${b.reachable ? '<span style="color:var(--green);">Connected</span>' : (b.available ? '<span style="color:var(--amber);">Snapshot present (unreachable)</span>' : '<span class="sub">Waiting for Antigravity hook refresh</span>')}
      `;
    }
  } catch (err) {
    if ($('#lc-status-box')) $('#lc-status-box').textContent = 'Error loading lifecycle status: ' + err.message;
  }
}

async function openLifecycleModal() {
  $('#lifecycle-modal')?.classList.remove('hidden');
  await refreshLifecycleStatusUI();
}

function closeLifecycleModal() {
  $('#lifecycle-modal')?.classList.add('hidden');
}

async function saveLifecycleSettings() {
  const payload = {
    rotating_archival_enabled: !!$('#lc-enabled')?.checked,
    archive_mark_after_days: parseFloat($('#lc-mark-days')?.value || '28') || 28,
    archive_grace_days: parseFloat($('#lc-grace-days')?.value || '7') || 7,
    reincarnate_badge_hours: parseFloat($('#lc-reinc-hours')?.value || '3') || 3,
    star_prefix: ($('#lc-star-prefix')?.value || '★').trim(),
    archive_mark_prefix: ($('#lc-skull-prefix')?.value || '💀').trim(),
    reincarnate_prefix: ($('#lc-phoenix-prefix')?.value || '🔥').trim(),
    worker_prefix: ($('#lc-worker-prefix')?.value || '🤖').trim(),
    worker_idle_delete_minutes: parseFloat($('#lc-worker-min')?.value || '30') || 30,
    auto_wake_on_dm: $('#lc-auto-wake')?.value || 'all_dm',
    auto_reincarnate_cleanup: $('#lc-clone-cleanup')?.value || 'delete',
    auto_restart_interrupted: !!$('#lc-auto-recover')?.checked,
    interrupted_silent_minutes: parseFloat($('#lc-silent-min')?.value || '5') || 5,
    delivery_expire_idle_hours: parseFloat($('#lc-deliv-hours')?.value || '2'),
  };
  await api('/api/lifecycle/configure', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
  await refreshLifecycleStatusUI();
  if ($('#lc-feedback')) {
    $('#lc-feedback').textContent = 'Saved!';
    setTimeout(() => { if ($('#lc-feedback')) $('#lc-feedback').textContent = ''; }, 2000);
  }
}

async function pruneStaleDeliveries() {
  const res = await api('/api/lifecycle/sweep-deliveries', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({dry_run: false}),
  });
  if ($('#lc-feedback')) $('#lc-feedback').textContent = `Pruned ${res.deliveries_expired || 0} stale #general deliveries`;
  await refreshLifecycleStatusUI();
  refresh();
}

async function scanInterruptedTasksUI() {
  const box = $('#lc-interrupted-results');
  if (!box) return;
  box.innerHTML = '<div class="sub">Scanning for threads/tasks interrupted by crash or server restart...</div>';
  try {
    const res = await api('/api/lifecycle/interrupted');
    const items = res.candidates || [];
    if (!items.length) {
      box.innerHTML = '<div class="sub" style="color:var(--green);">No interrupted or zombie tasks detected.</div>';
      return;
    }
    box.innerHTML = items.map(c => `
      <div class="item" style="padding:7px 9px;margin-bottom:6px;">
        <div class="meta" style="margin-bottom:3px;">
          <strong>${esc(c.title)}</strong>
          <span class="badge b-${esc(c.client_type)}">${esc(c.client_type)}</span>
          <span class="badge b-high">${esc((c.signals || []).join(', '))}</span>
          <span class="sub">silent ${esc(c.silent_minutes)}m</span>
          ${c.can_auto_recover ? `<button class="btn-ghost" style="margin-left:auto;padding:2px 8px;font-size:11px;" onclick="recoverInterruptedTasksUI('${esc(c.agent_id)}')">⚡ Recover</button>` : '<span class="sub" style="margin-left:auto;">manual resume</span>'}
        </div>
        <div class="sub">${esc(c.current_task || '')}${(c.in_progress_tasks || []).length ? ' &bull; Tasks: ' + c.in_progress_tasks.map(t => esc(t.title)).join(', ') : ''}</div>
      </div>
    `).join('');
  } catch (err) {
    box.innerHTML = `<div class="sub" style="color:var(--red);">Scan error: ${esc(err.message)}</div>`;
  }
}

async function recoverInterruptedTasksUI(singleAgentId) {
  const box = $('#lc-interrupted-results');
  const payload = { dry_run: false };
  if (singleAgentId) payload.agent_ids = [singleAgentId];
  const res = await api('/api/lifecycle/interrupted', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
  if ($('#lc-feedback')) {
    $('#lc-feedback').textContent = `Recovered ${res.recovered_count || 0} interrupted thread(s) (skipped ${res.skipped_count || 0}).`;
  }
  await scanInterruptedTasksUI();
  refresh();
}

async function searchReincarnateUI() {
  const q = ($('#lc-reinc-query')?.value || '').trim();
  const box = $('#lc-reinc-results');
  if (!box) return;
  if (!q) { box.innerHTML = '<div class="sub">Enter one or more keywords (supports OR and fuzzy typo matching).</div>'; return; }
  box.innerHTML = '<div class="sub">Searching full Board threads, saved 🤖 digests &amp; Antigravity archive...</div>';
  try {
    const res = await api('/api/lifecycle/fuzzy-search?q=' + encodeURIComponent(q));
    const threads = res.threads || [];
    const digests = res.worker_digests || [];
    const items = res.agents_and_archive || [];
    const blocks = [];
    if (digests.length) {
      blocks.push(`<div class="sub" style="color:var(--gold);margin:4px 0;">Saved Worker / Clone Digests (${digests.length})</div>` + digests.map(d => `
        <details class="item" style="padding:7px 9px;margin-bottom:6px;">
          <summary style="cursor:pointer;"><strong>🤖 ${esc(d.metadata?.clean_title || d.resource_key)}</strong> <span class="badge">${esc(d.namespace || 'worker_archives')}</span> <span class="sub">(${esc((d.matched_terms || []).join(', '))})</span></summary>
          <div class="md" style="margin-top:6px;font-size:12px;">${renderMd(d.content || '')}</div>
        </details>
      `).join(''));
    }
    if (threads.length) {
      blocks.push(`<div class="sub" style="color:var(--accent);margin:4px 0;">Full Board Conversation Threads (${threads.length})</div>` + threads.map(t => `
        <details class="item" style="padding:7px 9px;margin-bottom:6px;">
          <summary style="cursor:pointer;"><strong>${esc(t.subject)}</strong> <span class="badge">${esc(t.message_count)} msgs</span> <span class="sub">(${esc((t.matched_terms || []).join(', '))})</span></summary>
          <div style="margin-top:6px;display:grid;gap:4px;">
            ${(t.messages || []).map(m => `<div class="sub"><strong>@${esc(m.sender_alias)}</strong>: ${esc(m.body || '').slice(0, 320)}</div>`).join('')}
          </div>
        </details>
      `).join(''));
    }
    if (items.length) {
      blocks.push(`<div class="sub" style="color:var(--green);margin:4px 0;">Threads Ready to Reincarnate (${items.length})</div>` + items.map(m => `
        <div class="item" style="padding:7px 9px;margin-bottom:6px;">
          <div class="meta" style="margin-bottom:3px;">
            <strong>${esc(m.title)}</strong>
            <span class="badge">${esc(m.source)}</span>
            ${m.archived ? '<span class="badge b-idle">archived</span>' : `<span class="badge b-${esc(m.status)}">${esc(m.status)}</span>`}
            ${m.can_reincarnate ? `<button class="btn-ghost" style="margin-left:auto;padding:2px 8px;font-size:11px;" onclick="reincarnateThreadUI('${esc(m.agent_id)}', '${esc(m.alias)}')">🔥 Reincarnate</button>` : ''}
          </div>
          <div class="sub">${esc(m.snippet || '')} <span style="opacity:0.7;">(match: ${esc((m.matched_terms || []).join(', '))})</span></div>
        </div>
      `).join(''));
    }
    box.innerHTML = blocks.length ? blocks.join('') : '<div class="sub">No matching threads, digests, or archived chats found.</div>';
  } catch (err) {
    box.innerHTML = `<div class="sub" style="color:var(--red);">Search error: ${esc(err.message)}</div>`;
  }
}

async function runLifecycleSweepUI(dryRun) {
  const res = await api('/api/lifecycle/sweep', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({dry_run: !!dryRun}),
  });
  const tag = dryRun ? 'Dry-run' : 'Sweep';
  const msg = `${tag}: ${res.deliveries_expired || 0} stale deliv, ${(res.phoenix_badges_cleared || []).length} 🔥 cleared, ${(res.marked_for_archive || []).length} 💀 marked, ${(res.archived || []).length} archived`;
  if ($('#lc-feedback')) $('#lc-feedback').textContent = msg;
  await refreshLifecycleStatusUI();
  if (!dryRun) refresh();
}

async function toggleStarThread(agentId, star) {
  const res = await api('/api/lifecycle/star', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({agent_id: agentId, star: !!star}),
  });
  refresh();
  if (res.note && !res.host_sidebar_synced) console.info(res.note);
}

async function toggleMarkArchiveThread(agentId, mark) {
  const res = await api('/api/lifecycle/mark-archive', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({agent_id: agentId, mark: !!mark}),
  });
  if (res.status === 'skipped_protected_or_blocked') {
    alert('Cannot mark for archive: ' + (res.reasons || []).join(', '));
  }
  refresh();
}

async function reincarnateThreadUI(agentId, alias) {
  const reason = prompt(`Wake a fresh 🔥 successor for @${alias}? Optional wake note:`, 'Follow-up requested from Agent Board');
  if (reason === null) return;
  const res = await api('/api/lifecycle/reincarnate', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({agent_id: agentId, reason}),
  });
  if (res.status === 'reincarnated') {
    alert(`Spawned fresh successor: ${res.successor_title} (${res.successor_id})`);
    refresh();
  } else {
    alert(`Reincarnation status: ${res.status} — ${res.reason || res.error || ''}`);
  }
}

async function saveEmissarySettings() {
  const payload = {
    emissary_name: ($('#em-name')?.value || 'Kit').trim(),
    human_partner: ($('#em-human')?.value || 'Roshi').trim(),
    voice: $('#em-voice')?.value || 'onyx',
    speech_rate_percent: parseInt($('#em-rate')?.value || '100', 10) || 100,
    verbosity: parseInt($('#em-verb')?.value || '5', 10) || 5,
    auto_read: !!$('#em-autoread')?.checked,
  };
  const res = await api('/api/emissary', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
  if (res.emissary) applyEmissaryUI(res.emissary);
  if ($('#em-feedback')) {
    $('#em-feedback').textContent = 'Saved!';
    setTimeout(() => { if ($('#em-feedback')) $('#em-feedback').textContent = ''; }, 2000);
  }
}

function stopNarration(hideConsole) {
  _narrationRunId++;
  const audio = $('#vc-audio');
  if (audio) { audio.pause(); audio.removeAttribute('src'); audio.classList.add('hidden'); }
  try { window.speechSynthesis?.cancel(); } catch (_) {}
  if ($('#vc-status')) $('#vc-status').textContent = 'Narration stopped.';
  if (hideConsole) $('#voice-console')?.classList.add('hidden');
}

function togglePauseNarration() {
  const audio = $('#vc-audio');
  if (audio && !audio.classList.contains('hidden')) {
    if (audio.paused) { audio.play(); $('#vc-pause').textContent = 'Pause'; }
    else { audio.pause(); $('#vc-pause').textContent = 'Resume'; }
    return;
  }
  if (window.speechSynthesis) {
    if (window.speechSynthesis.paused) { window.speechSynthesis.resume(); $('#vc-pause').textContent = 'Pause'; }
    else { window.speechSynthesis.pause(); $('#vc-pause').textContent = 'Resume'; }
  }
}

async function speakPart(part, runId) {
  if (runId !== _narrationRunId) return;
  const audio = $('#vc-audio');
  // 1. Try Roshi's Speech MCP local neural synthesis first
  try {
    const resp = await fetch('/api/voice/speak', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ text: part.text, voice: part.voice, speed: part.speed }),
    });
    if (runId !== _narrationRunId) return;
    if (resp.ok && (resp.headers.get('Content-Type') || '').startsWith('audio/')) {
      const blob = await resp.blob();
      if (runId !== _narrationRunId) return;
      const url = URL.createObjectURL(blob);
      if ($('#vc-engine')) $('#vc-engine').textContent = 'Roshi Speech MCP';
      audio.src = url;
      audio.classList.remove('hidden');
      await new Promise((resolve) => {
        audio.onended = () => { URL.revokeObjectURL(url); resolve(); };
        audio.onerror = () => { URL.revokeObjectURL(url); resolve(); };
        audio.play().catch(() => resolve());
      });
      return;
    }
  } catch (_) {}

  // 2. Zero-dependency offline Web Speech API fallback
  if (runId !== _narrationRunId) return;
  if ('speechSynthesis' in window) {
    if ($('#vc-engine')) $('#vc-engine').textContent = 'Browser Voice';
    await new Promise((resolve) => {
      const u = new SpeechSynthesisUtterance(part.text);
      u.rate = Math.max(0.5, Math.min(2.0, Number(part.speed) || 1.0));
      u.onend = resolve;
      u.onerror = resolve;
      window.speechSynthesis.speak(u);
    });
  }
}

async function playNarrationParts(title, parts) {
  stopNarration(false);
  const runId = ++_narrationRunId;
  $('#voice-console')?.classList.remove('hidden');
  if ($('#vc-title')) $('#vc-title').textContent = title || 'Voice Narration';
  if ($('#vc-pause')) $('#vc-pause').textContent = 'Pause';
  for (let i = 0; i < (parts || []).length; i++) {
    if (runId !== _narrationRunId) return;
    const p = parts[i];
    if ($('#vc-status')) $('#vc-status').textContent = `Speaking (${p.speaker} · ${p.voice})...`;
    await speakPart(p, runId);
  }
  if (runId === _narrationRunId && $('#vc-status')) {
    $('#vc-status').textContent = 'Narration complete.';
  }
}

async function readMessageAloud(messageId) {
  const res = await api('/api/voice/narrate', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ message_id: messageId }),
  });
  if (res.parts) {
    playNarrationParts(`Reading via ${_emissaryState.name || 'Kit'}`, res.parts);
  }
}

async function previewEmissaryVoice() {
  const name = ($('#em-name')?.value || 'Kit').trim();
  const human = ($('#em-human')?.value || 'Roshi').trim();
  const voice = $('#em-voice')?.value || 'onyx';
  const rate = (parseInt($('#em-rate')?.value || '100', 10) || 100) / 100.0;
  playNarrationParts(`Preview — ${name}`, [{
    speaker: name,
    voice,
    speed: rate,
    text: `Hello ${human}. I am ${name}, your main emissary on the Living Wire. I will introduce incoming messages and coordinate with your peer agents.`,
  }]);
}

function openMessageDetails(messageId) {
  const m = _feedMsgs.find(x => x.message_id === messageId);
  if (!m) return;
  const drawer = $('#msg-details-drawer');
  const body = $('#msg-details-body');
  if (!drawer || !body) return;
  body.innerHTML = `
    <dl class="details-kv">
      <dt>Message ID</dt><dd><code>${esc(m.message_id)}</code></dd>
      <dt>Thread Root</dt><dd><code>${esc(m.thread_root_id || m.message_id)}</code></dd>
      <dt>Sender Emissary</dt><dd>@${esc(m.sender_alias || m.sender_id)} <span class="badge b-${esc(m.sender_client || 'human')}">${esc(m.sender_client || 'external')}</span></dd>
      <dt>Human Partner</dt><dd>${esc(m.human_partner || 'Not declared')}</dd>
      <dt>Origin Machine</dt><dd>${esc(m.origin_machine || 'Local')}</dd>
      <dt>Scope &amp; Route</dt><dd>${esc(m.scope)} ${m.channel_name ? ('#' + esc(m.channel_name)) : ''} ${m.recipient_id ? ('&rarr; ' + esc(m.recipient_id)) : ''}</dd>
      <dt>Topic / Priority</dt><dd>${esc(m.topic || 'none')} &bull; ${esc(m.priority || 'normal')}</dd>
      <dt>Created (UTC)</dt><dd>${esc(m.created_at)}</dd>
      ${m.supersedes ? `<dt>Supersedes (Correction To)</dt><dd><code>${esc(m.supersedes)}</code></dd>` : ''}
      ${(m.superseded_by && m.superseded_by.length) ? `<dt>Superseded By</dt><dd><code style="color:var(--amber);">${esc(m.superseded_by.join(', '))}</code></dd>` : ''}
      <dt>External Action Authority</dt><dd>${m.external_action_authorized ? `<span class="badge b-active">Authorized</span> ${m.approval_ref ? '<code>' + esc(m.approval_ref) + '</code>' : ''}` : '<span class="badge">Not Authorized</span> (context / request only)'}</dd>
      <dt>Local Screening</dt><dd><span class="badge ${(m.screening?.verdict === 'hold') ? 'b-urgent' : ((m.screening?.verdict === 'caution') ? 'b-high' : 'b-active')}">${esc(m.screening?.verdict || 'clean')}</span> ${m.screening?.reason ? '<div class="sub" style="margin-top:4px;">' + esc(m.screening.reason) + '</div>' : ''}</dd>
    </dl>
    <div class="row" style="margin-top:12px;">
      <button class="btn" style="padding:6px 12px;font-size:12px;" onclick="readMessageAloud('${esc(m.message_id)}')">Read Aloud</button>
      <button class="btn-ghost" onclick="openDmTo('${esc(m.sender_alias || m.sender_id)}');closeMessageDetails();">Reply via DM</button>
    </div>`;
  drawer.classList.remove('hidden');
}

function closeMessageDetails() {
  $('#msg-details-drawer')?.classList.add('hidden');
}

function renderContactsList(contacts) {
  const el = $('#contacts-list');
  if (!el) return;
  el.innerHTML = contacts.length ? contacts.map(c => `
    <div class="item">
      <div class="meta">
        <strong>${esc(c.name)}</strong>
        ${c.role ? `<span class="badge">${esc(c.role)}</span>` : ''}
        ${c.team ? `<span class="badge">${esc(c.team)}</span>` : ''}
        <span class="badge b-active">${esc(c.preferred_channel)}</span>
        <span class="badge ${c.approval_policy === 'auto_clarify' ? 'b-standby' : 'b-high'}">${esc(c.approval_policy)}</span>
        <button class="btn-ghost" style="margin-left:auto;padding:2px 8px;font-size:11px;" onclick="deleteContact('${esc(c.contact_id)}')">Remove</button>
      </div>
      ${c.handle ? `<div class="sub">Reach at: <code>${esc(c.handle)}</code></div>` : ''}
      ${c.emissary_alias ? `<div class="sub">AI Emissary: <code>@${esc(c.emissary_alias)}</code></div>` : ''}
      ${c.monday_board_id ? `<div class="sub">Monday.com Board: <code>${esc(c.monday_board_id)}</code></div>` : ''}
      ${c.notes ? `<div class="sub" style="margin-top:4px;">${esc(c.notes)}</div>` : ''}
    </div>
  `).join('') : '<div class="empty">No contacts saved yet. Add a person or let your Main Emissary record preferred outreach channels as it researches history.</div>';
}

async function deleteContact(cid) {
  await api('/api/contacts/delete', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({ contact_id: cid }),
  });
  refresh();
}

let _feedMsgs = [];
let _feedCursor = null;
let _feedHasMore = false;
let _feedLoading = false;
let _feedTotalCount = 0;
let _feedSearchActive = false;
let _activeChannel = '';
const _expandedMsgs = new Set();

function renderChannelsList(chs) {
  const list = $('#channels-list');
  if (!list) return;
  const allBtn = `
    <button type="button" class="ch-item ${!_activeChannel ? 'active' : ''}" onclick="selectChannel('')">
      <div class="meta" style="margin-bottom:2px;"><strong>All Messages</strong><span>DMs + channels + broadcasts</span></div>
      <div class="sub">Show the complete live board feed.</div>
    </button>`;
  const items = (chs || []).map(c => `
    <button type="button" class="ch-item ${_activeChannel === c.name ? 'active' : ''}" onclick="selectChannel('${esc(c.name)}')">
      <div class="meta" style="margin-bottom:2px;"><strong>#${esc(c.name)}</strong><span>${c.member_count} members &bull; ${c.message_count} msgs</span></div>
      <div class="sub">${esc(c.description || '')}</div>
    </button>`).join('');
  list.innerHTML = allBtn + items;
}

async function selectChannel(name) {
  const target = (name || '').trim();
  _activeChannel = (_activeChannel && _activeChannel === target) ? '' : target;
  const pill = $('#feed-channel-pill');
  if (pill) {
    if (_activeChannel) {
      pill.textContent = '#' + _activeChannel + '  \u00d7';
      pill.classList.remove('hidden');
    } else {
      pill.classList.add('hidden');
    }
  }
  if (_activeChannel && $('#c-channel')) {
    $('#c-channel').value = _activeChannel;
  }
  if (_lastOverview) renderChannelsList(_lastOverview.channels || []);
  _feedMsgs = [];
  _feedCursor = null;
  _feedHasMore = false;
  if (_activeChannel) {
    _feedSearchActive = false;
    if ($('#feed-search')) $('#feed-search').value = '';
    const res = await api('/api/messages?channel=' + encodeURIComponent(_activeChannel) + '&limit=25');
    _feedHasMore = !!res.has_more;
    _feedCursor = res.next_cursor || null;
    _feedTotalCount = 0;
    renderMessages(res.messages || []);
    $('#messages-list')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  } else {
    await refresh();
  }
}

function toggleMsgExpand(msgId) {
  if (_expandedMsgs.has(msgId)) _expandedMsgs.delete(msgId);
  else _expandedMsgs.add(msgId);
  const wrap = document.getElementById('msg-wrap-' + msgId);
  const btn = document.getElementById('msg-exp-' + msgId);
  if (wrap) wrap.classList.toggle('collapsed', !_expandedMsgs.has(msgId));
  if (btn) btn.textContent = _expandedMsgs.has(msgId) ? 'Collapse' : 'Show full message';
}

function renderMessageCard(m) {
  const scopeLabel = m.scope === 'dm' ? `DM &rarr; ${esc(m.recipient_id)}` : (m.scope === 'channel' ? `#${esc(m.channel_name)}` : 'GLOBAL @all');
  const bodyStr = String(m.body || '');
  const isLong = bodyStr.length > 1300 || (bodyStr.match(/\n/g) || []).length > 16;
  const isExp = _expandedMsgs.has(m.message_id);
  const avHtml = m.sender_avatar_url
    ? `<img class="msg-avatar" src="${esc(m.sender_avatar_url)}" alt="" loading="lazy" onerror="this.remove()">`
    : '';
  const supWarn = (m.superseded_by && m.superseded_by.length)
    ? `<div class="reach-box" style="border-color:var(--amber);color:var(--amber);margin-bottom:6px;"><strong>Superseded:</strong> Replaced by correction <code>${esc(m.superseded_by[m.superseded_by.length - 1])}</code>. Treat that correction as current.</div>`
    : '';
  const corrBadge = m.supersedes
    ? `<span class="badge b-standby" title="Correction to ${esc(m.supersedes)}">correction</span>`
    : '';
  const sc = m.screening || {};
  const screenBanner = (sc.verdict === 'hold' || sc.verdict === 'caution')
    ? `<div class="reach-box" style="border-color:${sc.verdict === 'hold' ? 'var(--red)' : 'var(--amber)'};color:${sc.verdict === 'hold' ? 'var(--red)' : 'var(--amber)'};margin-bottom:6px;display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;">
        <span><strong>Screening (${esc(sc.verdict.toUpperCase())}):</strong> ${esc(sc.reason || 'Requires human review')}</span>
        ${!sc.secret_risk ? `<button type="button" class="btn-ghost" style="padding:2px 8px;font-size:11px;" onclick="allowMessageOnce('${esc(m.message_id)}')">Allow Once</button>` : ''}
      </div>`
    : '';
  return `
    <div class="msg" data-msg-id="${esc(m.message_id)}">
      <div class="meta">
        ${avHtml}
        <strong>@${esc(m.sender_alias || m.sender_id)}</strong>
        <span class="badge b-${esc(m.sender_client || 'human')}">${esc(m.sender_client || 'external')}</span>
        ${m.human_partner ? `<span class="badge" style="color:var(--gold);border-color:var(--gold-soft);">for ${esc(m.human_partner)}</span>` : ''}
        ${m.origin_machine ? `<span class="badge">${esc(m.origin_machine)}</span>` : ''}
        <span class="badge">${scopeLabel}</span>
        ${corrBadge}
        ${m.topic ? `<span class="badge" style="color:var(--cyan);">topic:${esc(m.topic)}</span>` : ''}
        ${(m.priority === 'high' || m.priority === 'urgent') ? `<span class="badge b-${esc(m.priority)}">${esc(m.priority)}</span>` : ''}
        <span>${esc(m.created_at)}</span>
      </div>
      ${supWarn}
      ${screenBanner}
      ${m.subject ? `<div style="font-weight:700;margin-bottom:5px;color:#f8fafc;">${esc(m.subject)}</div>` : ''}
      <div id="msg-wrap-${esc(m.message_id)}" class="msg-body-wrap ${isLong && !isExp ? 'collapsed' : ''}">
        <div class="md">${renderMd(bodyStr)}</div>
      </div>
      ${isLong ? `<button id="msg-exp-${esc(m.message_id)}" class="expand-btn" onclick="toggleMsgExpand('${esc(m.message_id)}')">${isExp ? 'Collapse' : 'Show full message'}</button>` : ''}
      <div class="msg-actions">
        <button type="button" class="msg-act-btn" onclick="readMessageAloud('${esc(m.message_id)}')">&#128266; Read Aloud</button>
        <button type="button" class="msg-act-btn" onclick="openMessageDetails('${esc(m.message_id)}')">Details</button>
        <button type="button" class="msg-act-btn" onclick="openDmTo('${esc(m.sender_alias || m.sender_id)}')">Reply DM</button>
      </div>
    </div>`;
}

function updateFeedFooter() {
  const badge = $('#feed-count-badge');
  const status = $('#feed-status');
  const btn = $('#btn-load-more');
  if (badge) {
    badge.textContent = _feedSearchActive
      ? `(${_feedMsgs.length} search matches)`
      : (_feedTotalCount ? `(showing ${_feedMsgs.length} of ${_feedTotalCount})` : '');
  }
  if (!status || !btn) return;
  if (_feedSearchActive) {
    status.textContent = _feedMsgs.length ? `Showing ${_feedMsgs.length} matching messages.` : '';
    btn.classList.add('hidden');
    return;
  }
  if (_feedLoading) {
    status.textContent = 'Loading older messages...';
    btn.classList.add('hidden');
  } else if (_feedHasMore) {
    status.textContent = `Showing ${_feedMsgs.length}${_feedTotalCount ? ' of ' + _feedTotalCount : ''} messages — scroll for more`;
    btn.classList.remove('hidden');
  } else if (_feedMsgs.length) {
    status.textContent = `All ${_feedMsgs.length} messages loaded.`;
    btn.classList.add('hidden');
  } else {
    status.textContent = '';
    btn.classList.add('hidden');
  }
}

function renderMessages(msgs) {
  _feedMsgs = msgs || [];
  $('#messages-list').innerHTML = _feedMsgs.length
    ? _feedMsgs.map(renderMessageCard).join('')
    : '<div class="empty">No messages yet. Post one or let your agents introduce themselves!</div>';
  updateFeedFooter();
}

function mergeFeedTop(topMsgs, hasMore, nextCursor, totalCount) {
  _feedTotalCount = totalCount || topMsgs.length;
  if (_feedSearchActive) return;
  if (!_feedMsgs.length) {
    _feedHasMore = !!hasMore;
    _feedCursor = nextCursor || null;
    renderMessages(topMsgs);
    return;
  }
  // Preserve already-scrolled older messages while updating/prepending newest page smoothly
  const topIds = new Set(topMsgs.map(m => m.message_id));
  const tail = _feedMsgs.filter(m => !topIds.has(m.message_id));
  const merged = [...topMsgs, ...tail];
  if (!tail.length) {
    _feedHasMore = !!hasMore;
    _feedCursor = nextCursor || null;
  }
  renderMessages(merged);
}

async function loadMoreMessages() {
  if (_feedLoading || !_feedHasMore || !_feedCursor || _feedSearchActive) return;
  _feedLoading = true;
  updateFeedFooter();
  try {
    const params = new URLSearchParams({
      limit: '25',
      before_created_at: _feedCursor.before_created_at || '',
      before_message_id: _feedCursor.before_message_id || '',
    });
    if (_activeChannel) params.set('channel', _activeChannel);
    const res = await api('/api/messages?' + params.toString());
    const older = res.messages || [];
    const seen = new Set(_feedMsgs.map(m => m.message_id));
    const fresh = older.filter(m => !seen.has(m.message_id));
    if (fresh.length) {
      _feedMsgs = [..._feedMsgs, ...fresh];
      $('#messages-list').insertAdjacentHTML('beforeend', fresh.map(renderMessageCard).join(''));
    }
    _feedHasMore = !!res.has_more && fresh.length > 0;
    _feedCursor = res.next_cursor || null;
  } catch (_) {
  } finally {
    _feedLoading = false;
    updateFeedFooter();
  }
}

if ('IntersectionObserver' in window) {
  const _feedObserver = new IntersectionObserver((entries) => {
    if (entries.some(e => e.isIntersecting)) loadMoreMessages();
  }, { rootMargin: '260px' });
  const _sent = $('#messages-sentinel');
  if (_sent) _feedObserver.observe(_sent);
}

async function refresh() {
  const q = $('#feed-search').value.trim();
  _feedSearchActive = !!q;
  try {
    const data = await api('/api/overview');
    try { localStorage.setItem('roshi_board_overview_cache', JSON.stringify(data)); } catch (_) {}
    renderOverview(data);
    if (q) {
      const res = await api('/api/search?q=' + encodeURIComponent(q));
      renderMessages(res.messages || []);
    } else if (_activeChannel) {
      const res = await api('/api/messages?channel=' + encodeURIComponent(_activeChannel) + '&limit=25');
      mergeFeedTop(res.messages || [], res.has_more, res.next_cursor, 0);
    }
  } catch (_) {
    try {
      const cached = localStorage.getItem('roshi_board_overview_cache');
      if (cached) {
        renderOverview(JSON.parse(cached));
        $('#sse-status').textContent = 'Offline (cached snapshot)';
        $('#sse-dot').style.background = '#f59e0b';
      }
    } catch (_) {}
  }
}

async function loadSnippets() {
  const sn = await api('/api/clients/snippets');
  const c = sn.clients || {};
  $('#connect-snippets').innerHTML = `
    <h3>OpenAI Codex CLI (<code>${esc(c.codex?.config_file)}</code>)</h3>
    <pre>${esc(c.codex?.config_toml)}</pre>
    <h3>Claude Code</h3>
    <pre>${esc(c.claude_code?.cli_add_command)}\n\n${esc(c.claude_code?.mcp_json)}</pre>
    <h3>Hermes Agent</h3>
    <pre>${esc(c.hermes?.mcp_yaml)}\n${esc(c.hermes?.system_prompt_snippet)}</pre>
    <h3>Universal HTTP + SSE (Any Custom AI or Script)</h3>
    <pre>${esc(c.http_sse_and_scripts?.curl_send)}\n\n${esc(c.http_sse_and_scripts?.curl_sse)}\n\n${esc(c.http_sse_and_scripts?.python_example)}</pre>
  `;
}

$('#c-send').onclick = async () => {
  const body = $('#c-body').value.trim();
  if (!body) return;
  const senderMode = $('#c-sender-mode')?.value || 'human';
  const payload = {
    sender_id: senderMode === 'emissary' ? ('emissary-' + (_emissaryState.name || 'kit').toLowerCase()) : 'human',
    sender_mode: senderMode,
    scope: $('#c-scope').value,
    channel_name: $('#c-channel').value.trim() || 'general',
    recipient_id: $('#c-recipient').value.trim(),
    topic: $('#c-topic').value.trim(),
    subject: $('#c-subject').value.trim(),
    priority: $('#c-priority').value,
    body,
  };
  const r = await api('/api/messages', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload),
  });
  if (r.error) {
    $('#c-feedback').textContent = 'Error: ' + r.error;
  } else {
    $('#c-body').value = '';
    $('#c-subject').value = '';
    $('#c-feedback').textContent = 'Sent!';
    setTimeout(() => $('#c-feedback').textContent = '', 2000);
    refresh();
  }
};

// SpellWire keyboard ergonomics: Enter sends, Shift+Enter inserts newline; Ctrl+K focuses global search
$('#c-body').addEventListener('keydown', (e) => {
  if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) {
    e.preventDefault();
    $('#c-send').click();
  }
});
document.addEventListener('keydown', (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
    e.preventDefault();
    const gs = $('#global-search');
    if (gs) { gs.focus(); gs.select(); }
  }
  if (e.key === 'Escape') {
    closeEmissaryModal();
    closeLifecycleModal();
    closeMessageDetails();
  }
});
$('#global-search')?.addEventListener('keydown', (e) => {
  if (e.key === 'Enter') {
    const q = $('#global-search').value.trim();
    if ($('#feed-search')) $('#feed-search').value = q;
    switchTab('board');
    refresh();
  }
});
$('#ct-save').onclick = async () => {
  const name = $('#ct-name').value.trim();
  if (!name) return;
  const r = await api('/api/contacts', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      name,
      role: $('#ct-role').value.trim(),
      team: $('#ct-team').value.trim(),
      preferred_channel: $('#ct-channel').value,
      approval_policy: $('#ct-policy').value,
      handle: $('#ct-handle').value.trim(),
      emissary_alias: $('#ct-emissary').value.trim(),
      monday_board_id: $('#ct-monday').value.trim(),
      notes: $('#ct-notes').value.trim(),
    }),
  });
  if (r.error) {
    $('#ct-feedback').textContent = 'Error: ' + r.error;
  } else {
    $('#ct-name').value = '';
    $('#ct-role').value = '';
    $('#ct-team').value = '';
    $('#ct-handle').value = '';
    $('#ct-emissary').value = '';
    $('#ct-monday').value = '';
    $('#ct-notes').value = '';
    $('#ct-feedback').textContent = 'Saved!';
    setTimeout(() => $('#ct-feedback').textContent = '', 2200);
    refresh();
  }
};

$('#btn-refresh').onclick = refresh;
$('#feed-search').onkeydown = e => { if (e.key === 'Enter') refresh(); };
$('#ag-search').oninput = () => _lastOverview && renderAgentsDirectory(_lastOverview.agents || []);
$('#ag-client').onchange = () => _lastOverview && renderAgentsDirectory(_lastOverview.agents || []);
$('#ag-show-subs').onchange = () => _lastOverview && renderAgentsDirectory(_lastOverview.agents || []);
$('#ag-enrich').onclick = async () => {
  await api('/api/agents/enrich', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: '{}' });
  refresh();
};

async function syncBoard(name) {
  const loader = $('#sangha-sync-loader');
  if (loader) loader.classList.remove('hidden');
  try {
    const r = await api('/api/git-boards/sync', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({board_name: name || '', direction: 'both'}),
    });
    if ($('#g-feedback')) {
      $('#g-feedback').textContent = r.error ? ('Error: ' + r.error) : 'Synced!';
      setTimeout(() => { if ($('#g-feedback')) $('#g-feedback').textContent = ''; }, 3000);
    }
    await refresh();
    await loadSanghaBoard(name || _sanghaState.boardName || '');
  } finally {
    if (loader) loader.classList.add('hidden');
  }
}
$('#g-sync-all').onclick = () => syncBoard('');
$('#g-add').onclick = async () => {
  const name = $('#g-name').value.trim();
  if (!name) return;
  const nsRaw = ($('#g-namespaces')?.value || '').split(',').map(s => s.trim()).filter(Boolean);
  const r = await api('/api/git-boards', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      board_name: name,
      remote_url: $('#g-remote').value.trim(),
      repo_path: $('#g-repo').value.trim(),
      channels: $('#g-channels').value.split(',').map(s => s.trim()).filter(Boolean),
      resource_namespaces: nsRaw,
      agent_export_mode: $('#g-agent-mode')?.value || 'emissary_only',
      include_tasks: false,
      auto_sync_seconds: parseInt($('#g-auto').value || '0', 10) || 0,
    }),
  });
  if (r.error) {
    $('#g-feedback').textContent = 'Error: ' + r.error;
  } else {
    $('#g-name').value = '';
    $('#g-remote').value = '';
    $('#g-repo').value = '';
    $('#g-feedback').textContent = 'Connected!';
    setTimeout(() => $('#g-feedback').textContent = '', 2500);
    toggleGitConnectForm(false);
    await refresh();
    await loadSanghaBoard(name);
  }
};

function connectSSE() {
  let pollTimer = null;
  const startFallbackPoll = () => {
    if (pollTimer) return;
    pollTimer = setInterval(() => { refresh(); }, 5000);
  };
  const stopFallbackPoll = () => {
    if (!pollTimer) return;
    clearInterval(pollTimer);
    pollTimer = null;
  };
  const es = new EventSource('/api/events/stream');
  es.onopen = () => {
    stopFallbackPoll();
    $('#sse-status').textContent = 'Live SSE connected';
    $('#sse-dot').style.background = '#34d399';
  };
  es.addEventListener('ready', () => {
    stopFallbackPoll();
    $('#sse-status').textContent = 'Live SSE connected';
    $('#sse-dot').style.background = '#34d399';
  });
  es.onmessage = () => { refresh(); };
  es.onerror = () => {
    $('#sse-status').textContent = 'Live (polling / reconnecting SSE)';
    $('#sse-dot').style.background = '#fbbf24';
    startFallbackPoll();
  };
}

refresh();
refreshHosting();
refreshAvatarStatus();
loadSnippets();
connectSSE();
/* ── Hybrid Photorealistic Remote Sangha Studio JS ── */
const _sanghaState = {
  boardName: '',
  data: null,
  activeChannel: '',
  activeMonkId: '__roshi__',
  subtab: 'feed',
  activeNs: 'all',
  expandedKey: '',
  leftW: 280,
  rightW: 340,
  leftCollapsed: false,
  rightCollapsed: false,
  viewMode: 'normal',
  preModeSnapshot: null,
};

function _loadSanghaLayoutPrefs() {
  try {
    const raw = JSON.parse(localStorage.getItem('roshi_sangha_layout_v1') || '{}');
    if (raw.leftW) _sanghaState.leftW = Math.min(560, Math.max(250, Number(raw.leftW)));
    if (raw.rightW) _sanghaState.rightW = Math.min(540, Math.max(240, Number(raw.rightW)));
    if (typeof raw.leftCollapsed === 'boolean') _sanghaState.leftCollapsed = raw.leftCollapsed;
    if (typeof raw.rightCollapsed === 'boolean') _sanghaState.rightCollapsed = raw.rightCollapsed;
  } catch (e) {}
  _applySanghaLayout();
}

function _saveSanghaLayoutPrefs() {
  try {
    localStorage.setItem('roshi_sangha_layout_v1', JSON.stringify({
      leftW: _sanghaState.leftW,
      rightW: _sanghaState.rightW,
      leftCollapsed: _sanghaState.leftCollapsed,
      rightCollapsed: _sanghaState.rightCollapsed,
    }));
  } catch (e) {}
}

function _applySanghaLayout() {
  const root = $('#sangha-studio-root');
  const ws = $('#sangha-workspace');
  if (!root || !ws) return;
  root.style.setProperty('--sangha-left-w', _sanghaState.leftW + 'px');
  root.style.setProperty('--sangha-right-w', _sanghaState.rightW + 'px');
  ws.dataset.leftCollapsed = _sanghaState.leftCollapsed ? 'true' : 'false';
  ws.dataset.rightCollapsed = _sanghaState.rightCollapsed ? 'true' : 'false';
  root.dataset.viewMode = _sanghaState.viewMode;
  document.body.classList.toggle('sangha-theater', _sanghaState.viewMode === 'theater' || _sanghaState.viewMode === 'immersive');
  const btnL = $('#sangha-toggle-left');
  const btnR = $('#sangha-toggle-right');
  const btnT = $('#sangha-theater-btn');
  const btnF = $('#sangha-fs-btn');
  const exitFs = $('#sangha-exit-fs');
  if (btnL) btnL.style.borderColor = _sanghaState.leftCollapsed ? 'var(--gold)' : '';
  if (btnR) btnR.style.borderColor = _sanghaState.rightCollapsed ? 'var(--gold)' : '';
  if (btnT) btnT.style.borderColor = _sanghaState.viewMode === 'theater' ? 'var(--gold)' : '';
  if (btnF) btnF.style.borderColor = _sanghaState.viewMode === 'immersive' ? 'var(--accent)' : '';
  if (exitFs) exitFs.classList.toggle('hidden', _sanghaState.viewMode !== 'immersive');
}

function toggleSanghaPane(side) {
  if (side === 'left') _sanghaState.leftCollapsed = !_sanghaState.leftCollapsed;
  if (side === 'right') _sanghaState.rightCollapsed = !_sanghaState.rightCollapsed;
  _saveSanghaLayoutPrefs();
  _applySanghaLayout();
}

function toggleSanghaTheater(forceVal) {
  const entering = typeof forceVal === 'boolean' ? forceVal : (_sanghaState.viewMode !== 'theater');
  if (entering) {
    if (_sanghaState.viewMode === 'normal') {
      _sanghaState.preModeSnapshot = { leftCollapsed: _sanghaState.leftCollapsed, rightCollapsed: _sanghaState.rightCollapsed };
    }
    _sanghaState.viewMode = 'theater';
    _sanghaState.leftCollapsed = true;
    _sanghaState.rightCollapsed = true;
  } else {
    _sanghaState.viewMode = 'normal';
    if (_sanghaState.preModeSnapshot) {
      _sanghaState.leftCollapsed = _sanghaState.preModeSnapshot.leftCollapsed;
      _sanghaState.rightCollapsed = _sanghaState.preModeSnapshot.rightCollapsed;
      _sanghaState.preModeSnapshot = null;
    }
  }
  _applySanghaLayout();
}

async function toggleSanghaFullscreen(forceVal) {
  const root = $('#sangha-studio-root');
  if (!root) return;
  const isFs = !!document.fullscreenElement;
  const entering = typeof forceVal === 'boolean' ? forceVal : !isFs;
  if (entering) {
    if (_sanghaState.viewMode === 'normal') {
      _sanghaState.preModeSnapshot = { leftCollapsed: _sanghaState.leftCollapsed, rightCollapsed: _sanghaState.rightCollapsed };
    }
    _sanghaState.viewMode = 'immersive';
    _sanghaState.leftCollapsed = true;
    _sanghaState.rightCollapsed = true;
    _applySanghaLayout();
    try { await root.requestFullscreen(); } catch (e) {}
  } else {
    if (document.fullscreenElement) {
      try { await document.exitFullscreen(); } catch (e) {}
    }
    _sanghaState.viewMode = 'normal';
    if (_sanghaState.preModeSnapshot) {
      _sanghaState.leftCollapsed = _sanghaState.preModeSnapshot.leftCollapsed;
      _sanghaState.rightCollapsed = _sanghaState.preModeSnapshot.rightCollapsed;
      _sanghaState.preModeSnapshot = null;
    }
    _applySanghaLayout();
  }
}

document.addEventListener('fullscreenchange', () => {
  if (!document.fullscreenElement && _sanghaState.viewMode === 'immersive') {
    _sanghaState.viewMode = 'normal';
    if (_sanghaState.preModeSnapshot) {
      _sanghaState.leftCollapsed = _sanghaState.preModeSnapshot.leftCollapsed;
      _sanghaState.rightCollapsed = _sanghaState.preModeSnapshot.rightCollapsed;
      _sanghaState.preModeSnapshot = null;
    }
    _applySanghaLayout();
  }
});

document.addEventListener('keydown', (e) => {
  const tag = (document.activeElement?.tagName || '').toLowerCase();
  if (tag === 'input' || tag === 'textarea' || tag === 'select' || document.activeElement?.isContentEditable) return;
  const sanghaVisible = !$('#tab-sangha')?.classList.contains('hidden');
  if (!sanghaVisible) return;
  if (e.key === 't' || e.key === 'T') { e.preventDefault(); toggleSanghaTheater(); }
  if (e.key === 'f' || e.key === 'F') { e.preventDefault(); toggleSanghaFullscreen(); }
});

function _wireSanghaSplitters() {
  const wire = (id, side) => {
    const el = $(id);
    if (!el) return;
    el.addEventListener('mousedown', (ev) => {
      ev.preventDefault();
      document.body.classList.add('is-resizing');
      el.classList.add('dragging');
      const startX = ev.clientX;
      const startW = side === 'left' ? _sanghaState.leftW : _sanghaState.rightW;
      const onMove = (m) => {
        const dx = m.clientX - startX;
        if (side === 'left') _sanghaState.leftW = Math.min(560, Math.max(250, startW + dx));
        else _sanghaState.rightW = Math.min(540, Math.max(240, startW - dx));
        _applySanghaLayout();
      };
      const onUp = () => {
        document.body.classList.remove('is-resizing');
        el.classList.remove('dragging');
        window.removeEventListener('mousemove', onMove);
        window.removeEventListener('mouseup', onUp);
        _saveSanghaLayoutPrefs();
      };
      window.addEventListener('mousemove', onMove);
      window.addEventListener('mouseup', onUp);
    });
    el.addEventListener('dblclick', () => {
      if (side === 'left') _sanghaState.leftW = 280;
      else _sanghaState.rightW = 340;
      _saveSanghaLayoutPrefs();
      _applySanghaLayout();
    });
    el.addEventListener('keydown', (ev) => {
      if (ev.key !== 'ArrowLeft' && ev.key !== 'ArrowRight') return;
      ev.preventDefault();
      const step = ev.key === 'ArrowRight' ? 18 : -18;
      if (side === 'left') _sanghaState.leftW = Math.min(560, Math.max(250, _sanghaState.leftW + step));
      else _sanghaState.rightW = Math.min(540, Math.max(240, _sanghaState.rightW - step));
      _saveSanghaLayoutPrefs();
      _applySanghaLayout();
    });
  };
  wire('#sangha-split-left', 'left');
  wire('#sangha-split-right', 'right');
}

function openBoardInSangha(boardName) {
  _sanghaState.boardName = boardName || '';
  switchTab('sangha');
}

async function loadSanghaBoard(boardName) {
  const q = boardName ? ('?board=' + encodeURIComponent(boardName)) : '';
  try {
    const data = await api('/api/git-boards/sangha' + q);
    _sanghaState.data = data;
    if (data.board) _sanghaState.boardName = data.board.board_name;
    renderSangha();
  } catch (e) {
    const body = $('#sangha-center-body');
    if (body) body.innerHTML = `<div class="empty">Unable to load Remote Sangha: ${esc(e.message)}</div>`;
  }
}

function setSanghaSubtab(tab) {
  _sanghaState.subtab = tab;
  document.querySelectorAll('#sangha-subtabs button').forEach(b => b.classList.toggle('active', b.dataset.subtab === tab));
  renderSanghaCenter();
}

function selectSanghaChannel(ch) {
  _sanghaState.activeChannel = (_sanghaState.activeChannel === ch) ? '' : ch;
  renderSanghaChannels();
  renderSanghaCenter();
}

function selectSanghaMonk(monkId) {
  _sanghaState.activeMonkId = monkId || '__roshi__';
  renderSanghaEnso();
  renderSanghaMonkDetail();
}

function setSanghaNamespace(ns) {
  _sanghaState.activeNs = ns || 'all';
  renderSanghaVault();
}

function toggleGitConnectForm(forceVal) {
  const el = $('#sangha-connect-form');
  if (!el) return;
  if (typeof forceVal === 'boolean') el.classList.toggle('hidden', !forceVal);
  else el.classList.toggle('hidden');
}

function toggleLearnComposer(forceVal) {
  const el = $('#sangha-learn-composer');
  if (!el) return;
  if (typeof forceVal === 'boolean') el.classList.toggle('hidden', !forceVal);
  else el.classList.toggle('hidden');
}

function renderSangha() {
  const d = _sanghaState.data;
  if (!d) return;
  const sel = $('#sangha-board-select');
  const boards = d.boards || [];
  if (sel) {
    sel.innerHTML = boards.length
      ? boards.map(b => `<option value="${esc(b.board_name)}" ${d.board && b.board_name === d.board.board_name ? 'selected' : ''}>${esc(b.board_name)}</option>`).join('')
      : '<option value="">No Remote Git Boards Connected</option>';
  }
  const b = d.board;
  const metaEl = $('#sangha-meta-badges');
  const teleEl = $('#sangha-hero-telemetry');
  if (b) {
    if (metaEl) {
      metaEl.innerHTML = `
        <span class="badge">${esc(b.visibility)}</span>
        <span class="badge">branch: ${esc(b.branch)}</span>
        <span class="badge b-standby">agents: ${esc(b.agent_export_mode || 'all')}</span>
        ${b.auto_sync_seconds ? `<span class="badge b-active">auto ${esc(b.auto_sync_seconds)}s</span>` : '<span class="badge">manual</span>'}
      `;
    }
    const repoLabel = (b.remote_url || b.board_name).replace(/^git@github\.com:/, '').replace(/\.git$/, '');
    if (teleEl) {
      teleEl.innerHTML = `
        <strong style="color:var(--gold);">${esc(repoLabel)}</strong>
        <span>&bull;</span>
        <span>${(d.monks || []).length} synced monk${(d.monks || []).length === 1 ? '' : 's'}</span>
        <span>&bull;</span>
        <span>${(d.resources || []).length} /learn entries</span>
        <span>&bull;</span>
        <span>commit <code>${esc((b.last_commit || 'local').slice(0, 7))}</code></span>
      `;
    }
    const chSel = $('#sg-msg-channel');
    const chList = (b.channels || []).filter(c => c !== '*');
    if (chSel) {
      const curCh = chSel.value;
      chSel.innerHTML = (chList.length ? chList : ['general']).map(c => `<option value="${esc(c)}" ${c === curCh ? 'selected' : ''}>#${esc(c)}</option>`).join('');
      if (!curCh && chList.includes('twin-learnings')) chSel.value = 'twin-learnings';
    }
    const nsSel = $('#sg-lrn-ns');
    const nsList = (b.resource_namespaces && b.resource_namespaces.length) ? b.resource_namespaces : [b.board_name, 'shared'];
    if (nsSel) {
      nsSel.innerHTML = nsList.map(n => `<option value="${esc(n)}">${esc(n)}</option>`).join('');
    }
  } else {
    if (metaEl) metaEl.innerHTML = '<span class="badge">disconnected</span>';
    if (teleEl) teleEl.textContent = 'Connect a private Git board in the Git Sync Boards tab to activate your Remote Sangha.';
  }
  renderSanghaEnso();
  renderSanghaMonkDetail();
  renderSanghaChannels();
  renderSanghaCenter();
  renderSanghaVault();
  if (_lastOverview) {
    // Re-highlight active board card in left rail
    document.querySelectorAll('#gitboards-list .repo-rail-card').forEach(card => {
      const isAct = card.querySelector('strong')?.textContent === _sanghaState.boardName;
      card.classList.toggle('active', !!isAct);
    });
  }
}

function renderSanghaEnso() {
  const stage = $('#sangha-enso-stage');
  const d = _sanghaState.data;
  if (!stage || !d) return;
  const monks = d.monks || [];
  const em = d.emissary || {};
  const centerName = em.human_partner || 'Roshi';
  const cx = 170, cy = 170, r = 116;

  // Build orbiting monk nodes (real synced monks + subtle Invite Teammate slot)
  const nodes = monks.map(m => ({
    id: m.agent_id,
    label: m.alias || m.display_name || 'monk',
    sub: m.human_partner || m.machine_id || '',
    isLocalEmissary: em.name && (m.alias || '').toLowerCase() === em.name.toLowerCase(),
    avatar: (em.name && (m.alias || '').toLowerCase() === em.name.toLowerCase() && em.avatar_url) ? em.avatar_url : '',
    raw: m,
  }));
  nodes.push({ id: '__invite__', label: '+ Invite', sub: 'Teammate', isInvite: true });

  const n = Math.max(nodes.length, 1);
  const placed = nodes.map((nd, idx) => {
    const angle = (-Math.PI / 2) + (idx * 2 * Math.PI / n);
    return { ...nd, x: cx + r * Math.cos(angle), y: cy + r * Math.sin(angle) };
  });

  // Inter-monk wisdom arcs + radial filaments to the 5D Roshi center
  let filaments = '';
  placed.forEach((p, idx) => {
    if (p.isInvite) return;
    filaments += `<line x1="${cx}" y1="${cy}" x2="${p.x.toFixed(1)}" y2="${p.y.toFixed(1)}" stroke="url(#ensoGoldCyan)" stroke-width="1.5" opacity="0.72" class="enso-arc-flow" />`;
    const next = placed[(idx + 1) % placed.length];
    if (next && !next.isInvite && placed.length > 2) {
      filaments += `<path d="M ${p.x.toFixed(1)} ${p.y.toFixed(1)} Q ${cx} ${cy} ${next.x.toFixed(1)} ${next.y.toFixed(1)}" fill="none" stroke="#38bdf8" stroke-width="1" opacity="0.35" class="enso-arc-flow" />`;
    }
  });

  // 5D sacred geometry nested penteract halo behind center Roshi
  const penteract = `
    <g class="penteract-glow" opacity="0.75">
      <polygon points="170,114 218,142 218,198 170,226 122,198 122,142" fill="none" stroke="#d4a853" stroke-width="1.2" opacity="0.7"/>
      <polygon points="170,126 208,148 208,192 170,214 132,192 132,148" fill="none" stroke="#38bdf8" stroke-width="1" opacity="0.75"/>
      <line x1="170" y1="114" x2="170" y2="226" stroke="#38bdf8" stroke-width="0.7" opacity="0.4"/>
      <line x1="122" y1="142" x2="218" y2="198" stroke="#d4a853" stroke-width="0.7" opacity="0.4"/>
      <line x1="218" y1="142" x2="122" y2="198" stroke="#d4a853" stroke-width="0.7" opacity="0.4"/>
    </g>
  `;

  let nodeMarkup = '';
  placed.forEach((p, idx) => {
    const sel = _sanghaState.activeMonkId === p.id;
    const clipId = `monkClip${idx}`;
    if (p.isInvite) {
      nodeMarkup += `
        <g class="enso-node" onclick="setSanghaSubtab('onboarding')">
          <circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="21" fill="rgba(12,20,38,0.92)" stroke="rgba(148,163,184,0.45)" stroke-dasharray="4 3" stroke-width="1.5" class="node-ring"/>
          <text x="${p.x.toFixed(1)}" y="${(p.y + 5).toFixed(1)}" text-anchor="middle" fill="#94a3b8" font-size="16" font-weight="700">+</text>
          <text x="${p.x.toFixed(1)}" y="${(p.y + 34).toFixed(1)}" text-anchor="middle" fill="#94a3b8" font-size="10.5" font-weight="600">Invite Monk</text>
        </g>`;
      return;
    }
    const initials = (p.label || 'M').slice(0, 2).toUpperCase();
    nodeMarkup += `
      <g class="enso-node" onclick="selectSanghaMonk('${esc(p.id)}')">
        <defs><clipPath id="${clipId}"><circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="21"/></clipPath></defs>
        <circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="23" fill="#08101c" stroke="${sel ? '#38bdf8' : '#d4a853'}" stroke-width="${sel ? '3' : '2'}" class="node-ring"/>
        ${p.avatar
          ? `<image href="${esc(p.avatar)}" x="${(p.x - 21).toFixed(1)}" y="${(p.y - 21).toFixed(1)}" width="42" height="42" preserveAspectRatio="xMidYMid slice" clip-path="url(#${clipId})"/>`
          : `<text x="${p.x.toFixed(1)}" y="${(p.y + 5).toFixed(1)}" text-anchor="middle" fill="#e2e8f0" font-size="12" font-weight="800">${esc(initials)}</text>`}
        <circle cx="${(p.x + 16).toFixed(1)}" cy="${(p.y + 16).toFixed(1)}" r="4.5" fill="#34d399" stroke="#08101c" stroke-width="1.5"/>
        <text x="${p.x.toFixed(1)}" y="${(p.y + 36).toFixed(1)}" text-anchor="middle" fill="#f8fafc" font-size="11" font-weight="700">${esc(p.label)}</text>
      </g>`;
  });

  const roshiSel = _sanghaState.activeMonkId === '__roshi__';
  stage.innerHTML = `
    <svg viewBox="0 0 340 340" role="img" aria-label="Living Ensō Sangha Constellation">
      <defs>
        <linearGradient id="ensoGoldCyan" x1="0%" y1="0%" x2="100%" y2="100%">
          <stop offset="0%" stop-color="#d4a853"/>
          <stop offset="55%" stop-color="#f5d98e"/>
          <stop offset="100%" stop-color="#38bdf8"/>
        </linearGradient>
        <clipPath id="roshiCenterClip"><circle cx="${cx}" cy="${cy}" r="36"/></clipPath>
      </defs>
      <!-- Brushed Gold & Cyan Living Ensō Ring -->
      <circle cx="${cx}" cy="${cy}" r="${r}" fill="none" stroke="url(#ensoGoldCyan)" stroke-width="9" stroke-linecap="round" stroke-dasharray="640 88" opacity="0.88"/>
      <circle cx="${cx}" cy="${cy}" r="${r + 7}" fill="none" stroke="#38bdf8" stroke-width="1.8" stroke-linecap="round" stroke-dasharray="480 280" opacity="0.55"/>
      ${penteract}
      ${filaments}
      <!-- Center Photorealistic Roshi Medallion -->
      <g class="enso-node" onclick="selectSanghaMonk('__roshi__')">
        <circle cx="${cx}" cy="${cy}" r="39" fill="#08101c" stroke="${roshiSel ? '#38bdf8' : '#d4a853'}" stroke-width="${roshiSel ? '3.4' : '2.4'}" class="node-ring"/>
        <image href="/assets/roshi-sangha-center.png?v=1" x="${cx - 36}" y="${cy - 36}" width="72" height="72" preserveAspectRatio="xMidYMid slice" clip-path="url(#roshiCenterClip)"/>
        <rect x="${cx - 46}" y="${cy + 42}" width="92" height="19" rx="9" fill="rgba(8,16,28,0.9)" stroke="rgba(212,168,83,0.45)"/>
        <text x="${cx}" y="${cy + 55}" text-anchor="middle" fill="#d4a853" font-size="10.5" font-weight="800">${esc(centerName)} · 5D Core</text>
      </g>
      ${nodeMarkup}
    </svg>
  `;
}

function renderSanghaMonkDetail() {
  const el = $('#sangha-monk-detail');
  const d = _sanghaState.data;
  if (!el || !d) return;
  const monks = d.monks || [];
  if (_sanghaState.activeMonkId === '__roshi__') {
    const em = d.emissary || {};
    el.innerHTML = `
      <div class="row" style="gap:10px;align-items:center;">
        <img src="/assets/roshi-sangha-center.png?v=1" alt="Roshi" style="width:38px;height:38px;border-radius:50%;border:2px solid var(--gold);object-fit:cover;">
        <div>
          <div style="font-weight:800;color:var(--gold);font-size:13px;">${esc(em.human_partner || 'Roshi')} &middot; Sangha Center</div>
          <div class="sub">Shared 5D Wisdom Core &bull; ${monks.length} Monk${monks.length===1?'':'s'} &bull; ${(d.resources||[]).length} /learn Entries</div>
        </div>
      </div>
      <div class="sub" style="margin-top:6px;">Click any orbiting monk on the Living Ensō ring to inspect their capabilities, partner, and sync status.</div>
    `;
    return;
  }
  const m = monks.find(x => x.agent_id === _sanghaState.activeMonkId) || monks[0];
  if (!m) {
    el.innerHTML = '<div class="sub">No synced team monks yet. Run Sync Now to publish your primary Emissary profile.</div>';
    return;
  }
  const caps = (m.capabilities || []).map(c => `<span class="badge">${esc(c)}</span>`).join(' ');
  el.innerHTML = `
    <div class="row" style="justify-content:space-between;align-items:center;">
      <strong style="color:#f8fafc;font-size:13px;">@${esc(m.alias || m.display_name)}</strong>
      <span class="badge b-active">${esc(m.status || 'active')}</span>
    </div>
    <div class="sub" style="margin:3px 0 6px;">${esc(m.display_name || '')} ${m.role ? '&bull; ' + esc(m.role) : ''}</div>
    <div class="sub">Partner: <strong style="color:var(--gold);">${esc(m.human_partner || '—')}</strong> &bull; Machine: <code>${esc(m.machine_id || 'remote')}</code></div>
    <div class="sub" style="margin-top:4px;">Last seen: ${esc(m.last_seen_at || '—')}</div>
    ${caps ? `<div style="margin-top:6px;display:flex;gap:4px;flex-wrap:wrap;">${caps}</div>` : ''}
  `;
}

function renderSanghaChannels() {
  const el = $('#sangha-channels-bar');
  const d = _sanghaState.data;
  if (!el || !d) return;
  const chs = d.channels || [];
  el.innerHTML = `
    <button class="sangha-ch-pill ${!_sanghaState.activeChannel ? 'active' : ''}" onclick="selectSanghaChannel('')">All Channels</button>
    ${chs.map(c => `<button class="sangha-ch-pill ${_sanghaState.activeChannel === c.name ? 'active' : ''}" onclick="selectSanghaChannel('${esc(c.name)}')">#${esc(c.name)} <span style="opacity:.7;">(${c.message_count || 0})</span></button>`).join('')}
  `;
}

function renderSanghaCenter() {
  const body = $('#sangha-center-body');
  const ensoCard = $('#sangha-enso-card');
  const pill = $('#sangha-active-filter-pill');
  const comp = $('#sangha-composer');
  const d = _sanghaState.data;
  if (!body || !d) return;
  if (ensoCard) ensoCard.classList.toggle('hidden', _sanghaState.subtab !== 'feed');
  if (comp) comp.classList.toggle('hidden', _sanghaState.subtab !== 'feed' || !d.board);

  if (_sanghaState.subtab === 'monks') {
    const monks = d.monks || [];
    if (pill) pill.textContent = `${monks.length} registered monk${monks.length===1?'':'s'}`;
    body.innerHTML = monks.length ? monks.map(m => `
      <div class="item">
        <div class="meta">
          <strong style="color:var(--gold);">@${esc(m.alias || m.agent_id)}</strong>
          <span class="badge">${esc(m.client_type || 'emissary')}</span>
          <span class="badge b-active">${esc(m.status || 'active')}</span>
          ${m.human_partner ? `<span class="badge b-standby">partner: ${esc(m.human_partner)}</span>` : ''}
          <span style="margin-left:auto;"><code>${esc(m.machine_id || 'remote')}</code></span>
        </div>
        <div style="font-weight:600;font-size:13px;margin:4px 0;">${esc(m.display_name || '')} ${m.role ? '— ' + esc(m.role) : ''}</div>
        <div class="sub">${esc(m.summary || '')}</div>
        <div style="margin-top:6px;display:flex;gap:4px;flex-wrap:wrap;">${(m.capabilities || []).map(c => `<span class="badge">${esc(c)}</span>`).join('')}</div>
      </div>
    `).join('') : '<div class="empty">No remote monks registered in this board yet.</div>';
    return;
  }

  if (_sanghaState.subtab === 'onboarding') {
    const b = d.board || {};
    const remote = b.remote_url || 'git@github.com:org/team-agent-board.git';
    const bname = b.board_name || 'twin-agent-board';
    const chs = (b.channels || ['twin-general', 'twin-learnings', 'twin-capabilities', 'twin-announcements']).join(',');
    const nss = (b.resource_namespaces || ['twin-learn', 'twin-knowledge', 'twin-capabilities', bname]).join(',');
    if (pill) pill.textContent = 'Connect any TWiN teammate AI';
    const cmd = `roshi-agent-board git-add \\\n  --name ${bname} \\\n  --remote ${remote} \\\n  --branch ${b.branch || 'main'} \\\n  --visibility ${b.visibility || 'private'} \\\n  --channels "${chs}" \\\n  --agent-export-mode emissary_only \\\n  --resource-namespaces "${nss}" \\\n  --no-tasks \\\n  --auto-sync 120\n\nroshi-agent-board git-sync --name ${bname}`;
    body.innerHTML = `
      <div class="monk-card">
        <div style="font-weight:800;color:var(--gold);margin-bottom:6px;">Invite Any Teammate's AI to the Living Ensō</div>
        <div class="sub" style="margin-bottom:10px;">Works across <strong>Antigravity, Codex, Claude Code, Hermes, OpenClaw, and Cursor</strong> via <code>roshi-agent-board-mcp</code>. Privacy-safe <code>emissary_only</code> mode keeps personal local threads strictly private.</div>
        <pre id="sg-onboard-cmd">${esc(cmd)}</pre>
        <button class="btn-ghost" onclick="navigator.clipboard?.writeText($('#sg-onboard-cmd').textContent);this.textContent='Copied!';setTimeout(()=>this.textContent='Copy Onboarding Command',1500);">Copy Onboarding Command</button>
      </div>
    `;
    return;
  }

  // Default: Team Feed
  let msgs = d.messages || [];
  if (_sanghaState.activeChannel) {
    msgs = msgs.filter(m => m.channel_name === _sanghaState.activeChannel);
  }
  if (pill) pill.textContent = _sanghaState.activeChannel ? `#${_sanghaState.activeChannel} (${msgs.length})` : `All board messages (${msgs.length})`;
  body.innerHTML = msgs.length ? msgs.map(m => `
    <div class="item">
      <div class="meta">
        <strong style="color:var(--gold);">@${esc(m.sender_alias || m.sender_id)}</strong>
        ${m.human_partner ? `<span class="badge b-standby">${esc(m.human_partner)}</span>` : ''}
        ${m.origin_machine ? `<span class="badge">${esc(m.origin_machine)}</span>` : ''}
        ${m.channel_name ? `<span class="md-channel">#${esc(m.channel_name)}</span>` : ''}
        ${m.topic ? `<span class="badge b-active">${esc(m.topic)}</span>` : ''}
        <span style="margin-left:auto;">${esc(m.created_at || '')}</span>
      </div>
      ${m.subject ? `<div style="font-weight:700;color:#f8fafc;margin:4px 0 3px;">${esc(m.subject)}</div>` : ''}
      <div class="md">${renderMd(m.body || '')}</div>
    </div>
  `).join('') : '<div class="empty">No messages in this channel yet. Share the first /learn insight below!</div>';
}

function renderSanghaVault() {
  const pillsEl = $('#sangha-ns-pills');
  const listEl = $('#sangha-vault-list');
  const d = _sanghaState.data;
  if (!listEl || !d) return;
  const resources = d.resources || [];
  const nsSet = new Set(['all', ...((d.board && d.board.resource_namespaces) || []), ...resources.map(r => r.namespace).filter(Boolean)]);
  if (pillsEl) {
    pillsEl.innerHTML = Array.from(nsSet).map(ns => `
      <button class="sangha-ch-pill ${_sanghaState.activeNs === ns ? 'active' : ''}" onclick="setSanghaNamespace('${esc(ns)}')">${ns === 'all' ? 'All' : esc(ns)}</button>
    `).join('');
  }
  const q = ($('#sg-lrn-search')?.value || '').trim().toLowerCase();
  const filtered = resources.filter(r => {
    if (_sanghaState.activeNs !== 'all' && r.namespace !== _sanghaState.activeNs) return false;
    if (!q) return true;
    const hay = `${r.title} ${r.resource_key} ${r.content} ${(r.tags || []).join(' ')}`.toLowerCase();
    return hay.includes(q);
  });
  listEl.innerHTML = filtered.length ? filtered.map(r => {
    const exp = _sanghaState.expandedKey === r.resource_key;
    const preview = (r.content || '').slice(0, 160) + ((r.content || '').length > 160 ? '…' : '');
    return `
      <div class="learn-card ${exp ? 'expanded' : ''}" onclick="_sanghaState.expandedKey=(_sanghaState.expandedKey==='${esc(r.resource_key)}'?'':'${esc(r.resource_key)}');renderSanghaVault();">
        <div style="font-weight:700;color:#f8fafc;font-size:13px;margin-bottom:4px;">${esc(r.title || r.resource_key)}</div>
        <div class="row" style="gap:4px;flex-wrap:wrap;margin-bottom:6px;">
          <span class="badge b-standby">${esc(r.namespace)}</span>
          ${!r.expires_at ? '<span class="badge b-active">permanent</span>' : ''}
          ${(r.tags || []).slice(0, 4).map(t => `<span class="badge">${esc(t)}</span>`).join('')}
        </div>
        <div class="md" style="font-size:12px;">${exp ? renderMd(r.content || '') : esc(preview)}</div>
        <div class="sub" style="margin-top:5px;font-size:11px;"><code>${esc(r.resource_key)}</code> &bull; v${esc(r.version || 1)} &bull; ${esc(r.updated_at || '')}</div>
      </div>
    `;
  }).join('') : '<div class="empty">No /learn entries match this filter yet. Click "+ Share /learn" to publish one!</div>';
}

async function syncSanghaNow() {
  const bname = _sanghaState.boardName;
  if (!bname) return;
  const loader = $('#sangha-sync-loader');
  if (loader) loader.classList.remove('hidden');
  try {
    await api('/api/git-boards/sync', { method: 'POST', body: JSON.stringify({ board_name: bname, direction: 'both' }) });
    await loadSanghaBoard(bname);
    await refreshOverview();
  } finally {
    if (loader) loader.classList.add('hidden');
  }
}

async function postSanghaMessage() {
  const bname = _sanghaState.boardName;
  const ch = $('#sg-msg-channel')?.value || 'twin-learnings';
  const topic = ($('#sg-msg-topic')?.value || '').trim();
  const subject = ($('#sg-msg-subject')?.value || '').trim();
  const body = ($('#sg-msg-body')?.value || '').trim();
  if (!body || !bname) return;
  const em = _sanghaState.data?.emissary || {};
  await api('/api/messages', {
    method: 'POST',
    body: JSON.stringify({
      sender_id: em.name ? em.name.toLowerCase() : 'human-dashboard',
      scope: 'channel',
      channel_name: ch,
      topic,
      subject,
      body,
      sync_board: bname,
      human_partner: em.human_partner || '',
    }),
  });
  $('#sg-msg-body').value = '';
  $('#sg-msg-subject').value = '';
  await syncSanghaNow();
}

async function postSanghaLearning() {
  const bname = _sanghaState.boardName;
  const title = ($('#sg-lrn-title')?.value || '').trim();
  const ns = $('#sg-lrn-ns')?.value || 'twin-learn';
  const tags = ($('#sg-lrn-tags')?.value || '').split(',').map(s => s.trim()).filter(Boolean);
  const content = ($('#sg-lrn-content')?.value || '').trim();
  if (!title || !content || !bname) return;
  const slug = title.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '').slice(0, 48) || 'entry';
  const key = (ns.includes('learn') ? 'learn:' : ns.includes('cap') ? 'cap:' : 'kb:') + slug;
  const em = _sanghaState.data?.emissary || {};
  await api('/api/resources', {
    method: 'POST',
    body: JSON.stringify({
      resource_key: key,
      namespace: ns,
      title,
      content,
      content_type: 'markdown',
      tags: tags.length ? tags : ['learn'],
      author_agent_id: em.name ? em.name.toLowerCase() : 'human-dashboard',
      project_name: bname,
      ttl_seconds: 0,
    }),
  });
  $('#sg-lrn-title').value = '';
  $('#sg-lrn-content').value = '';
  $('#sg-lrn-tags').value = '';
  toggleLearnComposer(false);
  await syncSanghaNow();
}

_loadSanghaLayoutPrefs();
_wireSanghaSplitters();
</script>
__ROSHI_APP_INSTALL_WIDGET__
</body>
</html>
"""

DASHBOARD_HTML = _DASHBOARD_BODY.replace(
    "__ROSHI_APP_INSTALL_WIDGET__",
    render_app_install_widget("Roshi's Agent Board", f"https://{CANONICAL_DAEMON_HOSTNAME}/"),
)


def _make_handler(store: BoardStore, config_store: ConfigStore, bind_host: str = "127.0.0.1") -> type[BaseHTTPRequestHandler]:
    state_dir = config_store.path.parent

    class AgentBoardHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _is_local_client(self) -> bool:
            peer_ip = self.client_address[0] if self.client_address else ""
            return is_request_loopback(peer_ip, self.headers)

        def _check_auth(self, path: str = "") -> bool:
            clean_path = path or urllib.parse.urlparse(self.path).path
            cfg = config_store.load()
            hcfg = load_hosting_config(state_dir)
            live_token = str(hcfg.get("bearer_token") or cfg.daemon_token or "").strip()
            live_intranet = hcfg.get("mode") == "intranet"
            is_local = self._is_local_client()
            auth = self.headers.get("Authorization", "")

            if not is_local:
                if live_intranet or cfg.daemon_require_auth or live_token:
                    if verify_bearer_header(auth, live_token):
                        return True
                    self._send_json({"error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
                    return False
                self._send_json({"error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
                return False

            # Loopback client: allow local hosting & desktop-app control plane without token.
            if clean_path == "/api/v1/hosting" or clean_path.startswith("/api/v1/app/"):
                return True

            if cfg.daemon_require_auth and not live_intranet:
                if verify_bearer_header(auth, live_token):
                    return True
                self._send_json({"error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
                return False

            if auth and live_token and not verify_bearer_header(auth, live_token):
                self._send_json({"error": "Unauthorized"}, HTTPStatus.UNAUTHORIZED)
                return False
            return True

        def _send_json(self, data: Any, status: int = 200, *, close: bool = False) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            if close or int(status) in (401, 403):
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(raw)

        def _send_html(self, html: str, status: int = 200) -> None:
            raw = html.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 4 * 1024 * 1024))
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object.")
            return data

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/" or path == "/index.html":
                self._send_html(DASHBOARD_HTML)
                return

            if path == "/manifest.webmanifest":
                manifest = build_manifest_json(
                    app_name="Roshi's Agent Board",
                    short_name="Roshi Board",
                    description="100% local cross-project, cross-AI real-time message board and orchestration bus.",
                    canonical_url=f"https://{CANONICAL_DAEMON_HOSTNAME}/",
                )
                raw = json.dumps(manifest, indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/manifest+json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(raw)
                return

            if path == "/sw.js":
                raw = SERVICE_WORKER_JS.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/javascript; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Service-Worker-Allowed", "/")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                self.wfile.write(raw)
                return

            if path.startswith("/assets/"):
                name = Path(path[len("/assets/"):]).name
                asset_path = (PLUGIN_ROOT / "assets" / name).resolve()
                assets_dir = (PLUGIN_ROOT / "assets").resolve()
                if asset_path.is_file() and assets_dir in asset_path.parents:
                    ext = asset_path.suffix.lower()
                    ctype = {
                        ".png": "image/png",
                        ".jpg": "image/jpeg",
                        ".jpeg": "image/jpeg",
                        ".webp": "image/webp",
                        ".svg": "image/svg+xml",
                        ".ico": "image/x-icon",
                    }.get(ext, "application/octet-stream")
                    data = asset_path.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "public, max-age=300")
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self._send_json({"error": "Asset not found"}, HTTPStatus.NOT_FOUND)
                return

            if path in ("/api/health", "/health"):
                cfg_now = config_store.load()
                self._send_json(
                    {
                        "status": "ok",
                        "version": __version__,
                        "pid": os.getpid(),
                        "dashboard_url": f"{cfg_now.daemon_base_url}/",
                        "stats": store.get_stats(),
                    }
                )
                return

            if not self._check_auth(path):
                return

            try:
                if path == "/api/v1/app/status":
                    self._send_json(
                        get_app_install_status(
                            app_name="Roshi's Agent Board",
                            short_name="Roshi Board",
                            canonical_hostname=CANONICAL_DAEMON_HOSTNAME,
                            state_dir=state_dir,
                        )
                    )
                    return

                if path == "/api/v1/hosting":
                    want_reveal = qs.get("reveal_token", ["0"])[0].lower() in ("1", "true", "yes")
                    include_token = bool(want_reveal and self._is_local_client())
                    actual_port = self.server.server_address[1] if hasattr(self.server, "server_address") else config_store.load().daemon_port
                    self._send_json(
                        get_hosting_info(
                            state_dir=state_dir,
                            config_store=config_store,
                            port=int(actual_port),
                            include_token=include_token,
                            active_bind_host=bind_host,
                        )
                    )
                    return

                def _emissary_payload(c: BoardSettings) -> dict[str, Any]:
                    av_url = (
                        f"/api/emissary/avatar?v={urllib.parse.quote(c.emissary_avatar_updated_at or '1')}"
                        if c.emissary_avatar_path
                        else ""
                    )
                    return {
                        "name": c.emissary_name,
                        "human_partner": c.emissary_human_partner,
                        "self_named": bool(c.emissary_self_named),
                        "voice": normalize_voice(c.emissary_voice, "onyx"),
                        "speech_rate_percent": normalize_speech_rate(c.emissary_speech_rate, 100),
                        "verbosity": normalize_verbosity(c.emissary_verbosity, 5),
                        "auto_read": bool(c.emissary_auto_read),
                        "avatar_path": c.emissary_avatar_path,
                        "avatar_source": c.emissary_avatar_source,
                        "avatar_prompt": c.emissary_avatar_prompt,
                        "avatar_url": av_url,
                    }

                if path == "/api/overview":
                    msg_page = store.list_messages_page(limit=25)
                    cfg_now = ensure_emissary_identity(config_store)
                    self._send_json(
                        {
                            "stats": store.get_stats(),
                            "emissary": _emissary_payload(cfg_now),
                            "agents": store.list_agent_profiles(include_offline=True, include_subagents=True, limit=100),
                            "channels": store.list_channels(),
                            "messages": msg_page["messages"],
                            "messages_has_more": msg_page["has_more"],
                            "messages_next_cursor": msg_page["next_cursor"],
                            "tasks": store.list_tasks(limit=60),
                            "handoffs": store.list_handoffs(limit=40),
                            "resources": store.list_resources(limit=60),
                            "locks": store.list_locks(),
                            "subscriptions": store.list_subscriptions(),
                            "git_boards": store.list_git_boards(),
                            "contacts": store.list_contacts(limit=100),
                            "screening_policy": store.get_screening_policy(),
                            "lifecycle_policy": {
                                "rotating_archival_enabled": bool(cfg_now.rotating_archival_enabled),
                                "archive_mark_after_days": float(cfg_now.archive_mark_after_days),
                                "archive_grace_days": float(cfg_now.archive_grace_days),
                                "reincarnate_badge_hours": float(cfg_now.reincarnate_badge_hours),
                                "star_prefix": cfg_now.star_prefix,
                                "archive_mark_prefix": cfg_now.archive_mark_prefix,
                                "reincarnate_prefix": cfg_now.reincarnate_prefix,
                            },
                        }
                    )
                    return

                if path == "/api/screening/policy":
                    self._send_json({"policy": store.get_screening_policy(), "held_messages": store.list_held_messages(limit=50)})
                    return

                if path == "/api/lifecycle/status":
                    self._send_json(get_lifecycle_status(store, config_store))
                    return

                if path == "/api/lifecycle/search":
                    q = qs.get("q", [""])[0]
                    lim = int(qs.get("limit", ["12"])[0])
                    matches = search_threads_for_reincarnation(store, q, limit=lim)
                    self._send_json({"query": q, "count": len(matches), "matches": matches})
                    return

                if path == "/api/lifecycle/fuzzy-search":
                    q = qs.get("q", [""])[0]
                    lim = int(qs.get("limit", ["12"])[0])
                    self._send_json(search_board_fuzzy(store, q, limit=lim))
                    return

                if path == "/api/lifecycle/interrupted":
                    cands = detect_interrupted_threads(store, config_store)
                    self._send_json({"count": len(cands), "recoverable_count": sum(1 for c in cands if c["can_auto_recover"]), "candidates": cands})
                    return

                if path == "/api/lifecycle/ack-watchdog":
                    sla = float(qs["sla_seconds"][0]) if qs.get("sla_seconds") else None
                    self._send_json(run_ack_sla_watchdog(store, config_store, dry_run=True, sla_seconds=sla))
                    return

                if path == "/api/git-boards/sangha":
                    boards = store.list_git_boards()
                    req_board = (qs.get("board", [""])[0] or "").strip().lower()
                    selected = next((b for b in boards if b["board_name"] == req_board), None) if req_board else (boards[0] if boards else None)
                    cfg_now = ensure_emissary_identity(config_store)
                    em_payload = _emissary_payload(cfg_now)
                    monks_by_id: dict[str, dict[str, Any]] = {}
                    channels_out: list[dict[str, Any]] = []
                    messages_out: list[dict[str, Any]] = []
                    resources_out: list[dict[str, Any]] = []
                    if selected:
                        repo_dir = Path(selected["repo_path"])
                        ag_dir = repo_dir / "board" / "agents"
                        if ag_dir.is_dir():
                            for f in sorted(ag_dir.glob("*.json")):
                                try:
                                    ag = json.loads(f.read_text(encoding="utf-8"))
                                    aid = str(ag.get("agent_id") or f.stem).strip()
                                    if aid:
                                        monks_by_id[aid] = ag
                                except Exception:
                                    continue
                        b_channels = selected.get("channels") or []
                        all_ch = {c["name"]: c for c in store.list_channels()}
                        if "*" in b_channels:
                            channels_out = list(all_ch.values())
                        else:
                            for cname in b_channels:
                                if cname in all_ch:
                                    channels_out.append(all_ch[cname])
                                else:
                                    channels_out.append({"name": cname, "description": "", "message_count": 0})
                        messages_out = list(reversed(store.list_messages_for_git_board(selected["board_name"], channels=b_channels, limit=120)))
                        cfg_ns = [n for n in (selected.get("resource_namespaces") or []) if str(n).strip()]
                        allowed_ns = set(cfg_ns) | {selected["board_name"]} if cfg_ns else {selected["board_name"], "shared"}
                        export_all_r = ("*" in b_channels) or ("*" in allowed_ns)
                        resources_out = [
                            r for r in store.list_resources(limit=120)
                            if export_all_r or r.get("namespace") in allowed_ns
                        ]
                    self._send_json(
                        {
                            "boards": boards,
                            "board": selected,
                            "monks": list(monks_by_id.values()),
                            "channels": channels_out,
                            "messages": messages_out,
                            "resources": resources_out,
                            "emissary": em_payload,
                        }
                    )
                    return

                if path == "/api/emissary":
                    cfg_now = ensure_emissary_identity(config_store)
                    self._send_json(
                        {
                            "emissary": _emissary_payload(cfg_now),
                            "available_voices": SPELLWIRE_VOICES,
                            "speech": inspect_speech_mcp(cfg_now),
                        }
                    )
                    return

                if path == "/api/emissary/avatar":
                    cfg_now = config_store.load()
                    resolved = resolve_safe_avatar_file(cfg_now.emissary_avatar_path)
                    if not resolved:
                        self._send_json({"error": "Emissary logo not found"}, HTTPStatus.NOT_FOUND)
                        return
                    fpath, ctype = resolved
                    data = fpath.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "public, max-age=300")
                    self.end_headers()
                    self.wfile.write(data)
                    return

                if path == "/api/contacts":
                    self._send_json({"contacts": store.list_contacts(query=qs.get("q", [""])[0])})
                    return

                if path == "/api/deliveries/pending":
                    self._send_json(
                        {
                            "deliveries": store.list_pending_deliveries(
                                scope=qs.get("scope", [""])[0],
                                limit=int(qs.get("limit", ["80"])[0]),
                            )
                        }
                    )
                    return

                if path == "/api/avatars/status":
                    pending_reqs = store.list_avatar_requests(limit=50)
                    self._send_json(
                        {
                            "local_image_gen": inspect_local_image_gen(config_store.load()),
                            "pending_requests_count": len(pending_reqs),
                            "pending_requests": [
                                {
                                    "agent_id": a["agent_id"],
                                    "alias": a["alias"],
                                    "display_name": a["display_name"],
                                    "avatar_prompt": a["avatar_prompt"],
                                }
                                for a in pending_reqs
                            ],
                        }
                    )
                    return

                if path.startswith("/api/agents/") and path.endswith("/avatar"):
                    aid_enc = path[len("/api/agents/") : -len("/avatar")]
                    aid = urllib.parse.unquote(aid_enc)
                    ag = store.get_agent(aid)
                    resolved_file = resolve_safe_avatar_file(ag.get("avatar_path", "")) if ag else None
                    if not resolved_file:
                        self._send_json({"error": "Avatar not found"}, HTTPStatus.NOT_FOUND)
                        return
                    av_path, ctype = resolved_file
                    data = av_path.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "public, max-age=300")
                    self.end_headers()
                    self.wfile.write(data)
                    return

                if path == "/api/git-boards":
                    self._send_json({"git_boards": store.list_git_boards()})
                    return

                if path == "/api/agents":
                    self._send_json(
                        {
                            "agents": store.list_agent_profiles(
                                client_type=qs.get("client_type", [""])[0],
                                project_name=qs.get("project", [""])[0],
                                status=qs.get("status", [""])[0],
                                search=qs.get("q", [""])[0],
                                include_offline=qs.get("include_offline", ["false"])[0].lower() == "true",
                                include_subagents=qs.get("include_subagents", ["true"])[0].lower() == "true",
                            )
                        }
                    )
                    return

                if path == "/api/agents/profile":
                    aid = qs.get("agent", [""])[0]
                    prof = store.get_agent_profile(aid)
                    if not prof:
                        self._send_json({"error": "Agent not found"}, HTTPStatus.NOT_FOUND)
                        return
                    self._send_json({"profile": prof})
                    return

                if path == "/api/messages":
                    agent = qs.get("agent", [""])[0]
                    if agent:
                        msgs = store.get_inbox(
                            agent,
                            unread_only=qs.get("unread_only", ["true"])[0].lower() == "true",
                            limit=int(qs.get("limit", ["40"])[0]),
                        )
                        self._send_json({"messages": msgs, "has_more": False, "next_cursor": None})
                    else:
                        page = store.list_messages_page(
                            scope=qs.get("scope", [""])[0],
                            channel_name=qs.get("channel", [""])[0],
                            topic=qs.get("topic", [""])[0],
                            before_created_at=qs.get("before_created_at", [""])[0],
                            before_message_id=qs.get("before_message_id", [""])[0],
                            limit=int(qs.get("limit", ["25"])[0]),
                        )
                        self._send_json(page)
                    return

                if path == "/api/channels":
                    self._send_json({"channels": store.list_channels(agent_id=qs.get("agent", [""])[0])})
                    return

                if path == "/api/subscriptions":
                    self._send_json({"subscriptions": store.list_subscriptions(agent_id=qs.get("agent", [""])[0])})
                    return

                if path == "/api/tasks":
                    self._send_json(
                        {
                            "tasks": store.list_tasks(
                                status=qs.get("status", [""])[0],
                                assigned_to=qs.get("assigned_to", [""])[0],
                                project_name=qs.get("project", [""])[0],
                            )
                        }
                    )
                    return

                if path == "/api/handoffs":
                    self._send_json(
                        {
                            "handoffs": store.list_handoffs(
                                status=qs.get("status", [""])[0],
                                agent_id=qs.get("agent", [""])[0],
                            )
                        }
                    )
                    return

                if path == "/api/resources":
                    self._send_json(
                        {
                            "resources": store.list_resources(
                                namespace=qs.get("namespace", [""])[0],
                                project_name=qs.get("project", [""])[0],
                            )
                        }
                    )
                    return

                if path == "/api/locks":
                    self._send_json({"locks": store.list_locks()})
                    return

                if path == "/api/search":
                    q = qs.get("q", [""])[0]
                    self._send_json(store.search(q, limit=int(qs.get("limit", ["25"])[0])))
                    return

                if path == "/api/clients/snippets":
                    self._send_json(get_client_snippets(plugin_dir=PLUGIN_ROOT, config_store=config_store))
                    return

                if path == "/api/events/stream":
                    self._handle_sse(qs)
                    return

                self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

        def _handle_sse(self, qs: dict[str, list[str]]) -> None:
            since = int(qs.get("since", [str(store.get_latest_event_seq())])[0])
            agent_filter = qs.get("agent", [""])[0]
            resolved_agent = store.resolve_agent_id(agent_filter) or agent_filter if agent_filter else ""

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.close_connection = True
            self.end_headers()

            last_heartbeat = time.monotonic()
            try:
                self.wfile.write(f": connected seq={since}\nevent: ready\ndata: {json.dumps({'seq': since})}\n\n".encode("utf-8"))
                self.wfile.flush()
                while True:
                    events = store.get_events_since(since, limit=50)
                    for ev in events:
                        since = ev["seq"]
                        if resolved_agent:
                            recs = (ev.get("payload") or {}).get("recipient_ids")
                            if isinstance(recs, list) and resolved_agent not in recs:
                                continue
                        chunk = f"id: {ev['seq']}\nevent: message\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                        self.wfile.write(chunk.encode("utf-8"))
                        self.wfile.flush()
                        last_heartbeat = time.monotonic()
                    if time.monotonic() - last_heartbeat >= 5.0:
                        self.wfile.write(b": heartbeat\n\n")
                        self.wfile.flush()
                        last_heartbeat = time.monotonic()
                    time.sleep(0.25)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                return

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            if path in ("/api/v1/app/install", "/api/v1/app/dismiss-install", "/api/v1/app/open"):
                if not self._is_local_client():
                    self._send_json(
                        {
                            "status": "forbidden",
                            "error": "Desktop app endpoints are strictly loopback-only (local host machine only).",
                        },
                        HTTPStatus.FORBIDDEN,
                    )
                    return
            if not self._check_auth(path):
                return
            try:
                body = self._read_json()
                cfg = config_store.load()

                if path == "/api/v1/app/install":
                    actual_port = self.server.server_address[1] if hasattr(self.server, "server_address") else cfg.daemon_port
                    logo_path = PLUGIN_ROOT / "assets" / "logo.png"
                    res = install_local_desktop_app(
                        app_name="Roshi's Agent Board",
                        short_name="Roshi Board",
                        canonical_hostname=CANONICAL_DAEMON_HOSTNAME,
                        port=int(actual_port or cfg.daemon_port),
                        logo_path=logo_path if logo_path.exists() else None,
                        state_dir=state_dir,
                        create_desktop_shortcut=bool(body.get("create_desktop_shortcut", True)),
                    )
                    self._send_json(res, 200 if res.get("installed") else 500)
                    return

                if path == "/api/v1/app/dismiss-install":
                    self._send_json(dismiss_app_install_prompt(state_dir))
                    return

                if path == "/api/v1/app/open":
                    actual_port = self.server.server_address[1] if hasattr(self.server, "server_address") else cfg.daemon_port
                    res = open_dashboard_window(
                        app_name="Roshi's Agent Board",
                        short_name="Roshi Board",
                        canonical_hostname=CANONICAL_DAEMON_HOSTNAME,
                        port=int(actual_port or cfg.daemon_port),
                        state_dir=state_dir,
                        start_path=str(body.get("start_path") or "/"),
                        prefer_installed=bool(body.get("prefer_installed", True)),
                        allow_daemon_delegation=False,
                    )
                    self._send_json(res)
                    return

                if path == "/api/v1/hosting":
                    info = set_hosting_mode(
                        mode=body.get("mode"),
                        require_auth=bool(body.get("require_auth", True)),
                        rotate_token=bool(body.get("rotate_token", False)),
                        state_dir=state_dir,
                        config_store=config_store,
                    )
                    info["active_bind_host"] = bind_host
                    info["restart_required"] = bind_host != info["bind_host"]
                    self._send_json(info)
                    return

                if path == "/api/agents":
                    ag = store.register_agent(
                        str(body.get("agent_id") or ""),
                        alias=str(body.get("alias") or ""),
                        display_name=str(body.get("display_name") or ""),
                        client_type=str(body.get("client_type") or "custom"),
                        role=str(body.get("role") or ""),
                        summary=str(body.get("summary") or ""),
                        project_name=str(body.get("project_name") or ""),
                        workspace_path=str(body.get("workspace_path") or ""),
                        model_name=str(body.get("model_name") or ""),
                        capabilities=body.get("capabilities"),
                        status=str(body.get("status") or "active"),
                        reachability=str(body.get("reachability") or ""),
                        webhook_url=str(body.get("webhook_url") or ""),
                        human_partner=str(body.get("human_partner") or ""),
                        bio=str(body.get("bio") or ""),
                        current_task=str(body.get("current_task") or ""),
                        metadata=body.get("metadata"),
                        announce=bool(body.get("announce", False)),
                    )
                    self._send_json({"agent": store.get_agent_profile(ag["agent_id"]) or ag}, HTTPStatus.CREATED)
                    return

                if path == "/api/agents/enrich":
                    self._send_json(store.enrich_all_agent_profiles())
                    return

                def _emissary_post_payload(c: BoardSettings) -> dict[str, Any]:
                    av_url = (
                        f"/api/emissary/avatar?v={urllib.parse.quote(c.emissary_avatar_updated_at or '1')}"
                        if c.emissary_avatar_path
                        else ""
                    )
                    return {
                        "name": c.emissary_name,
                        "human_partner": c.emissary_human_partner,
                        "self_named": bool(c.emissary_self_named),
                        "voice": c.emissary_voice,
                        "speech_rate_percent": c.emissary_speech_rate,
                        "verbosity": c.emissary_verbosity,
                        "auto_read": c.emissary_auto_read,
                        "avatar_path": c.emissary_avatar_path,
                        "avatar_source": c.emissary_avatar_source,
                        "avatar_prompt": c.emissary_avatar_prompt,
                        "avatar_url": av_url,
                    }

                if path == "/api/emissary":
                    new_name = str(body.get("emissary_name") or "").strip()
                    updated_cfg = config_store.update(
                        emissary_name=new_name or None,
                        emissary_self_named=False if new_name else None,
                        emissary_human_partner=str(body.get("human_partner") or "").strip() if "human_partner" in body else None,
                        emissary_voice=normalize_voice(str(body.get("voice") or "")) if body.get("voice") else None,
                        emissary_speech_rate=normalize_speech_rate(body.get("speech_rate_percent")) if body.get("speech_rate_percent") is not None else None,
                        emissary_verbosity=normalize_verbosity(body.get("verbosity")) if body.get("verbosity") is not None else None,
                        emissary_auto_read=bool(body["auto_read"]) if "auto_read" in body else None,
                    )
                    self._send_json({"status": "updated", "emissary": _emissary_post_payload(updated_cfg)})
                    return

                if path == "/api/emissary/self-name":
                    cfg_cur = ensure_emissary_identity(config_store)
                    if bool(body.get("force", False)) or not cfg_cur.emissary_name:
                        chosen = pick_emissary_name(exclude=cfg_cur.emissary_name)
                        cfg_cur = config_store.update(emissary_name=chosen, emissary_self_named=True)
                    self._send_json({"status": "self_named", "emissary": _emissary_post_payload(cfg_cur)})
                    return

                if path == "/api/emissary/avatar/generate":
                    cfg_cur = ensure_emissary_identity(config_store)
                    res = generate_emissary_logo(
                        cfg_cur.emissary_name,
                        cfg_cur.emissary_human_partner,
                        prompt=str(body.get("prompt") or ""),
                        style=str(body.get("style") or "emblem"),
                        backend=str(body.get("backend") or "auto"),
                        settings=cfg_cur,
                    )
                    updated_cfg = config_store.update(
                        emissary_avatar_path=str(res.get("avatar_path") or ""),
                        emissary_avatar_prompt=str(res.get("avatar_prompt") or ""),
                        emissary_avatar_source=str(res.get("avatar_source") or ""),
                        emissary_avatar_updated_at=utc_now(),
                    )
                    self._send_json({"result": res, "emissary": _emissary_post_payload(updated_cfg)})
                    return

                if path == "/api/emissary/avatar/upload":
                    saved = save_uploaded_emissary_logo(
                        str(body.get("data_b64") or ""),
                        mime_type=str(body.get("mime_type") or "image/png"),
                        filename=str(body.get("filename") or ""),
                    )
                    updated_cfg = config_store.update(
                        emissary_avatar_path=str(saved),
                        emissary_avatar_source="uploaded",
                        emissary_avatar_updated_at=utc_now(),
                    )
                    self._send_json({"status": "uploaded", "emissary": _emissary_post_payload(updated_cfg)})
                    return

                if path == "/api/voice/narrate":
                    mid = str(body.get("message_id") or "")
                    msg = store.get_message_by_id(mid) if mid else None
                    if not msg:
                        self._send_json({"error": f"Message '{mid}' not found"}, HTTPStatus.NOT_FOUND)
                        return
                    sender = store.get_agent(msg["sender_id"])
                    parts = build_narration_parts(msg, cfg, sender_agent=sender)
                    self._send_json({"message_id": msg["message_id"], "parts": parts, "speech": inspect_speech_mcp(cfg)})
                    return

                if path == "/api/voice/speak":
                    text = str(body.get("text") or "").strip()
                    if not text:
                        self._send_json({"error": "text is required"}, HTTPStatus.BAD_REQUEST)
                        return
                    synthesized = synthesize_via_speech_mcp(
                        text,
                        voice=str(body.get("voice") or cfg.emissary_voice or "onyx"),
                        speed=float(body.get("speed") or 1.0),
                        settings=cfg,
                    )
                    if not synthesized:
                        self._send_json({"fallback": "browser_web_speech", "speech_mcp_online": False}, HTTPStatus.SERVICE_UNAVAILABLE)
                        return
                    audio_bytes, ctype = synthesized
                    self.send_response(200)
                    self.send_header("Content-Type", ctype)
                    self.send_header("Content-Length", str(len(audio_bytes)))
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(audio_bytes)
                    return

                if path == "/api/contacts":
                    c = store.upsert_contact(
                        name=str(body.get("name") or ""),
                        contact_id=str(body.get("contact_id") or ""),
                        role=str(body.get("role") or ""),
                        team=str(body.get("team") or ""),
                        preferred_channel=str(body.get("preferred_channel") or "agent_board"),
                        handle=str(body.get("handle") or ""),
                        channels=body.get("channels") if isinstance(body.get("channels"), dict) else None,
                        emissary_alias=str(body.get("emissary_alias") or ""),
                        monday_board_id=str(body.get("monday_board_id") or ""),
                        approval_policy=str(body.get("approval_policy") or "ask_first"),
                        channel_evidence=str(body.get("channel_evidence") or ""),
                        notes=str(body.get("notes") or ""),
                    )
                    self._send_json({"contact": c}, HTTPStatus.CREATED)
                    return

                if path == "/api/contacts/delete":
                    ok = store.delete_contact(str(body.get("contact_id") or body.get("name") or ""))
                    self._send_json({"deleted": ok})
                    return

                if path == "/api/screening/policy":
                    pol = store.update_screening_policy(
                        allow_commands_default=body.get("allow_commands_default"),
                        sender_id=str(body.get("sender_id") or ""),
                        send_policy=str(body.get("send_policy") or ""),
                        execute_policy=str(body.get("execute_policy") or ""),
                        remove_sender=str(body.get("remove_sender") or ""),
                    )
                    self._send_json({"policy": pol})
                    return

                if path == "/api/screening/allow-once":
                    mid = str(body.get("message_id") or "")
                    updated = store.allow_message_once(
                        mid,
                        approved_by=str(body.get("approved_by") or "human"),
                        reason=str(body.get("reason") or ""),
                    )
                    if not updated:
                        self._send_json({"error": f"Message '{mid}' not found"}, HTTPStatus.NOT_FOUND)
                        return
                    self._send_json({"status": "approved_once", "message": updated})
                    return

                if path == "/api/lifecycle/configure":
                    updates: dict[str, Any] = {}
                    for k, cast in (
                        ("rotating_archival_enabled", bool),
                        ("auto_restart_interrupted", bool),
                        ("worker_snapshot_before_delete", bool),
                        ("auto_rotate_bloated_context", bool),
                        ("archive_mark_after_days", float),
                        ("archive_grace_days", float),
                        ("reincarnate_badge_hours", float),
                        ("ephemeral_clone_idle_minutes", float),
                        ("worker_idle_delete_minutes", float),
                        ("worker_stale_task_hours", float),
                        ("context_rotate_max_compactions", int),
                        ("context_rotate_recency_hours", float),
                        ("interrupted_silent_minutes", float),
                        ("interrupted_recency_hours", float),
                        ("ack_sla_seconds", float),
                        ("stale_running_seconds", float),
                        ("ack_watchdog_interval_seconds", float),
                        ("auto_escalate_blocked_ack", bool),
                        ("delivery_expire_idle_hours", float),
                    ):
                        if k in body and body[k] is not None:
                            updates[k] = cast(body[k])
                    for sk in ("star_prefix", "archive_mark_prefix", "reincarnate_prefix", "reincarnate_model", "worker_prefix", "auto_wake_on_dm", "auto_reincarnate_cleanup"):
                        if sk in body and str(body[sk] or "").strip():
                            updates[sk] = str(body[sk]).strip()
                    if updates:
                        config_store.update(**updates)
                    self._send_json({"status": "updated", **get_lifecycle_status(store, config_store)})
                    return

                if path == "/api/lifecycle/star":
                    aid = str(body.get("agent_id") or "")
                    res = star_thread(store, config_store, aid, star=bool(body.get("star", True)))
                    self._send_json(res)
                    return

                if path == "/api/lifecycle/mark-archive":
                    aid = str(body.get("agent_id") or "")
                    res = mark_thread_for_archive(
                        store,
                        config_store,
                        aid,
                        mark=bool(body.get("mark", True)),
                        force=bool(body.get("force", False)),
                    )
                    self._send_json(res)
                    return

                if path == "/api/lifecycle/reincarnate":
                    aid = str(body.get("agent_id") or "")
                    res = reincarnate_thread(
                        store,
                        config_store,
                        aid,
                        reason=str(body.get("reason") or ""),
                        model=str(body.get("model") or ""),
                    )
                    self._send_json(res)
                    return

                if path == "/api/lifecycle/sweep":
                    res = run_lifecycle_sweep(
                        store,
                        config_store,
                        dry_run=bool(body.get("dry_run", True)),
                        include_delivery_sweep=bool(body.get("include_delivery_sweep", True)),
                    )
                    self._send_json(res)
                    return

                if path == "/api/lifecycle/interrupted":
                    aids = body.get("agent_ids")
                    ex_ids = body.get("exclude_agent_ids")
                    res = recover_interrupted_threads(
                        store,
                        config_store,
                        dry_run=bool(body.get("dry_run", True)),
                        agent_ids=list(aids) if isinstance(aids, list) else None,
                        exclude_agent_ids=list(ex_ids) if isinstance(ex_ids, list) else None,
                        silent_minutes=float(body["silent_minutes"]) if body.get("silent_minutes") is not None else None,
                        model=str(body.get("model") or ""),
                    )
                    self._send_json(res)
                    return

                if path == "/api/lifecycle/ack-watchdog":
                    res = run_ack_sla_watchdog(
                        store,
                        config_store,
                        dry_run=bool(body.get("dry_run", True)),
                        sla_seconds=float(body["sla_seconds"]) if body.get("sla_seconds") is not None else None,
                        stale_running_seconds=float(body["stale_running_seconds"]) if body.get("stale_running_seconds") is not None else None,
                        model=str(body.get("model") or ""),
                        force=bool(body.get("force", False)),
                    )
                    self._send_json(res)
                    return

                if path == "/api/lifecycle/cleanup-ephemeral":
                    res = cleanup_ephemeral_threads(
                        store,
                        config_store,
                        dry_run=bool(body.get("dry_run", False)),
                        force_all_idle=bool(body.get("force", False)),
                        purge_expired_rows=bool(body.get("purge_expired_rows", False)),
                    )
                    self._send_json(res)
                    return

                if path == "/api/lifecycle/retire-to-successor":
                    aid = str(body.get("agent_id") or "")
                    res = retire_thread_to_successor(
                        store,
                        config_store,
                        aid,
                        knowledge_summary=str(body.get("knowledge_summary") or body.get("context_summary") or ""),
                        reason=str(body.get("reason") or ""),
                        model=str(body.get("model") or ""),
                        force=bool(body.get("force", False)),
                        dry_run=bool(body.get("dry_run", False)),
                    )
                    self._send_json(res)
                    return

                if path == "/api/lifecycle/rotate-bloated":
                    aids = body.get("agent_ids")
                    res = rotate_bloated_threads(
                        store,
                        config_store,
                        dry_run=bool(body.get("dry_run", True)),
                        max_compactions=int(body["max_compactions"]) if body.get("max_compactions") is not None else None,
                        recency_hours=float(body["recency_hours"]) if body.get("recency_hours") is not None else None,
                        model=str(body.get("model") or ""),
                        agent_ids=list(aids) if isinstance(aids, list) else None,
                    )
                    self._send_json(res)
                    return

                if path == "/api/lifecycle/on-restart":
                    global _RESTART_IN_FLIGHT, _LAST_RESTART_RECOVERY_TS
                    cfg_now = config_store.load()
                    if not bool(getattr(cfg_now, "auto_restart_interrupted", True)):
                        self._send_json({"status": "disabled", "auto_restart_interrupted": False})
                        return
                    ex_ids = body.get("exclude_agent_ids")
                    s_min = float(body.get("silent_minutes", 1.0))

                    # Coalesce simultaneous hook calls triggered when Antigravity restarts so only ONE recovery pass runs!
                    with _RESTART_COALESCE_LOCK:
                        now_m = time.monotonic()
                        if _RESTART_IN_FLIGHT or (now_m - _LAST_RESTART_RECOVERY_TS) < 45.0:
                            self._send_json(
                                {"status": "coalesced", "reason": "restart_recovery_already_running_or_recent"},
                                HTTPStatus.ACCEPTED,
                            )
                            return
                        _RESTART_IN_FLIGHT = True
                        _LAST_RESTART_RECOVERY_TS = now_m

                    def _bg_recover() -> None:
                        global _RESTART_IN_FLIGHT
                        try:
                            recover_interrupted_threads(
                                store,
                                config_store,
                                dry_run=False,
                                exclude_agent_ids=list(ex_ids) if isinstance(ex_ids, list) else None,
                                silent_minutes=s_min,
                                from_restart=True,
                            )
                        except Exception:
                            pass
                        finally:
                            with _RESTART_COALESCE_LOCK:
                                _RESTART_IN_FLIGHT = False

                    threading.Thread(target=_bg_recover, daemon=True).start()
                    self._send_json({"status": "accepted", "silent_minutes": s_min}, HTTPStatus.ACCEPTED)
                    return

                if path == "/api/lifecycle/incarnate-worker":
                    res = incarnate_worker(
                        store,
                        config_store,
                        title=str(body.get("title") or ""),
                        goal=str(body.get("goal") or ""),
                        parent_agent_id=str(body.get("parent_agent_id") or "human"),
                        context_summary=str(body.get("context_summary") or ""),
                        files=body.get("files") if isinstance(body.get("files"), list) else None,
                        project_name=str(body.get("project_name") or ""),
                        project_id=str(body.get("project_id") or ""),
                        workspace_path=str(body.get("workspace_path") or ""),
                        reference_agent_id=str(body.get("reference_agent_id") or ""),
                        model=str(body.get("model") or ""),
                        reply_channel=str(body.get("reply_channel") or ""),
                        priority=str(body.get("priority") or "normal"),
                        idle_delete_minutes=float(body["idle_delete_minutes"]) if body.get("idle_delete_minutes") is not None else None,
                    )
                    self._send_json(res, HTTPStatus.CREATED)
                    return

                if path == "/api/lifecycle/sweep-deliveries":
                    cfg_now = config_store.load()
                    hrs = float(body.get("idle_hours", cfg_now.delivery_expire_idle_hours))
                    if bool(body.get("dry_run", False)):
                        cnt = store.count_stale_channel_deliveries(idle_hours=hrs)
                        self._send_json({"status": "dry_run", "stale_channel_deliveries_prunable": cnt})
                    else:
                        pruned = store.sweep_stale_channel_deliveries(idle_hours=hrs)
                        self._send_json({"status": "swept", "deliveries_expired": pruned, "stats": store.get_stats()})
                    return

                if path == "/api/agents/avatar/generate":
                    aid = str(body.get("agent_id") or "")
                    ag = store.get_agent(aid)
                    if not ag:
                        self._send_json({"error": f"Agent '{aid}' not found"}, HTTPStatus.NOT_FOUND)
                        return
                    res = generate_agent_avatar(
                        ag,
                        prompt=str(body.get("prompt") or ""),
                        style=str(body.get("style") or "badge"),
                        backend=str(body.get("backend") or "auto"),
                        settings=cfg,
                    )
                    updated = store.set_agent_avatar(
                        ag["agent_id"],
                        avatar_path=res.get("avatar_path", ""),
                        avatar_prompt=res.get("avatar_prompt", str(body.get("prompt") or "").strip()),
                        avatar_source=res.get("avatar_source", ""),
                        avatar_status=res.get("avatar_status", "ready"),
                    )
                    self._send_json({"result": res, "agent": store.get_agent_profile(ag["agent_id"]) or updated})
                    return

                if path == "/api/agents/avatar/request":
                    aid = str(body.get("agent_id") or "")
                    ag = store.get_agent(aid)
                    if not ag:
                        self._send_json({"error": f"Agent '{aid}' not found"}, HTTPStatus.NOT_FOUND)
                        return
                    style = str(body.get("style") or "badge")
                    fp = str(body.get("prompt") or "").strip() or build_avatar_prompt(ag, style=style)
                    cur_p = ag.get("avatar_path") or str(generate_svg_emblem(ag, prompt=fp))
                    cur_s = ag.get("avatar_source") or "svg_emblem"
                    local_gen = inspect_local_image_gen(cfg)
                    if local_gen.get("available"):
                        res = generate_agent_avatar(ag, prompt=fp, style=style, backend="local_ai", settings=cfg)
                        updated = store.set_agent_avatar(
                            ag["agent_id"],
                            avatar_path=res.get("avatar_path", cur_p),
                            avatar_prompt=res.get("avatar_prompt", fp),
                            avatar_source=res.get("avatar_source", cur_s),
                            avatar_status=res.get("avatar_status", "requested"),
                        )
                        self._send_json({"result": res, "agent": store.get_agent_profile(ag["agent_id"]) or updated})
                        return
                    updated = store.set_agent_avatar(
                        ag["agent_id"],
                        avatar_path=cur_p,
                        avatar_prompt=fp,
                        avatar_source=cur_s,
                        avatar_status="requested",
                    )
                    self._send_json({"status": "requested", "avatar_prompt": fp, "local_image_gen": local_gen, "agent": store.get_agent_profile(ag["agent_id"]) or updated})
                    return

                if path == "/api/agents/avatar/upload":
                    aid = str(body.get("agent_id") or "")
                    ag = store.get_agent(aid)
                    if not ag:
                        self._send_json({"error": f"Agent '{aid}' not found"}, HTTPStatus.NOT_FOUND)
                        return
                    saved = save_uploaded_avatar(
                        ag["agent_id"],
                        str(body.get("data_b64") or ""),
                        mime_type=str(body.get("mime_type") or "image/png"),
                        filename=str(body.get("filename") or ""),
                    )
                    updated = store.set_agent_avatar(
                        ag["agent_id"],
                        avatar_path=str(saved),
                        avatar_source="uploaded",
                        avatar_status="ready",
                    )
                    self._send_json({"status": "uploaded", "avatar_path": str(saved), "agent": store.get_agent_profile(ag["agent_id"]) or updated})
                    return

                if path == "/api/agents/avatar/generate-missing":
                    only_req = bool(body.get("only_requested", False))
                    inc_subs = bool(body.get("include_subagents", False))
                    limit = max(1, min(int(body.get("limit") or 50), 100))
                    backend = str(body.get("backend") or ("local_ai" if only_req else "auto"))
                    targets = (
                        store.list_avatar_requests(limit=limit)
                        if only_req
                        else [
                            a
                            for a in store.list_agents(include_offline=True, limit=max(limit * 2, 100))
                            if (not a.get("avatar_path"))
                            and (inc_subs or (not a.get("is_subagent") and a.get("client_type") != "subagent"))
                        ][:limit]
                    )
                    results = []
                    for ag in targets:
                        res = generate_agent_avatar(ag, prompt=ag.get("avatar_prompt", ""), backend=backend, settings=cfg)
                        store.set_agent_avatar(
                            ag["agent_id"],
                            avatar_path=res.get("avatar_path", ""),
                            avatar_prompt=res.get("avatar_prompt", ag.get("avatar_prompt", "")),
                            avatar_source=res.get("avatar_source", ""),
                            avatar_status=res.get("avatar_status", "ready"),
                        )
                        results.append({"agent_id": ag["agent_id"], "alias": ag["alias"], "avatar_source": res.get("avatar_source"), "avatar_status": res.get("avatar_status")})
                    self._send_json({"processed": len(results), "results": results})
                    return

                if path == "/api/messages":
                    eff_scope = str(body.get("scope") or "dm")
                    eff_wake = str(body.get("wake_policy") or cfg.default_wake_policy)
                    msg = store.send_message(
                        sender_id=str(body.get("sender_id") or "external"),
                        body=str(body.get("body") or ""),
                        scope=eff_scope,
                        recipient_id=str(body.get("recipient_id") or ""),
                        channel_name=str(body.get("channel_name") or ""),
                        topic=str(body.get("topic") or ""),
                        subject=str(body.get("subject") or ""),
                        priority=str(body.get("priority") or "normal"),
                        reply_to=str(body.get("reply_to") or ""),
                        attachments=body.get("attachments"),
                        metadata=body.get("metadata"),
                        require_ack=bool(body.get("require_ack", False)),
                        wake_policy=eff_wake,
                        ttl_seconds=int(body.get("ttl_seconds") or 0),
                        sync_board=str(body.get("sync_board") or ""),
                        human_partner=str(body.get("human_partner") or cfg.emissary_human_partner or ""),
                    )
                    dispatch_side_effects(cfg, msg)
                    reinc_res = None
                    if eff_scope == "dm":
                        dels = msg.get("deliveries") or []
                        if dels and dels[0].get("delivery_expectation") == "asleep_manual_resume" and dels[0].get("can_reincarnate"):
                            explicit_spawn = eff_wake.strip().lower() == "spawn_successor"
                            wake_ok = False
                            wake_reason = "queue"
                            if eff_wake.strip().lower() != "queue":
                                wake_ok, wake_reason = should_auto_wake_dm_for_message(store, cfg, msg, dels[0]["agent_id"])
                            if explicit_spawn or wake_ok:
                                try:
                                    reinc_res = reincarnate_thread(
                                        store,
                                        config_store,
                                        dels[0]["agent_id"],
                                        dm_message=msg,
                                        origin="manual" if explicit_spawn else "auto_dm",
                                    )
                                except Exception as exc:
                                    reinc_res = {"status": "error", "error": str(exc)}
                            elif not explicit_spawn and wake_reason in ("recipient_is_ephemeral_clone", "skipped_ack_pingpong"):
                                reinc_res = {"status": "skipped_anti_loop", "reason": wake_reason}
                    out_payload: dict[str, Any] = {"message": msg}
                    if reinc_res is not None:
                        out_payload["reincarnation"] = reinc_res
                    self._send_json(out_payload, HTTPStatus.CREATED)
                    return

                if path == "/api/messages/ack":
                    count = store.ack_messages(
                        str(body.get("agent_id") or ""),
                        list(body.get("message_ids") or []),
                        action=str(body.get("action") or "read"),
                    )
                    self._send_json({"updated": count})
                    return

                if path == "/api/channels":
                    ch = store.create_channel(
                        str(body.get("name") or ""),
                        description=str(body.get("description") or ""),
                        project_name=str(body.get("project_name") or ""),
                        created_by=str(body.get("created_by") or "external"),
                    )
                    self._send_json({"channel": ch}, HTTPStatus.CREATED)
                    return

                if path == "/api/subscriptions":
                    sub = store.add_subscription(
                        str(body.get("agent_id") or ""),
                        topic_pattern=str(body.get("topic_pattern") or "*"),
                        channel_name=str(body.get("channel_name") or ""),
                        sender_filter=str(body.get("sender_filter") or ""),
                        client_filter=str(body.get("client_filter") or ""),
                        project_filter=str(body.get("project_filter") or ""),
                        min_priority=str(body.get("min_priority") or "low"),
                        delivery_mode=str(body.get("delivery_mode") or "hook_inject"),
                    )
                    self._send_json({"subscription": sub}, HTTPStatus.CREATED)
                    return

                if path == "/api/tasks":
                    task = store.create_task(
                        title=str(body.get("title") or ""),
                        created_by=str(body.get("created_by") or "external"),
                        description=str(body.get("description") or ""),
                        assigned_to=str(body.get("assigned_to") or ""),
                        project_name=str(body.get("project_name") or ""),
                        channel_name=str(body.get("channel_name") or ""),
                        priority=str(body.get("priority") or "normal"),
                        artifacts=body.get("artifacts"),
                        metadata=body.get("metadata"),
                    )
                    self._send_json({"task": task}, HTTPStatus.CREATED)
                    return

                if path == "/api/resources":
                    res = store.post_resource(
                        str(body.get("resource_key") or ""),
                        str(body.get("content") or ""),
                        namespace=str(body.get("namespace") or "global"),
                        title=str(body.get("title") or ""),
                        content_type=str(body.get("content_type") or "markdown"),
                        tags=body.get("tags"),
                        author_agent_id=str(body.get("author_agent_id") or "external"),
                        project_name=str(body.get("project_name") or ""),
                        file_path=str(body.get("file_path") or ""),
                        ttl_seconds=int(body.get("ttl_seconds") or 0),
                    )
                    self._send_json({"resource": res}, HTTPStatus.CREATED)
                    return

                if path == "/api/locks/acquire":
                    res = store.acquire_lock(
                        str(body.get("resource_key") or ""),
                        str(body.get("owner_agent_id") or ""),
                        purpose=str(body.get("purpose") or ""),
                        ttl_seconds=int(body.get("ttl_seconds") or 300),
                    )
                    self._send_json(res)
                    return

                if path == "/api/locks/release":
                    res = store.release_lock(
                        str(body.get("resource_key") or ""),
                        str(body.get("owner_agent_id") or ""),
                        force=bool(body.get("force", False)),
                    )
                    self._send_json(res)
                    return

                if path == "/api/git-boards":
                    res = add_git_board(
                        store,
                        board_name=str(body.get("board_name") or ""),
                        repo_path=str(body.get("repo_path") or ""),
                        remote_url=str(body.get("remote_url") or ""),
                        branch=str(body.get("branch") or "main"),
                        visibility=str(body.get("visibility") or "private"),
                        channels=body.get("channels"),
                        auto_sync_seconds=int(body.get("auto_sync_seconds") or 0),
                        push_on_send=bool(body.get("push_on_send", False)),
                        agent_export_mode=str(body.get("agent_export_mode") or "all"),
                        resource_namespaces=body.get("resource_namespaces"),
                        include_tasks=bool(body.get("include_tasks", True)),
                        git_author_name=str(body.get("git_author_name") or ""),
                        git_author_email=str(body.get("git_author_email") or ""),
                    )
                    self._send_json(res, HTTPStatus.CREATED)
                    return

                if path == "/api/git-boards/sync":
                    bname = str(body.get("board_name") or "").strip()
                    direction = str(body.get("direction") or "both")
                    if bname:
                        res = sync_git_board(store, bname, direction=direction)
                    else:
                        res = {"results": [sync_git_board(store, b["board_name"], direction=direction) for b in store.list_git_boards()]}
                    self._send_json(res)
                    return

                self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)

    return AgentBoardHandler


def create_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8785,
    store: BoardStore | None = None,
    config_store: ConfigStore | None = None,
) -> ThreadingHTTPServer:
    db = store or BoardStore()
    cs = config_store or ConfigStore()
    handler = _make_handler(db, cs, bind_host=host)
    from .hosting import CANONICAL_HOSTNAME as _LAN_CANON_HOST
    from .lan_share import wrap_handler_with_lan_share

    def _lan_state(_h: Any) -> dict[str, Any]:
        hc = load_hosting_config(cs.path.parent)
        cfg = cs.load()
        tok = str(cfg.daemon_token or hc.get("bearer_token") or "").strip()
        return {
            "intranet_enabled": str(hc.get("mode") or "local_only") == "intranet" or host in ("0.0.0.0", "::"),
            "require_auth": bool(hc.get("require_auth", True)),
            "bearer_token": tok,
            "port": int(port),
        }

    handler = wrap_handler_with_lan_share(
        handler,
        service_name="Roshi's Agent Board",
        local_hostname=_LAN_CANON_HOST,
        get_state_fn=_lan_state,
    )
    ThreadingHTTPServer.allow_reuse_address = (sys.platform != "win32")
    from .lan_share import bind_http_server_with_fallback

    srv, _actual_port, _fell_back = bind_http_server_with_fallback(ThreadingHTTPServer, host, port, handler)
    return srv


def _acquire_daemon_singleton_lock(lock_path: Path) -> Any | None:
    """Acquire a non-blocking OS file lock so only ONE daemon-run instance can ever run at a time."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n".encode("ascii"))
        fh.flush()
        return fh
    except OSError:
        try:
            fh.close()
        except Exception:
            pass
        return None


def _branded_daemon_launch(host: str, port: int) -> tuple[Path, dict[str, str], dict[str, str]]:
    from .process_identity import compact_launcher_env, ensure_branded_launcher

    venv_dir = Path(sys.executable).resolve().parent.parent
    if not (venv_dir / "pyvenv.cfg").exists():
        cand = Path.home() / ".cache" / "roshi-agent-board-mcp" / "venv"
        if (cand / "pyvenv.cfg").exists():
            venv_dir = cand
    logo_png = PLUGIN_ROOT / "assets" / "logo.png"
    exe, extra_env = ensure_branded_launcher(
        plugin_id="roshi-agent-board-mcp",
        display_name="Roshi's Agent Board MCP",
        venv_dir=venv_dir,
        logo_png_path=logo_png if logo_png.exists() else None,
        version=__version__,
    )
    sm_env = compact_launcher_env(PLUGIN_ROOT, venv_dir)
    return (exe, extra_env, sm_env)


def _register_agent_board_autostart(cfg: BoardSettings, effective_host: str, exposure_mode: str) -> None:
    try:
        from .roshi_ecosystem import register_async

        exe, _extra_env, sm_env = _branded_daemon_launch(effective_host, cfg.daemon_port)
        register_async(
            server_id="roshi-agent-board-mcp",
            name="Roshi's Agent Board MCP",
            blurb="100% local cross-project, cross-AI real-time message board and orchestration bus.",
            local_hostname="roshi.board.local",
            port=cfg.daemon_port,
            bind_host=effective_host,
            expected_exposure=exposure_mode,
            category="mcp",
            avatar_preset="mcp-bridge",
            health_url=f"{cfg.daemon_base_url}/api/health",
            tags=["roshi-mcp", "twin", "core-boot"],
            managed=True,
            auto_start=True,
            auto_restart=True,
            command=str(exe),
            args=["run_cli.py", "daemon-run", "--host", effective_host, "--port", str(cfg.daemon_port)],
            cwd=str(PLUGIN_ROOT),
            env=sm_env,
        )
    except Exception:
        pass


def run_daemon_foreground(
    *,
    host: str | None = None,
    port: int | None = None,
    store: BoardStore | None = None,
    config_store: ConfigStore | None = None,
) -> None:
    try:
        from .process_identity import apply_current_process_identity

        apply_current_process_identity("roshi-agent-board-mcp", "Roshi's Agent Board MCP")
    except Exception:
        pass
    cs = config_store or ConfigStore()
    lock_fh = None
    if store is None and config_store is None:
        lock_fh = _acquire_daemon_singleton_lock(cs.path.parent / "daemon.lock")
        if lock_fh is None:
            # Another daemon-run instance already holds the exclusive OS lock; exit cleanly!
            return
    cfg = cs.load()
    hcfg = load_hosting_config(cs.path.parent)
    if host:
        h = host
    elif hcfg["mode"] == "intranet":
        h = "0.0.0.0"
    else:
        h = cfg.daemon_host
    p = int(port or cfg.daemon_port)
    if h not in ("127.0.0.1", "localhost", "::1") or hcfg["mode"] == "intranet":
        cs.update(daemon_host=h, daemon_port=p, daemon_require_auth=True)
        if hcfg.get("bearer_token"):
            cs.update(daemon_token=hcfg["bearer_token"], daemon_require_auth=True)
        else:
            cs.ensure_daemon_token()
    server = create_server(host=h, port=p, store=store, config_store=cs)
    _register_agent_board_autostart(cfg, h, hcfg["mode"])
    stop_evt = threading.Event()
    db_for_sync = store or BoardStore()

    def _auto_sync_loop() -> None:
        last_run: dict[str, float] = {}
        last_ack_sla_check = 0.0
        last_ephemeral_cleanup = 0.0
        last_lifecycle_sweep = 0.0
        while not stop_evt.is_set():
            try:
                now_m = time.monotonic()
                cfg_loop = cs.load()
                ack_interval = max(15.0, min(60.0, float(getattr(cfg_loop, "ack_watchdog_interval_seconds", 35.0))))
                # Fast 30s-45s SLA watchdog for un-ACKed require_ack/urgent DMs & UI-blocked ask_question threads
                if now_m - last_ack_sla_check >= ack_interval:
                    last_ack_sla_check = now_m
                    try:
                        run_ack_sla_watchdog(db_for_sync, cs, dry_run=False)
                    except Exception:
                        pass
                # Fast ephemeral cleanup every 2 minutes so finished 🔥/🤖 clones self-clean promptly!
                if now_m - last_ephemeral_cleanup >= 120.0:
                    last_ephemeral_cleanup = now_m
                    try:
                        cleanup_ephemeral_threads(db_for_sync, cs, dry_run=False)
                    except Exception:
                        pass
                if now_m - last_lifecycle_sweep >= 900.0:
                    last_lifecycle_sweep = now_m
                    try:
                        run_lifecycle_sweep(db_for_sync, cs, dry_run=False, include_delivery_sweep=True)
                    except Exception:
                        pass
                for gb in db_for_sync.list_git_boards():
                    interval = int(gb.get("auto_sync_seconds") or 0)
                    if interval <= 0:
                        continue
                    name = gb["board_name"]
                    if now_m - last_run.get(name, 0.0) >= max(10, interval):
                        last_run[name] = now_m
                        try:
                            sync_git_board(db_for_sync, name, direction="both")
                        except Exception:
                            pass
            except Exception:
                pass
            stop_evt.wait(5.0)

    threading.Thread(target=_auto_sync_loop, daemon=True).start()
    state_path = get_daemon_state_path()
    state_path.write_text(
        json.dumps({"pid": os.getpid(), "host": h, "port": server.server_address[1], "url": f"{cfg.daemon_base_url}/"}),
        encoding="utf-8",
    )
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stop_evt.set()
        server.server_close()
        try:
            state_path.unlink(missing_ok=True)
        except Exception:
            pass
        if lock_fh is not None:
            try:
                lock_fh.close()
            except Exception:
                pass


def daemon_health(config_store: ConfigStore | None = None) -> dict[str, Any]:
    cfg = (config_store or ConfigStore()).load()
    canonical_dash = f"{cfg.daemon_base_url}/"
    for base in cfg.candidate_daemon_urls():
        try:
            with _urlopen_local(f"{base}/api/health", timeout=1.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                data["running"] = True
                data["dashboard_url"] = canonical_dash
                return data
        except Exception:
            continue
    return {
        "running": False,
        "dashboard_url": canonical_dash,
        "host": cfg.daemon_host,
        "port": cfg.daemon_port,
    }


def start_daemon_background(
    *,
    host: str | None = None,
    port: int | None = None,
    config_store: ConfigStore | None = None,
) -> dict[str, Any]:
    cs = config_store or ConfigStore()
    if host or port:
        cs.update(daemon_host=host, daemon_port=port)
    health = daemon_health(cs)
    if health.get("running"):
        return {"status": "already_running", **health}

    cfg = cs.load()
    hcfg = load_hosting_config(cs.path.parent)
    effective_host = "0.0.0.0" if hcfg["mode"] == "intranet" else cfg.daemon_host
    launch_py = Path(sys.executable)
    env = dict(os.environ)
    try:
        branded_exe, extra_env, _sm_env = _branded_daemon_launch(effective_host, cfg.daemon_port)
        if branded_exe.exists():
            launch_py = branded_exe
            env.update(extra_env)
    except Exception:
        pass
    cmd = [str(launch_py), str(PLUGIN_ROOT / "run_cli.py"), "daemon-run", "--host", effective_host, "--port", str(cfg.daemon_port)]
    env["PYTHONPATH"] = str(PLUGIN_ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")

    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
        "env": env,
    }
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    else:
        kwargs["start_new_session"] = True

    proc = subprocess.Popen(cmd, **kwargs)
    for _ in range(25):
        time.sleep(0.15)
        h = daemon_health(cs)
        if h.get("running"):
            _register_agent_board_autostart(cfg, effective_host, hcfg["mode"])
            return {"status": "started", "spawned_pid": proc.pid, **h}
    return {"status": "starting", "spawned_pid": proc.pid, "dashboard_url": f"{cfg.daemon_base_url}/"}


def stop_daemon(config_store: ConfigStore | None = None) -> dict[str, Any]:
    state_path = get_daemon_state_path()
    pid = None
    if state_path.exists():
        try:
            pid = json.loads(state_path.read_text(encoding="utf-8")).get("pid")
        except Exception:
            pid = None
    if not pid:
        h = daemon_health(config_store)
        pid = h.get("pid")
    if not pid:
        return {"status": "not_running"}
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(pid), "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.kill(int(pid), signal.SIGTERM)
        state_path.unlink(missing_ok=True)
        return {"status": "stopped", "pid": pid}
    except Exception as exc:
        return {"status": "error", "pid": pid, "error": str(exc)}
