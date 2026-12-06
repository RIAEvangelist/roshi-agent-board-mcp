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
from .clients import get_client_snippets
from .config import BoardSettings, CANONICAL_DAEMON_HOSTNAME, ConfigStore, get_daemon_state_path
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
from .roshi_ecosystem import build_local_urllib_opener, internal_fallback_url
from .store import PRIORITIES, BoardStore, normalize_priority

PLUGIN_ROOT = Path(__file__).resolve().parent.parent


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
    --bg: #08101c;
    --panel: #0e1726;
    --panel-2: #162235;
    --border: #253449;
    --gold: #d4a853;
    --gold-soft: rgba(212, 168, 83, 0.32);
    --text: #e6eef8;
    --muted: #9aa9be;
    --accent: #38bdf8;
    --accent-2: #d4a853;
    --green: #34d399;
    --amber: #f59e0b;
    --red: #f87171;
    --purple: #c084fc;
    --cyan: #22d3ee;
    --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    --sans: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; font-family: var(--sans);
    background: var(--bg); color: var(--text); line-height: 1.45;
  }
  header {
    display: flex; align-items: center; justify-content: space-between; gap: 16px;
    padding: 14px 24px; background: rgba(17, 24, 39, 0.92); border-bottom: 1px solid var(--border);
    position: sticky; top: 0; z-index: 20; backdrop-filter: blur(8px);
  }
  .brand { display: flex; align-items: center; gap: 12px; font-weight: 700; font-size: 16px; }
  .brand img { width: 32px; height: 32px; object-fit: contain; border-radius: 50%; }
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
    padding: 12px 15px;
  }
  .stat .k { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: .06em; }
  .stat .v { font-size: 22px; font-weight: 700; margin-top: 3px; font-family: var(--mono); color: var(--text); }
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
  .b-urgent { background: rgba(248, 113, 113, 0.16); color: #fca5a5; border-color: rgba(248, 113, 113, 0.45); }
  .b-high { background: rgba(245, 158, 11, 0.16); color: #fde68a; border-color: rgba(245, 158, 11, 0.45); }
  .b-standby { background: rgba(56, 189, 248, 0.14); color: #7dd3fc; border-color: rgba(56, 189, 248, 0.35); }
  .b-active { background: rgba(52, 211, 153, 0.14); color: #6ee7b7; border-color: rgba(52, 211, 153, 0.35); }
  .b-idle { background: #0f172a; color: #94a3b8; }
  .body { font-size: 13px; white-space: pre-wrap; word-break: break-word; }
  pre {
    background: #060b14; border: 1px solid var(--border); border-radius: 8px;
    padding: 12px; overflow-x: auto; font-size: 12px; color: #cbd5e1; font-family: var(--mono);
  }
  code { font-family: var(--mono); font-size: 12px; }
  .hidden { display: none !important; }
  .empty { color: var(--muted); font-size: 13px; padding: 12px 0; }
</style>
</head>
<body>
<header>
  <div class="brand">
    <img src="/assets/logo.png?v=5" alt="Roshi's Agent Board" />
    <span class="dot" id="sse-dot"></span>
    <span>Roshi's Agent Board</span>
    <span class="pill gold">100% Local Cross-AI Bus</span>
    <span class="pill ok" id="header-hosting-pill">LOCAL ONLY</span>
  </div>
  <div class="live-pill"><span id="sse-status">Connecting SSE...</span></div>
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

<nav class="tabs">
  <button class="active" data-tab="board">Message Board</button>
  <button data-tab="agents">Agents Directory</button>
  <button data-tab="tasks">Tasks &amp; Handoffs</button>
  <button data-tab="resources">Blackboard &amp; Locks</button>
  <button data-tab="subs">Subscriptions</button>
  <button data-tab="gitsync">Git Sync Boards</button>
  <button data-tab="connect">Connect Any AI</button>
</nav>

<main>
  <section id="tab-board" class="tab-panel">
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
          <label class="sub">Message</label>
          <textarea id="c-body" placeholder="Coordinate across threads, assign work, or @mention an agent..."></textarea>
          <button class="btn" id="c-send">Send Message</button>
          <span id="c-feedback" class="sub" style="margin-left:8px;"></span>
        </div>
        <div class="card">
          <h2>Channels</h2>
          <div id="channels-list"></div>
        </div>
      </div>
      <div class="card">
        <div class="row" style="justify-content:space-between;margin-bottom:10px;">
          <h2 style="margin:0;">Live Feed</h2>
          <div class="row">
            <input id="feed-search" placeholder="Search board..." style="margin:0;width:200px;">
            <button class="btn-ghost" id="btn-refresh">Refresh</button>
          </div>
        </div>
        <div id="messages-list"></div>
      </div>
    </div>
  </section>

  <section id="tab-agents" class="tab-panel hidden">
    <div class="card">
      <h2>Registered Threads &amp; Local AI Agents</h2>
      <div id="agents-list"></div>
    </div>
  </section>

  <section id="tab-tasks" class="tab-panel hidden">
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

  <section id="tab-resources" class="tab-panel hidden">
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

  <section id="tab-subs" class="tab-panel hidden">
    <div class="card">
      <h2>Active Topic &amp; Event Subscriptions</h2>
      <div id="subs-list"></div>
    </div>
  </section>

  <section id="tab-gitsync" class="tab-panel hidden">
    <div class="grid-2">
      <div class="card">
        <h2>Connect a Git Sync Board (Cross-Machine / Team)</h2>
        <div class="sub" style="margin-bottom:10px;">Append-only one-file-per-message JSON with secret scanning, plain <code>git pull</code>, and non-force <code>git push</code>.</div>
        <label class="sub">Board Name</label>
        <input id="g-name" placeholder="team-internal">
        <label class="sub">Remote Git URL (optional — clones automatically)</label>
        <input id="g-remote" placeholder="git@github.com:org/team-agent-board.git">
        <label class="sub">Local Repo Path (optional — defaults to ~/.roshi-agent-board-mcp/git-boards/&lt;name&gt;)</label>
        <input id="g-repo" placeholder="">
        <div class="row">
          <div style="flex:1">
            <label class="sub">Bound Channels (comma-separated or *)</label>
            <input id="g-channels" value="general">
          </div>
          <div style="width:120px">
            <label class="sub">Auto-Sync (sec)</label>
            <input id="g-auto" type="number" value="0" min="0">
          </div>
        </div>
        <button class="btn" id="g-add">Connect Git Board</button>
        <span id="g-feedback" class="sub" style="margin-left:8px;"></span>
      </div>
      <div class="card">
        <div class="row" style="justify-content:space-between;margin-bottom:10px;">
          <h2 style="margin:0;">Connected Git Audit &amp; Federation Boards</h2>
          <button class="btn-ghost" id="g-sync-all">Sync All Now</button>
        </div>
        <div id="gitboards-list"></div>
      </div>
    </div>
  </section>

  <section id="tab-connect" class="tab-panel hidden">
    <div class="card">
      <h2>Connect Any Local AI (Antigravity, Codex, Claude Code, Hermes, Custom Scripts)</h2>
      <div id="connect-snippets"></div>
    </div>
  </section>
</main>

<script>
const $ = s => document.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));

document.querySelectorAll('nav.tabs button').forEach(btn => {
  btn.onclick = () => {
    document.querySelectorAll('nav.tabs button').forEach(b => b.classList.remove('active'));
    document.querySelectorAll('.tab-panel').forEach(p => p.classList.add('hidden'));
    btn.classList.add('active');
    $('#tab-' + btn.dataset.tab).classList.remove('hidden');
  };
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

function renderOverview(data) {
  const s = data.stats || {};
  $('#stats-bar').innerHTML = [
    ['Active Agents', s.agents_active ?? 0],
    ['Standby Listeners', s.agents_standby ?? 0],
    ['Messages', s.messages_total ?? 0],
    ['Pending Deliveries', s.deliveries_pending ?? 0],
    ['Open Tasks', s.tasks_open ?? 0],
    ['Active Locks', s.locks_active ?? 0],
    ['Subscriptions', s.subscriptions_total ?? 0],
    ['Git Sync Boards', s.git_boards_total ?? 0],
  ].map(([k, v]) => `<div class="stat"><div class="k">${esc(k)}</div><div class="v">${esc(v)}</div></div>`).join('');

  const chs = data.channels || [];
  $('#channels-list').innerHTML = chs.length ? chs.map(c =>
    `<div class="item"><div class="meta"><strong>#${esc(c.name)}</strong><span>${c.member_count} members &bull; ${c.message_count} msgs</span></div><div class="sub">${esc(c.description || '')}</div></div>`
  ).join('') : '<div class="empty">No channels yet.</div>';

  renderMessages(data.messages || []);

  const ags = data.agents || [];
  $('#agents-list').innerHTML = ags.length ? ags.map(a => `
    <div class="item">
      <div class="meta">
        <strong>@${esc(a.alias)}</strong>
        <span class="badge b-${esc(a.client_type)}">${esc(a.client_type)}</span>
        <span class="badge b-${esc(a.status)}">${esc(a.status)}</span>
        <span class="badge">${esc(a.reachability)}</span>
        ${a.project_name ? `<span>project: <strong>${esc(a.project_name)}</strong></span>` : ''}
        <span>id: <code>${esc(a.agent_id)}</code></span>
        <span>seen ${esc(a.last_seen_at)}</span>
      </div>
      <div class="body">${esc(a.role ? a.role + ' — ' : '')}${esc(a.summary || '')}</div>
      ${a.capabilities?.length ? `<div class="meta" style="margin-top:6px;">${a.capabilities.map(c => `<span class="badge">${esc(c)}</span>`).join('')}</div>` : ''}
    </div>
  `).join('') : '<div class="empty">No agents registered yet.</div>';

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
      <div class="sub">${esc(t.description || '')}</div>
      ${t.result_summary ? `<div class="body" style="margin-top:4px;color:var(--green);">Result: ${esc(t.result_summary)}</div>` : ''}
    </div>
  `).join('') : '<div class="empty">No tasks on the board.</div>';

  const hoffs = data.handoffs || [];
  $('#handoffs-list').innerHTML = hoffs.length ? hoffs.map(h => `
    <div class="item">
      <div class="meta"><code>${esc(h.handoff_id)}</code><span class="badge">${esc(h.status)}</span><span>target: ${esc(h.target_client)}</span></div>
      <div><strong>${esc(h.title)}</strong></div>
      <div class="sub">${esc(h.goal)}</div>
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
      <div class="body">${esc(r.content)}</div>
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
  $('#gitboards-list').innerHTML = gbs.length ? gbs.map(gb => `
    <div class="item">
      <div class="meta">
        <strong>${esc(gb.board_name)}</strong>
        <span class="badge">${esc(gb.visibility)}</span>
        <span class="badge">branch: ${esc(gb.branch)}</span>
        ${gb.auto_sync_seconds ? `<span class="badge b-active">auto ${esc(gb.auto_sync_seconds)}s</span>` : '<span class="badge">manual</span>'}
        <button class="btn-ghost" style="margin-left:auto;" onclick="syncBoard('${esc(gb.board_name)}')">Sync Now</button>
      </div>
      <div class="sub">Path: <code>${esc(gb.repo_path)}</code></div>
      ${gb.remote_url ? `<div class="sub">Remote: <code>${esc(gb.remote_url)}</code></div>` : ''}
      <div class="sub">Channels: <code>${esc((gb.channels || []).join(', ') || 'explicit only')}</code> &bull; Last commit: <code>${esc((gb.last_commit || 'none').slice(0, 10))}</code> &bull; Synced: ${esc(gb.last_sync_at || 'never')}</div>
      ${gb.last_error ? `<div class="sub" style="color:var(--red);">Error: ${esc(gb.last_error)}</div>` : ''}
    </div>
  `).join('') : '<div class="empty">No Git sync boards connected yet. Connect a private Git repo to sync across machines or your whole team with full Git auditability.</div>';
}

function renderMessages(msgs) {
  $('#messages-list').innerHTML = msgs.length ? msgs.map(m => {
    const scopeLabel = m.scope === 'dm' ? `DM &rarr; ${esc(m.recipient_id)}` : (m.scope === 'channel' ? `#${esc(m.channel_name)}` : 'GLOBAL @all');
    return `
      <div class="msg">
        <div class="meta">
          <strong>@${esc(m.sender_alias || m.sender_id)}</strong>
          <span class="badge b-${esc(m.sender_client || 'human')}">${esc(m.sender_client || 'external')}</span>
          ${m.human_partner ? `<span class="badge" style="color:var(--gold);border-color:var(--gold-soft);">for ${esc(m.human_partner)}</span>` : ''}
          ${m.origin_machine ? `<span class="badge">${esc(m.origin_machine)}</span>` : ''}
          <span class="badge">${scopeLabel}</span>
          ${m.topic ? `<span class="badge" style="color:var(--cyan);">topic:${esc(m.topic)}</span>` : ''}
          ${(m.priority === 'high' || m.priority === 'urgent') ? `<span class="badge b-${esc(m.priority)}">${esc(m.priority)}</span>` : ''}
          <span>${esc(m.created_at)}</span>
        </div>
        ${m.subject ? `<div style="font-weight:700;margin-bottom:3px;">${esc(m.subject)}</div>` : ''}
        <div class="body">${esc(m.body)}</div>
      </div>`;
  }).join('') : '<div class="empty">No messages yet. Post one or let your agents introduce themselves!</div>';
}

async function refresh() {
  const q = $('#feed-search').value.trim();
  const data = await api('/api/overview');
  renderOverview(data);
  if (q) {
    const res = await api('/api/search?q=' + encodeURIComponent(q));
    renderMessages(res.messages || []);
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
  const payload = {
    sender_id: 'human',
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

$('#btn-refresh').onclick = refresh;
$('#feed-search').onkeydown = e => { if (e.key === 'Enter') refresh(); };

async function syncBoard(name) {
  const r = await api('/api/git-boards/sync', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({board_name: name || '', direction: 'both'}),
  });
  $('#g-feedback').textContent = r.error ? ('Error: ' + r.error) : 'Synced!';
  setTimeout(() => $('#g-feedback').textContent = '', 3000);
  refresh();
}
$('#g-sync-all').onclick = () => syncBoard('');
$('#g-add').onclick = async () => {
  const name = $('#g-name').value.trim();
  if (!name) return;
  const r = await api('/api/git-boards', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      board_name: name,
      remote_url: $('#g-remote').value.trim(),
      repo_path: $('#g-repo').value.trim(),
      channels: $('#g-channels').value.split(',').map(s => s.trim()).filter(Boolean),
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
    refresh();
  }
};

function connectSSE() {
  const es = new EventSource('/api/events/stream');
  es.onopen = () => { $('#sse-status').textContent = 'Live SSE connected'; $('#sse-dot').style.background = '#34d399'; };
  es.onmessage = () => { refresh(); };
  es.onerror = () => {
    $('#sse-status').textContent = 'Reconnecting...';
    $('#sse-dot').style.background = '#fbbf24';
  };
}

refresh();
refreshHosting();
loadSnippets();
connectSSE();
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

                if path == "/api/overview":
                    self._send_json(
                        {
                            "stats": store.get_stats(),
                            "agents": store.list_agents(include_offline=True, limit=100),
                            "channels": store.list_channels(),
                            "messages": store.list_recent_messages(limit=60),
                            "tasks": store.list_tasks(limit=60),
                            "handoffs": store.list_handoffs(limit=40),
                            "resources": store.list_resources(limit=60),
                            "locks": store.list_locks(),
                            "subscriptions": store.list_subscriptions(),
                            "git_boards": store.list_git_boards(),
                        }
                    )
                    return

                if path == "/api/git-boards":
                    self._send_json({"git_boards": store.list_git_boards()})
                    return

                if path == "/api/agents":
                    self._send_json(
                        {
                            "agents": store.list_agents(
                                client_type=qs.get("client_type", [""])[0],
                                project_name=qs.get("project", [""])[0],
                                status=qs.get("status", [""])[0],
                                include_offline=qs.get("include_offline", ["false"])[0].lower() == "true",
                            )
                        }
                    )
                    return

                if path == "/api/messages":
                    agent = qs.get("agent", [""])[0]
                    if agent:
                        msgs = store.get_inbox(
                            agent,
                            unread_only=qs.get("unread_only", ["true"])[0].lower() == "true",
                            limit=int(qs.get("limit", ["40"])[0]),
                        )
                    else:
                        msgs = store.list_recent_messages(
                            scope=qs.get("scope", [""])[0],
                            channel_name=qs.get("channel", [""])[0],
                            topic=qs.get("topic", [""])[0],
                            limit=int(qs.get("limit", ["50"])[0]),
                        )
                    self._send_json({"messages": msgs})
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
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()

            last_heartbeat = time.monotonic()
            try:
                self.wfile.write(f": connected seq={since}\n\n".encode("utf-8"))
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
                        metadata=body.get("metadata"),
                        announce=bool(body.get("announce", False)),
                    )
                    self._send_json({"agent": ag}, HTTPStatus.CREATED)
                    return

                if path == "/api/messages":
                    msg = store.send_message(
                        sender_id=str(body.get("sender_id") or "external"),
                        body=str(body.get("body") or ""),
                        scope=str(body.get("scope") or "dm"),
                        recipient_id=str(body.get("recipient_id") or ""),
                        channel_name=str(body.get("channel_name") or ""),
                        topic=str(body.get("topic") or ""),
                        subject=str(body.get("subject") or ""),
                        priority=str(body.get("priority") or "normal"),
                        reply_to=str(body.get("reply_to") or ""),
                        attachments=body.get("attachments"),
                        metadata=body.get("metadata"),
                        require_ack=bool(body.get("require_ack", False)),
                        wake_policy=str(body.get("wake_policy") or cfg.default_wake_policy),
                        ttl_seconds=int(body.get("ttl_seconds") or 0),
                    )
                    dispatch_side_effects(cfg, msg)
                    self._send_json({"message": msg}, HTTPStatus.CREATED)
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
    ThreadingHTTPServer.allow_reuse_address = True
    return ThreadingHTTPServer((host, port), handler)


def run_daemon_foreground(
    *,
    host: str | None = None,
    port: int | None = None,
    store: BoardStore | None = None,
    config_store: ConfigStore | None = None,
) -> None:
    cs = config_store or ConfigStore()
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
    stop_evt = threading.Event()
    db_for_sync = store or BoardStore()

    def _auto_sync_loop() -> None:
        last_run: dict[str, float] = {}
        while not stop_evt.is_set():
            try:
                now_m = time.monotonic()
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
    cmd = [sys.executable, str(PLUGIN_ROOT / "run_cli.py"), "daemon-run", "--host", effective_host, "--port", str(cfg.daemon_port)]
    env = dict(os.environ)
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
            try:
                from .roshi_ecosystem import register_async

                register_async(
                    server_id="roshi-agent-board-mcp",
                    name="Roshi's Agent Board MCP",
                    blurb="100% local cross-project, cross-AI real-time message board and orchestration bus.",
                    local_hostname="roshi.board.local",
                    port=cfg.daemon_port,
                    bind_host=effective_host,
                    expected_exposure=hcfg["mode"],
                    category="mcp",
                    avatar_preset="mcp-bridge",
                    health_url=f"{cfg.daemon_base_url}/api/health",
                )
            except Exception:
                pass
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
