"""Real-time event-driven standby wake listener for sleeping/completed threads.

How it wakes an idle Antigravity (or CLI/script) thread in real time:
1. A thread arms this listener as a lightweight background task
   (run_command with WaitMsBeforeAsync=500, IsDaemon=false).
2. While armed, this process marks the agent status='standby' and
   reachability='standby_listener', then sleeps at ~0% CPU listening to
   the localhost daemon SSE stream (falling back seamlessly to lightweight
   SQLite cursor polling if the daemon is not running).
3. The millisecond a matching DM, @mention, channel message, task assignment,
   or subscribed topic event arrives, it prints a crisp JSON wake packet to
   stdout and exits 0 — triggering Antigravity's reactive task-completion
   wakeup immediately.
"""

from __future__ import annotations

import fnmatch
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .antigravity_bridge import save_ls_bridge_snapshot_ex
from .config import DEFAULT_PORT, ConfigStore, get_db_path
from .roshi_ecosystem import build_local_urllib_opener
from .store import PRIORITIES, BoardStore, normalize_channel, normalize_priority


def _matches_inline_filters(
    msg: dict[str, Any],
    *,
    topics: list[str],
    channels: list[str],
    min_priority: str,
) -> bool:
    if PRIORITIES.get(msg.get("priority", "normal"), 2) < PRIORITIES.get(normalize_priority(min_priority), 1):
        return False
    if msg.get("scope") == "dm":
        return True
    if channels:
        ch = normalize_channel(msg.get("channel_name", "")) if msg.get("channel_name") else ""
        if ch and ch in channels:
            return True
    if topics:
        t = (msg.get("topic") or "").lower()
        if t and any(fnmatch.fnmatchcase(t, pat.lower()) for pat in topics):
            return True
        return False
    return True


def _check_matching_messages(
    store: BoardStore,
    agent_id: str,
    *,
    topics: list[str],
    channels: list[str],
    min_priority: str,
    mark_delivered: bool,
) -> list[dict[str, Any]]:
    # First check agent's inbox (DMs, joined channels, mentions, registered subscriptions — skip passive digest)
    inbox = store.get_inbox(
        agent_id,
        unread_only=True,
        include_delivered=False,
        min_priority=min_priority,
        delivery_modes=["hook_inject", "standby_wake"],
        limit=25,
    )
    matched = [
        m
        for m in inbox
        if _matches_inline_filters(m, topics=topics, channels=channels, min_priority=min_priority)
    ]
    if matched and mark_delivered:
        store.ack_messages(agent_id, [m["message_id"] for m in matched], action="read")
    return matched


def _try_sse_wait(
    daemon_url: str,
    token: str,
    store: BoardStore,
    agent_id: str,
    *,
    topics: list[str],
    channels: list[str],
    min_priority: str,
    timeout_seconds: float,
    mark_delivered: bool,
) -> dict[str, Any] | None:
    """Block on the daemon SSE stream until a matching message arrives or timeout expires.

    Returns a wake packet dict on match/timeout, or None if daemon is unreachable
    (so the caller falls back cleanly to SQLite polling).
    """
    since_seq = store.get_latest_event_seq()
    url = f"{daemon_url.rstrip('/')}/api/events/stream?since={since_seq}&agent={agent_id}"
    headers = {"Accept": "text/event-stream"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    deadline = time.monotonic() + timeout_seconds
    parsed = urllib.parse.urlparse(url)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        with socket.create_connection((host, port), timeout=0.3):
            pass
    except OSError:
        return None

    req = urllib.request.Request(url, headers=headers)
    opener = build_local_urllib_opener()
    try:
        resp = opener.open(req, timeout=12.0)
    except Exception:
        return None

    try:
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            raw_line = resp.readline()
            if not raw_line:
                # Stream closed; fall back to SQLite loop for remaining time
                return None
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line or line.startswith(":"):
                # Heartbeat comment — also double-check DB in case an out-of-band write occurred
                msgs = _check_matching_messages(
                    store,
                    agent_id,
                    topics=topics,
                    channels=channels,
                    min_priority=min_priority,
                    mark_delivered=mark_delivered,
                )
                if msgs:
                    return {
                        "status": "woken",
                        "transport": "sse",
                        "agent_id": agent_id,
                        "count": len(msgs),
                        "messages": msgs,
                    }
                continue
            if line.startswith("data:"):
                msgs = _check_matching_messages(
                    store,
                    agent_id,
                    topics=topics,
                    channels=channels,
                    min_priority=min_priority,
                    mark_delivered=mark_delivered,
                )
                if msgs:
                    return {
                        "status": "woken",
                        "transport": "sse",
                        "agent_id": agent_id,
                        "count": len(msgs),
                        "messages": msgs,
                    }
        return {
            "status": "timeout",
            "transport": "sse",
            "agent_id": agent_id,
            "count": 0,
            "messages": [],
        }
    finally:
        try:
            resp.close()
        except Exception:
            pass


def wait_for_events(
    agent_id: str,
    *,
    topics: list[str] | None = None,
    channels: list[str] | None = None,
    min_priority: str = "low",
    timeout_seconds: float = 1800.0,
    poll_interval: float = 0.35,
    mark_delivered: bool = True,
    register_temporary_subs: bool = True,
    store: BoardStore | None = None,
    config_store: ConfigStore | None = None,
) -> dict[str, Any]:
    """Block until a matching DM/mention/channel/topic message arrives for agent_id."""
    if store is None and config_store is None:
        try:
            save_ls_bridge_snapshot_ex()
        except Exception:
            pass
    db = store or BoardStore()
    cfg = (config_store or ConfigStore()).load()
    resolved = db.resolve_agent_id(agent_id) or agent_id
    topic_list = [t.strip().lower() for t in (topics or []) if t.strip()]
    chan_list = [normalize_channel(c) for c in (channels or []) if c.strip()]

    # Ensure agent exists & mark as standby_listener
    if not db.get_agent(resolved):
        db.register_agent(resolved, status="standby", reachability="standby_listener")
    else:
        db.update_agent_presence(resolved, status="standby", reachability="standby_listener")

    # Optionally ensure channels/topics are subscribed so send_message routes deliveries here
    if register_temporary_subs:
        for ch in chan_list:
            db.join_channel(ch, resolved)
        for pat in topic_list:
            db.add_subscription(
                resolved,
                topic_pattern=pat,
                min_priority=min_priority,
                delivery_mode="standby_wake",
            )

    try:
        # 1. Immediate check (maybe a message arrived right before we armed standby)
        immediate = _check_matching_messages(
            db,
            resolved,
            topics=topic_list,
            channels=chan_list,
            min_priority=min_priority,
            mark_delivered=mark_delivered,
        )
        if immediate:
            return {
                "status": "woken",
                "transport": "immediate",
                "agent_id": resolved,
                "count": len(immediate),
                "messages": immediate,
            }

        # Capture cursor BEFORE attempting SSE so no event can slip through the fallback gap
        last_seq = db.get_latest_event_seq()

        # 2. Try SSE stream against local daemon if it serves this DB (canonical HTTPS first, then silent internal fallback)
        use_daemon_sse = (Path(db.db_path).resolve() == get_db_path().resolve()) or (cfg.daemon_port != DEFAULT_PORT)
        if use_daemon_sse:
            for daemon_url in cfg.candidate_daemon_urls():
                sse_result = _try_sse_wait(
                    daemon_url,
                    cfg.daemon_token,
                    db,
                    resolved,
                    topics=topic_list,
                    channels=chan_list,
                    min_priority=min_priority,
                    timeout_seconds=timeout_seconds,
                    mark_delivered=mark_delivered,
                )
                if sse_result is not None:
                    return sse_result

        # 3. Seamless fallback: check anything that arrived during SSE attempt, then lightweight SQLite cursor poll
        post_sse = _check_matching_messages(
            db,
            resolved,
            topics=topic_list,
            channels=chan_list,
            min_priority=min_priority,
            mark_delivered=mark_delivered,
        )
        if post_sse:
            return {
                "status": "woken",
                "transport": "sqlite_poll",
                "agent_id": resolved,
                "count": len(post_sse),
                "messages": post_sse,
            }

        deadline = time.monotonic() + max(1.0, float(timeout_seconds))
        interval = max(0.1, min(float(poll_interval), 5.0))
        while time.monotonic() < deadline:
            cur_seq = db.get_latest_event_seq()
            if cur_seq > last_seq:
                last_seq = cur_seq
                msgs = _check_matching_messages(
                    db,
                    resolved,
                    topics=topic_list,
                    channels=chan_list,
                    min_priority=min_priority,
                    mark_delivered=mark_delivered,
                )
                if msgs:
                    return {
                        "status": "woken",
                        "transport": "sqlite_poll",
                        "agent_id": resolved,
                        "count": len(msgs),
                        "messages": msgs,
                    }
            time.sleep(min(interval, max(0.05, deadline - time.monotonic())))

        return {
            "status": "timeout",
            "transport": "sqlite_poll",
            "agent_id": resolved,
            "count": 0,
            "messages": [],
        }
    finally:
        # Mark active again as we hand control back to the waking thread
        db.update_agent_presence(resolved, status="active")
