"""Thread lifecycle management for Roshi's Agent Board MCP.

Handles:
- Star / protect (⭐ prefix in title + Antigravity `starred: true`, never touching `pinned`)
- Mark for archival (💀 prefix, 7-day grace period, reversible via unmark or activity)
- Auto-mark after 4 weeks (28 days) of inactivity when rotating archival is enabled (OFF by default)
- Temporary phoenix marker (🔥 prefix for 3 hours) on reincarnated successor conversations
- Strict host honesty: sidebar rename, archival, and reincarnation ONLY touch hosts that
  natively support it (Antigravity via ConversationService) — never surprises Codex, Claude Code, or Hermes.
- Strict safety exclusions: never auto-marks or auto-archives starred, pinned, blocked,
  automation/scheduled, active/standby, lock-holding, unacked-DM, or awaiting-human-review ("blue dot") threads.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import socket
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .antigravity_bridge import (
    create_antigravity_conversation,
    delete_antigravity_conversation,
    get_antigravity_conversation,
    get_bridge_status,
    is_conversation_not_found_error,
    is_conversation_service_available,
    list_antigravity_conversations,
    update_antigravity_conversation,
)
from .config import BoardSettings, ConfigStore, get_db_path
from .store import BoardStore, utc_now

STAR_MARKERS = ("⭐", "✨", "★")
SKULL_MARKERS = ("💀",)
PHOENIX_MARKERS = ("🔥", "🐦‍🔥", "♻️")
WORKER_MARKERS = ("🤖", "⚡", "🐝", "👻")
TEXT_KEEP_MARKERS = ("[keep]", "[protect]", "[stay]")
TEXT_ARCHIVE_MARKERS = ("[archive]",)

AUTOMATION_TAGS = {"automation", "cron", "scheduled", "schedule", "daemon", "standing", "watcher", "heartbeat"}
AUTOMATION_CLIENT_TYPES = {"daemon", "automation", "cron", "webhook", "service", "watcher"}

_LEADING_PREFIX_RE = re.compile(
    r"^(?:(?:⭐|✨|★|💀|🐦‍🔥|🔥|♻️|🤖|⚡|🐝|👻|\[KEEP\]|\[PROTECT\]|\[STAY\]|\[ARCHIVE\])\s*)+",
    re.IGNORECASE,
)

_AG_ARCHIVE_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_LIFECYCLE_LOCK = threading.RLock()
_RECOVERY_LOCK = threading.Lock()

_SYNTHETIC_AGENT_IDS = {"agent-default", "human", "external", "system", "unknown", "default"}
_EPHEMERAL_ORIGINS = {"auto_dm", "crash_recovery", "ephemeral_worker", "blocked_ack_escalation"}
_EPHEMERAL_STATES = {"reincarnated", "ephemeral_worker", "expired_clone", "expired_worker"}
BLOCKED_ASK_QUESTION_NOTE = (
    "Predecessor thread is blocked on an ask_question UI modal; "
    "execute directly without waiting on it and close/supersede the handoff."
)

_ACK_SUBJECT_RE = re.compile(
    r"^(?:(?:re|fwd)\s*:\s*)*(?:ack\b|acknowledged\b|standing\s+down\b|duplicate\s+recovery\b|recovery\s+check-?in\b|thanks\b|thank\s+you\b|confirmed\b|confirming\b)",
    re.IGNORECASE,
)
_ACK_BODY_RE = re.compile(
    r"\b(?:standing\s+down|duplicate\s+recovery|already\s+(?:completed|done|acked)|received\s+and\s+(?:confirmed|acknowledged)|confirming\s+receipt|acknowledging\s+your|thanks\s+for\s+the\s+update|thank\s+you!\s*received|nothing\s+(?:left\s+)?to\s+do)\b",
    re.IGNORECASE,
)


def _is_synthetic_agent_id(agent_id: str) -> bool:
    aid = (agent_id or "").strip().lower()
    return (not aid) or (aid in _SYNTHETIC_AGENT_IDS)


def _is_ephemeral_agent(agent: dict[str, Any] | None) -> bool:
    """Return True if an agent is an unpromoted ephemeral clone/recovery/worker thread."""
    if not agent:
        return False
    meta = agent.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}
    if bool(meta.get("human_interacted")):
        return False
    lc_state = str(agent.get("lifecycle_state") or "").strip().lower()
    origin = str(meta.get("reincarnate_origin") or "").strip().lower()
    if lc_state in _EPHEMERAL_STATES:
        return True
    if origin in _EPHEMERAL_ORIGINS:
        return True
    if bool(agent.get("predecessor_id")) and origin not in ("manual", "promoted_normal", "context_rotation"):
        return True
    return False


def _resolve_root_predecessor_id(store: BoardStore, agent: dict[str, Any]) -> str:
    """Walk predecessor links up to 6 hops to find the canonical root thread ID for dedupe & depth caps."""
    cur = agent
    seen: set[str] = set()
    root = str(cur.get("agent_id") or "")
    for _ in range(6):
        aid = str(cur.get("agent_id") or "")
        if not aid or aid in seen:
            break
        seen.add(aid)
        meta = cur.get("metadata") or {}
        if isinstance(meta, dict):
            explicit_root = str(meta.get("root_predecessor_id") or "").strip()
            if explicit_root:
                return explicit_root
        pred = str(cur.get("predecessor_id") or (meta.get("reincarnated_from") if isinstance(meta, dict) else "") or "").strip()
        if not pred or pred in seen or _is_synthetic_agent_id(pred):
            return aid
        root = pred
        nxt = store.get_agent(pred)
        if not nxt:
            return pred
        cur = nxt
    return root


def _is_low_action_ack_dm(dm_message: dict[str, Any] | None, sender_agent: dict[str, Any] | None = None) -> bool:
    """Detect low-action acknowledgments, thank-yous, or standing-down replies that must NOT wake another clone."""
    if not dm_message:
        return False
    subj = str(dm_message.get("subject") or "").strip()
    body = str(dm_message.get("body") or "").strip()
    if subj and _ACK_SUBJECT_RE.search(subj):
        return True
    # If sender is itself an ephemeral clone/worker, block courtesy/ack/confirmation ping-pong replies!
    sender_ephemeral = _is_ephemeral_agent(sender_agent)
    if sender_ephemeral:
        if dm_message.get("reply_to") or subj.lower().startswith("re:"):
            if _ACK_BODY_RE.search(body[:600]) or len(body) < 280:
                return True
        if _ACK_BODY_RE.search(body[:400]):
            return True
    return False


def parse_iso_utc(ts: str) -> float:
    """Parse an ISO-8601 UTC timestamp string into POSIX seconds (0.0 on failure)."""
    raw = (ts or "").strip()
    if not raw:
        return 0.0
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        # Trim sub-microsecond nanoseconds if present (e.g., Antigravity 9-digit fractional seconds)
        m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\.(\d+)([+-]\d{2}:\d{2})$", raw)
        if m:
            frac = (m.group(2) + "000000")[:6]
            raw = f"{m.group(1)}.{frac}{m.group(3)}"
        return datetime.fromisoformat(raw).timestamp()
    except Exception:
        return 0.0


def strip_lifecycle_prefixes(title: str) -> str:
    """Remove any leading ⭐/✨/★/💀/🔥/🐦‍🔥/[KEEP]/[ARCHIVE] lifecycle markers cleanly."""
    clean = (title or "").strip()
    return _LEADING_PREFIX_RE.sub("", clean).strip()


def apply_lifecycle_prefix(title: str, prefix: str = "") -> str:
    """Apply a single clean leading lifecycle prefix (or strip all prefixes if prefix is empty)."""
    base = strip_lifecycle_prefixes(title)
    p = (prefix or "").strip()
    if not p:
        return base
    return f"{p} {base}" if base else p


def detect_title_markers(title: str) -> dict[str, bool]:
    """Detect whether a conversation title already carries star, skull, or phoenix markers."""
    t = (title or "").strip()
    low = t.lower()
    has_star = any(t.startswith(m) for m in STAR_MARKERS) or any(m in low for m in TEXT_KEEP_MARKERS)
    has_skull = any(t.startswith(m) for m in SKULL_MARKERS) or any(m in low for m in TEXT_ARCHIVE_MARKERS)
    has_phoenix = any(t.startswith(m) for m in PHOENIX_MARKERS)
    return {
        "has_star": has_star,
        "has_skull": has_skull,
        "has_phoenix": has_phoenix,
    }


def _supports_host_sidebar(agent: dict[str, Any]) -> bool:
    """Only Antigravity exposes sanctioned ConversationService rename/archive/reincarnation."""
    return str(agent.get("client_type") or "").strip().lower() == "antigravity" and not bool(agent.get("is_subagent"))


def _fetch_antigravity_conv_safe(agent_id: str) -> dict[str, Any] | None:
    if not is_conversation_service_available():
        return None
    try:
        return get_antigravity_conversation(agent_id)
    except Exception:
        return None


def _list_all_ag_conversations(
    *,
    include_archived: bool = False,
    max_pages: int = 10,
    page_size: int = 100,
    timeout: float = 8.0,
) -> list[dict[str, Any]]:
    """Paginate Antigravity ListConversations via lifecycle.list_antigravity_conversations (mock-safe)."""
    all_convs: list[dict[str, Any]] = []
    seen: set[str] = set()
    token = ""
    for _ in range(max(1, int(max_pages))):
        kwargs: dict[str, Any] = {"page_size": page_size, "include_archived": include_archived, "timeout": timeout}
        if token:
            kwargs["page_token"] = token
        resp = list_antigravity_conversations(**kwargs)
        batch = list((resp or {}).get("conversations") or [])
        for conv in batch:
            cid = str(conv.get("id") or "").strip()
            if cid and cid not in seen:
                seen.add(cid)
                all_convs.append(conv)
        token = str((resp or {}).get("nextPageToken") or "").strip()
        if not token or not batch:
            break
    return all_convs


def _resolve_effective_title(agent: dict[str, Any], ag_conv: dict[str, Any] | None = None) -> str:
    if ag_conv:
        ann = ag_conv.get("annotations") or {}
        st = ag_conv.get("state") or {}
        t = str(ann.get("title") or "").strip()
        if t:
            return t
        s = str(st.get("summary") or "").strip()
        if s:
            return s[:80]
    for key in ("thread_title", "display_name", "alias"):
        val = str(agent.get(key) or "").strip()
        if val:
            return val
    return str(agent.get("agent_id") or "Untitled Thread")


def evaluate_archive_eligibility(
    store: BoardStore,
    agent: dict[str, Any],
    *,
    ag_conv: dict[str, Any] | None = None,
    settings: BoardSettings | None = None,
) -> dict[str, Any]:
    """Check whether a thread is eligible for rotating skull-mark / archival.

    Returns {eligible: bool, host_supported: bool, reasons: list[str], title: str, ...}.
    """
    reasons: list[str] = []
    client = str(agent.get("client_type") or "").strip().lower()
    meta = agent.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}

    if client == "human":
        reasons.append("human_owner")
    if bool(agent.get("is_subagent")) or client == "subagent":
        reasons.append("subagent_thread")

    host_supported = _supports_host_sidebar(agent)
    if not host_supported and client != "human":
        reasons.append(f"host_not_supported:{client or 'unknown'}")

    title = _resolve_effective_title(agent, ag_conv)
    markers = detect_title_markers(title)

    # 1. Starred / Protected checks
    if bool(agent.get("protected")) or agent.get("lifecycle_state") == "starred" or markers["has_star"]:
        reasons.append("starred_or_protected")

    # 2. Antigravity live annotations & runState checks
    ag_tags: set[str] = set()
    if ag_conv:
        ann = ag_conv.get("annotations") or {}
        md = ag_conv.get("metadata") or {}
        st = ag_conv.get("state") or {}
        if ann.get("starred"):
            reasons.append("antigravity_starred")
        if ann.get("pinned"):
            reasons.append("antigravity_pinned")
        if ann.get("archived"):
            reasons.append("already_archived_in_antigravity")
        run_state = str(st.get("runState") or "").strip()
        if run_state and run_state != "RUN_STATE_IDLE":
            reasons.append(f"antigravity_running:{run_state}")
        for t in list(ann.get("tags") or []) + list(md.get("tags") or []):
            ag_tags.add(str(t).strip().lower())
        if "keep" in ag_tags or "protect" in ag_tags or "protected" in ag_tags:
            reasons.append("keep_tag")

    # 3. Automation / Daemon / Standing Job checks
    meta_tags = {str(t).strip().lower() for t in (meta.get("tags") or []) if str(t).strip()}
    all_tags = ag_tags | meta_tags
    if (
        client in AUTOMATION_CLIENT_TYPES
        or bool(meta.get("is_automation"))
        or str(agent.get("reachability") or "").lower() == "http_webhook"
        or bool(all_tags & AUTOMATION_TAGS)
    ):
        reasons.append("automation_or_standing_job")

    # 4. Active / Standby / Busy / Awaiting Human Review ("blue dot") checks
    status = str(agent.get("status") or "").strip().lower()
    if status in ("active", "busy", "standby"):
        reasons.append(f"status_{status}")
    if bool(agent.get("awaiting_human_review")):
        reasons.append("awaiting_human_review_blue_dot")

    # 5. Recent reincarnation window guard
    reinc_at = parse_iso_utc(str(agent.get("reincarnated_at") or ""))
    badge_hours = float(settings.reincarnate_badge_hours if settings else 3.0)
    if reinc_at and (time.time() - reinc_at) < max(0.25, badge_hours) * 3600.0:
        reasons.append("recently_reincarnated")

    # 6. Board blockers: open/in_progress/blocked tasks, active advisory locks, unacked direct DMs/mentions
    blockers = store.get_agent_blockers(str(agent.get("agent_id") or ""))
    if blockers["open_tasks"] > 0:
        reasons.append(f"open_or_blocked_tasks:{blockers['open_tasks']}")
    if blockers["active_locks"] > 0:
        reasons.append(f"active_locks:{blockers['active_locks']}")
    if blockers["pending_direct_messages"] > 0:
        reasons.append(f"unacked_direct_messages:{blockers['pending_direct_messages']}")

    # Deduplicate reasons preserving order
    dedup_reasons = list(dict.fromkeys(reasons))
    return {
        "eligible": len(dedup_reasons) == 0,
        "host_supported": host_supported,
        "reasons": dedup_reasons,
        "title": title,
        "markers": markers,
        "blockers": blockers,
    }


def star_thread(
    store: BoardStore,
    config_store: ConfigStore,
    agent_id: str,
    *,
    star: bool = True,
) -> dict[str, Any]:
    """Star (⭐) or unstar a thread. Syncs title + starred annotation in Antigravity only (never touches pinned)."""
    cfg = config_store.load()
    agent = store.get_agent(agent_id)
    if not agent:
        raise ValueError(f"Unknown agent/thread '{agent_id}'.")

    aid = agent["agent_id"]
    host_supported = _supports_host_sidebar(agent)
    ag_conv = _fetch_antigravity_conv_safe(aid) if host_supported else None
    current_title = _resolve_effective_title(agent, ag_conv)
    clean_title = strip_lifecycle_prefixes(current_title)
    star_char = (cfg.star_prefix or "★").strip() or "★"
    new_title = apply_lifecycle_prefix(clean_title, star_char if star else "")

    host_synced = False
    host_note = ""
    if host_supported:
        if is_conversation_service_available():
            try:
                update_antigravity_conversation(aid, title=new_title, starred=bool(star))
                host_synced = True
            except Exception as exc:
                host_note = f"Antigravity sidebar update failed: {exc}"
        else:
            host_note = "Antigravity ConversationService bridge unavailable; saved protection in Agent Board."
    else:
        host_note = (
            f"Host '{agent.get('client_type')}' does not expose native sidebar rename; "
            "saved protection on Agent Board only (no host files touched)."
        )

    next_state = "starred" if star else "normal"
    updated = store.update_agent_lifecycle(
        aid,
        protected=bool(star),
        lifecycle_state=next_state,
        marked_for_archive_at="",
        thread_title=new_title,
        antigravity_project_id=str((ag_conv or {}).get("metadata", {}).get("projectId") or agent.get("antigravity_project_id") or ""),
    )
    return {
        "status": "starred" if star else "unstarred",
        "agent_id": aid,
        "alias": updated["alias"],
        "thread_title": new_title,
        "protected": bool(star),
        "host_supported": host_supported,
        "host_sidebar_synced": host_synced,
        "note": host_note,
    }


def mark_thread_for_archive(
    store: BoardStore,
    config_store: ConfigStore,
    agent_id: str,
    *,
    mark: bool = True,
    force: bool = False,
) -> dict[str, Any]:
    """Mark a thread for archival with 💀 (starts 7-day grace clock) or unmark (removes 💀 & resets timer)."""
    cfg = config_store.load()
    agent = store.get_agent(agent_id)
    if not agent:
        raise ValueError(f"Unknown agent/thread '{agent_id}'.")

    aid = agent["agent_id"]
    host_supported = _supports_host_sidebar(agent)
    ag_conv = _fetch_antigravity_conv_safe(aid) if host_supported else None
    current_title = _resolve_effective_title(agent, ag_conv)
    clean_title = strip_lifecycle_prefixes(current_title)

    if mark:
        if not host_supported:
            return {
                "status": "unsupported_host",
                "agent_id": aid,
                "alias": agent["alias"],
                "host_supported": False,
                "reason": (
                    f"Host '{agent.get('client_type')}' does not natively support sidebar archive/rename; "
                    "skipping to avoid surprises."
                ),
            }
        check = evaluate_archive_eligibility(store, agent, ag_conv=ag_conv, settings=cfg)
        # For manual mark, allow idle/archived checks, but block protected/automation/blocked/blue-dot unless force=True
        hard_blocks = [
            r
            for r in check["reasons"]
            if r != "already_archived_in_antigravity"
        ]
        if hard_blocks and not force:
            return {
                "status": "skipped_protected_or_blocked",
                "agent_id": aid,
                "alias": agent["alias"],
                "reasons": hard_blocks,
                "hint": "Unstar/resolve blockers first or pass force=True to override.",
            }

        skull_char = (cfg.archive_mark_prefix or "💀").strip() or "💀"
        new_title = apply_lifecycle_prefix(clean_title, skull_char)
        host_synced = False
        host_note = ""
        if is_conversation_service_available():
            try:
                update_antigravity_conversation(aid, title=new_title)
                host_synced = True
            except Exception as exc:
                host_note = f"Antigravity sidebar rename failed: {exc}"
        else:
            host_note = "Antigravity ConversationService bridge unavailable; recorded skull mark in Agent Board."

        now = utc_now()
        updated = store.update_agent_lifecycle(
            aid,
            protected=False if force else None,
            lifecycle_state="marked_archive",
            marked_for_archive_at=now,
            thread_title=new_title,
            antigravity_project_id=str((ag_conv or {}).get("metadata", {}).get("projectId") or agent.get("antigravity_project_id") or ""),
        )
        return {
            "status": "marked_for_archive",
            "agent_id": aid,
            "alias": updated["alias"],
            "thread_title": new_title,
            "marked_for_archive_at": now,
            "grace_days": cfg.archive_grace_days,
            "host_sidebar_synced": host_synced,
            "note": host_note,
        }

    # Unmark for archival: strip 💀, clear marked_for_archive_at, reset inactivity timer (last_seen_at = now)
    star_char = (cfg.star_prefix or "★").strip() or "★"
    restore_prefix = star_char if bool(agent.get("protected")) else ""
    new_title = apply_lifecycle_prefix(clean_title, restore_prefix)
    host_synced = False
    host_note = ""
    if host_supported and is_conversation_service_available():
        try:
            update_antigravity_conversation(aid, title=new_title, archived=False)
            host_synced = True
        except Exception as exc:
            host_note = f"Antigravity sidebar unmark failed: {exc}"

    updated = store.update_agent_lifecycle(
        aid,
        lifecycle_state="starred" if bool(agent.get("protected")) else "normal",
        marked_for_archive_at="",
        archived_at="",
        thread_title=new_title,
        touch_last_seen=True,
        restore_status="idle" if agent.get("status") == "archived" else None,
    )
    return {
        "status": "unmarked_for_archive",
        "agent_id": aid,
        "alias": updated["alias"],
        "thread_title": new_title,
        "host_sidebar_synced": host_synced,
        "note": host_note,
    }


def auto_rescue_if_marked(store: BoardStore, config_store: ConfigStore, agent_id: str) -> bool:
    """If a 💀-marked thread wakes up with user/agent activity, strip 💀 and reset its inactivity timer."""
    agent = store.get_agent(agent_id)
    if not agent:
        return False
    is_marked = (
        agent.get("lifecycle_state") == "marked_archive"
        or bool(agent.get("marked_for_archive_at"))
        or detect_title_markers(str(agent.get("thread_title") or "")).get("has_skull")
    )
    if not is_marked:
        return False
    try:
        mark_thread_for_archive(store, config_store, agent["agent_id"], mark=False)
        return True
    except Exception:
        return False


def promote_on_human_interaction(store: BoardStore, config_store: ConfigStore, agent_id: str) -> bool:
    """Convert a 🔥 reincarnated thread or 🤖 temporary worker into a normal permanent thread immediately on human interaction.

    Strips 🔥 / 🤖 from the Antigravity title right away (restoring ★ if starred/protected) so the user
    gets immediate visual confirmation in the sidebar that the thread is now normal & permanent.
    """
    agent = store.get_agent(agent_id)
    if not agent:
        return False
    meta = dict(agent.get("metadata") or {}) if isinstance(agent.get("metadata"), dict) else {}
    lc_state = str(agent.get("lifecycle_state") or "").strip().lower()
    origin = str(meta.get("reincarnate_origin") or "").strip().lower()
    is_reinc_or_worker = (
        lc_state in ("reincarnated", "ephemeral_worker")
        or origin in ("auto_dm", "crash_recovery", "manual", "ephemeral_worker", "context_rotation")
        or bool(agent.get("reincarnated_at"))
    )
    if not is_reinc_or_worker or bool(meta.get("human_interacted")):
        return False

    cfg = config_store.load()
    aid = agent["agent_id"]
    host_supported = _supports_host_sidebar(agent)
    ag_conv = _fetch_antigravity_conv_safe(aid) if host_supported else None
    cur_title = _resolve_effective_title(agent, ag_conv)
    clean_title = strip_lifecycle_prefixes(cur_title)
    star_char = (cfg.star_prefix or "★").strip() or "★"
    keep_star = (
        bool(agent.get("protected"))
        or bool(meta.get("inherit_star"))
        or bool((ag_conv or {}).get("annotations", {}).get("starred"))
        or detect_title_markers(cur_title)["has_star"]
    )
    final_title = apply_lifecycle_prefix(clean_title, star_char if keep_star else "")

    if host_supported and is_conversation_service_available():
        try:
            update_antigravity_conversation(aid, title=final_title, starred=True if keep_star else None)
        except Exception:
            pass

    meta["human_interacted"] = True
    meta["reincarnate_origin"] = "promoted_normal"
    store.register_agent(aid, display_name=final_title, metadata=meta, auto_join_general=False)
    store.update_agent_lifecycle(
        aid,
        protected=keep_star,
        lifecycle_state="starred" if keep_star else "normal",
        reincarnated_at="",
        thread_title=final_title,
        awaiting_human_review=False,
    )
    return True


def should_auto_wake_dm(settings: BoardSettings, priority: str = "normal") -> bool:
    """Return True if a direct DM (scope='dm') should auto-reincarnate a sleeping Antigravity recipient."""
    mode = str(getattr(settings, "auto_wake_on_dm", "all_dm") or "off").strip().lower()
    if mode == "all_dm":
        return True
    if mode == "urgent_only":
        return (priority or "normal").strip().lower() in ("high", "urgent")
    return False


def should_auto_wake_dm_for_message(
    store: BoardStore,
    settings: BoardSettings,
    dm_message: dict[str, Any],
    recipient_id: str,
) -> tuple[bool, str]:
    """Full anti-loop DM auto-wake gate.

    Prevents:
    1. Auto-waking synthetic IDs (`agent-default`, `human`, etc.).
    2. Clone-of-a-clone cascades (NEVER auto-wake an agent that is already an ephemeral clone/worker).
    3. DM acknowledgment ping-pong between ephemeral clones (e.g., 'Ack:', 'Standing down', 'Thanks/Confirmed').
    """
    if not should_auto_wake_dm(settings, priority=str(dm_message.get("priority") or "normal")):
        return (False, "auto_wake_disabled")
    if _is_synthetic_agent_id(recipient_id):
        return (False, "synthetic_recipient")
    recipient = store.get_agent(recipient_id)
    if _is_ephemeral_agent(recipient):
        return (False, "recipient_is_ephemeral_clone")
    sender_id = str(dm_message.get("sender_id") or "").strip()
    sender = store.get_agent(sender_id) if sender_id else None
    if _is_low_action_ack_dm(dm_message, sender_agent=sender):
        return (False, "skipped_ack_pingpong")
    return (True, "ok")


def _fuzzy_match_terms(query: str, text: str) -> tuple[float, list[str]]:
    """Score how well an OR/multi-keyword query matches text, with typo tolerance (e.g. 'chehuahua' -> 'chihuahua')."""
    raw_q = (query or "").strip().lower()
    if not raw_q or not (text or "").strip():
        return (0.0, [])
    # Split OR clauses: "chehuahua or blueberry", "chihuahua, blueberry", "chihuahua | blueberry"
    clauses = [c.strip() for c in re.split(r"\s+(?:or|\|)\s+|[,;]+", raw_q) if c.strip()]
    if not clauses:
        clauses = [raw_q]

    hay_low = text.lower()
    hay_words = re.findall(r"[a-z0-9]{2,}", hay_low)
    hay_word_set = set(hay_words)

    best_score = 0.0
    matched: list[str] = []

    for clause in clauses:
        tokens = [t for t in re.findall(r"[a-z0-9]{2,}", clause) if t not in ("the", "and", "about", "that", "were", "tasks", "task", "thread", "threads", "with", "from")]
        if not tokens:
            continue
        token_scores: list[float] = []
        clause_hits: list[str] = []
        for tok in tokens:
            if tok in hay_low:
                token_scores.append(1.0)
                clause_hits.append(tok)
                continue
            # Typo-tolerant token match against words in text
            best_w = 0.0
            best_word = ""
            for w in hay_word_set:
                if abs(len(w) - len(tok)) > 3:
                    continue
                if w.startswith(tok[:3]) or tok.startswith(w[:3]) or len(tok) >= 5:
                    ratio = difflib.SequenceMatcher(None, tok, w).ratio()
                    if ratio > best_w:
                        best_w = ratio
                        best_word = w
            if best_w >= 0.72:
                token_scores.append(best_w * 0.92)
                clause_hits.append(f"{tok}~{best_word}")
            else:
                token_scores.append(0.0)
        if token_scores:
            c_score = sum(token_scores) / len(token_scores)
            if c_score > best_score:
                best_score = c_score
            if c_score >= 0.65:
                matched.extend(clause_hits)

    return (round(best_score, 3), list(dict.fromkeys(matched)))


def search_threads_for_reincarnation(
    store: BoardStore,
    query: str,
    *,
    limit: int = 10,
    include_antigravity_archived: bool = True,
) -> list[dict[str, Any]]:
    """Search both Board history and Antigravity archived conversations by natural-language / fuzzy topic query.

    Used strictly for human/agent lookup (e.g. 'reincarnate tasks about chehuahua or blueberry') —
    NEVER used for direct DM routing.
    """
    q = (query or "").strip()
    if not q:
        return []

    candidates: dict[str, dict[str, Any]] = {}

    # 1. Board agents + recent messages/tasks context
    board_agents = store.list_all_agents(include_subagents=False, include_offline=True)
    for a in board_agents:
        aid = a["agent_id"]
        title = _resolve_effective_title(a)
        hay = " ".join(
            [
                title,
                str(a.get("alias") or ""),
                str(a.get("display_name") or ""),
                str(a.get("project_name") or ""),
                str(a.get("role") or ""),
                str(a.get("bio") or ""),
                str(a.get("summary") or ""),
                str(a.get("current_task") or ""),
            ]
        )
        score, terms = _fuzzy_match_terms(q, hay)
        if score >= 0.65:
            candidates[aid] = {
                "agent_id": aid,
                "alias": a["alias"],
                "title": title,
                "project_name": a.get("project_name", ""),
                "client_type": a.get("client_type", ""),
                "status": a.get("status", ""),
                "archived": a.get("status") == "archived",
                "last_seen_at": a.get("last_seen_at", ""),
                "score": score,
                "matched_terms": terms,
                "snippet": (a.get("current_task") or a.get("bio") or a.get("summary") or title)[:160],
                "source": "board",
                "can_reincarnate": _supports_host_sidebar(a),
            }

    # 2. Board tasks & messages linked back to agents (catches topics mentioned only in messages/tasks)
    try:
        for t in store.list_tasks(limit=200):
            hay = f"{t.get('title', '')} {t.get('description', '')} {t.get('result_summary', '')}"
            score, terms = _fuzzy_match_terms(q, hay)
            if score >= 0.68:
                owner = t.get("assigned_to") or t.get("claimed_by") or t.get("created_by") or ""
                if owner and owner not in candidates:
                    ag = store.get_agent(owner)
                    if ag and not ag.get("is_subagent"):
                        candidates[ag["agent_id"]] = {
                            "agent_id": ag["agent_id"],
                            "alias": ag["alias"],
                            "title": _resolve_effective_title(ag),
                            "project_name": ag.get("project_name", ""),
                            "client_type": ag.get("client_type", ""),
                            "status": ag.get("status", ""),
                            "archived": ag.get("status") == "archived",
                            "last_seen_at": ag.get("last_seen_at", ""),
                            "score": round(score * 0.95, 3),
                            "matched_terms": terms,
                            "snippet": f"Task: {t.get('title', '')}"[:160],
                            "source": "board_task",
                            "can_reincarnate": _supports_host_sidebar(ag),
                        }
    except Exception:
        pass

    # 3. Antigravity archived & live conversations (catches even pre-Board archived threads, bounded timeout + 60s cache!)
    if include_antigravity_archived and is_conversation_service_available():
        try:
            global _AG_ARCHIVE_CACHE
            now_m = time.monotonic()
            if _AG_ARCHIVE_CACHE and (now_m - _AG_ARCHIVE_CACHE[0]) < 60.0:
                ag_convs = _AG_ARCHIVE_CACHE[1]
            else:
                resp = list_antigravity_conversations(page_size=100, include_archived=True, timeout=4.0)
                ag_convs = list(resp.get("conversations") or [])
                _AG_ARCHIVE_CACHE = (now_m, ag_convs)
            for c in ag_convs:
                cid = str(c.get("id") or "").strip()
                if not cid:
                    continue
                ann = c.get("annotations") or {}
                st = c.get("state") or {}
                title = str(ann.get("title") or st.get("summary") or "")[:120].strip()
                summary = str(st.get("summary") or "").strip()
                tags = " ".join(str(x) for x in (ann.get("tags") or []))
                hay = f"{title} {summary} {tags}"
                score, terms = _fuzzy_match_terms(q, hay)
                if score >= 0.65:
                    if cid in candidates:
                        candidates[cid]["score"] = max(candidates[cid]["score"], score)
                        candidates[cid]["matched_terms"] = list(dict.fromkeys(candidates[cid]["matched_terms"] + terms))
                        candidates[cid]["source"] = "both"
                        candidates[cid]["archived"] = bool(ann.get("archived")) or candidates[cid]["archived"]
                    else:
                        candidates[cid] = {
                            "agent_id": cid,
                            "alias": cid[:12],
                            "title": title or cid[:12],
                            "project_name": "",
                            "antigravity_project_id": str((c.get("metadata") or {}).get("projectId") or ""),
                            "client_type": "antigravity",
                            "status": "archived" if ann.get("archived") else "idle",
                            "archived": bool(ann.get("archived")),
                            "last_seen_at": str(st.get("updateTime") or ""),
                            "score": score,
                            "matched_terms": terms,
                            "snippet": (summary or title)[:160],
                            "source": "antigravity_archive" if ann.get("archived") else "antigravity",
                            "can_reincarnate": True,
                        }
        except Exception:
            pass

    ranked = sorted(candidates.values(), key=lambda x: (x["score"], x.get("last_seen_at") or ""), reverse=True)
    return ranked[: max(1, min(int(limit or 10), 50))]


def reincarnate_thread(
    store: BoardStore,
    config_store: ConfigStore,
    agent_id: str,
    *,
    reason: str = "",
    dm_message: dict[str, Any] | None = None,
    model: str = "",
    origin: str = "manual",
) -> dict[str, Any]:
    """Spawn a fresh Antigravity successor/clone conversation with a temporary phoenix (🔥) prefix.

    - Leaves the original thread completely untouched in place.
    - origin='auto_dm': Ephemeral helper clone triggered by a direct DM to a sleeping Antigravity peer.
      Self-deletes once idle for `ephemeral_clone_idle_minutes` (default 15m) unless the human stars/interacts.
    - origin='crash_recovery': Ephemeral recovery successor after a crash/restart. Does NOT inherit ★ star
      protection and self-deletes once idle for `ephemeral_clone_idle_minutes` unless the human interacts/stars.
    - origin='manual': User-requested reincarnation. Strips 🔥 after `reincarnate_badge_hours` (3h) and stays permanently.
    """
    cfg = config_store.load()
    raw_origin = (origin or "").strip().lower()
    if raw_origin in ("auto_dm", "crash_recovery", "blocked_ack_escalation"):
        eff_origin = raw_origin
    else:
        eff_origin = "manual"
    is_ephemeral = eff_origin in ("auto_dm", "crash_recovery", "blocked_ack_escalation")

    if _is_synthetic_agent_id(agent_id):
        return {
            "status": "invalid_agent_id",
            "agent_id": agent_id,
            "reason": f"Refusing to reincarnate synthetic/fallback agent_id '{agent_id}'.",
        }

    agent = store.get_agent(agent_id)
    ag_conv = None
    if not agent:
        # Support reincarnating a pre-Board archived Antigravity conversation directly by ID!
        ag_conv = _fetch_antigravity_conv_safe(agent_id)
        if not ag_conv:
            raise ValueError(f"Unknown agent/thread '{agent_id}'.")
        ann = ag_conv.get("annotations") or {}
        st = ag_conv.get("state") or {}
        md = ag_conv.get("metadata") or {}
        t = str(ann.get("title") or st.get("summary") or agent_id[:12])[:120]
        agent = store.register_agent(
            agent_id,
            display_name=t,
            client_type="antigravity",
            summary=str(st.get("summary") or "")[:300],
            status="archived" if ann.get("archived") else "idle",
            reachability="hook_active",
            auto_join_general=False,
        )
        store.update_agent_lifecycle(
            agent_id,
            antigravity_project_id=str(md.get("projectId") or ""),
            thread_title=t,
        )

    aid = agent["agent_id"]
    if _is_synthetic_agent_id(aid):
        return {
            "status": "invalid_agent_id",
            "agent_id": aid,
            "alias": agent.get("alias", ""),
            "reason": f"Refusing to reincarnate synthetic/fallback agent_id '{aid}'.",
        }

    if not _supports_host_sidebar(agent):
        return {
            "status": "unsupported_host",
            "agent_id": aid,
            "alias": agent["alias"],
            "reason": f"Reincarnation is only supported for Antigravity threads (target is '{agent.get('client_type')}').",
        }

    if not is_conversation_service_available():
        return {
            "status": "bridge_unavailable",
            "agent_id": aid,
            "alias": agent["alias"],
            "reason": "Antigravity ConversationService bridge is not currently available.",
        }

    # Anti-cascade guard: NEVER auto-clone or crash-recover an existing ephemeral clone/worker!
    if is_ephemeral and _is_ephemeral_agent(agent):
        return {
            "status": "blocked_ephemeral_target",
            "agent_id": aid,
            "alias": agent["alias"],
            "reason": "Refusing to spawn an ephemeral clone/recovery of an already-ephemeral thread.",
        }

    # Loop-depth guard (strict cap=1 for ephemeral auto_dm/crash_recovery, 3 for manual)
    meta = agent.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}
    depth = int(meta.get("reincarnation_depth") or 0)
    max_depth = 1 if is_ephemeral else 3
    if depth >= max_depth:
        return {
            "status": "blocked_loop_guard",
            "agent_id": aid,
            "alias": agent["alias"],
            "reason": f"Reincarnation depth cap reached ({depth} >= {max_depth}); refusing to spawn another successor automatically.",
        }

    root_id = _resolve_root_predecessor_id(store, agent)
    slot_owner = f"pid-{os.getpid()}-{threading.get_ident()}-{uuid.uuid4().hex[:8]}"

    # Atomic cross-thread + cross-process SQLite claim BEFORE calling CreateConversation!
    with _LIFECYCLE_LOCK:
        if not store.try_claim_reincarnation_slot(root_id, slot_owner, ttl_seconds=90):
            return {
                "status": "already_reincarnating_concurrent",
                "predecessor_id": aid,
                "root_predecessor_id": root_id,
                "reason": "Another thread or process is already spawning a successor for this conversation.",
            }
        try:
            # Dedupe / cooldown guard: checks direct predecessor AND root ancestor AND any still-live 🔥 successor
            cooldown_sec = 1800 if is_ephemeral else 600
            existing_succ = store.find_recent_successor(aid, within_seconds=cooldown_sec, root_predecessor_id=root_id)
            if existing_succ:
                return {
                    "status": "already_reincarnated_recently",
                    "predecessor_id": aid,
                    "root_predecessor_id": root_id,
                    "successor_id": existing_succ["agent_id"],
                    "successor_alias": existing_succ["alias"],
                    "reincarnated_at": existing_succ.get("reincarnated_at", ""),
                }

            if ag_conv is None:
                ag_conv = _fetch_antigravity_conv_safe(aid)
            if eff_origin == "crash_recovery" and ag_conv is None:
                return {
                    "status": "predecessor_not_found_in_host",
                    "predecessor_id": aid,
                    "alias": agent["alias"],
                    "reason": "Predecessor conversation was not found in Antigravity; skipping phantom recovery.",
                }

            raw_title = _resolve_effective_title(agent, ag_conv)
            clean_title = strip_lifecycle_prefixes(raw_title)
            was_starred = (
                bool(agent.get("protected"))
                or bool((ag_conv or {}).get("annotations", {}).get("starred"))
                or detect_title_markers(raw_title)["has_star"]
            )

            phoenix_char = (cfg.reincarnate_prefix or "🔥").strip() or "🔥"
            succ_title = apply_lifecycle_prefix(clean_title or agent["alias"], phoenix_char)
            ephemeral_idle_min = max(1.0, float(getattr(cfg, "ephemeral_clone_idle_minutes", 15.0)))

            project_id = str(
                (ag_conv or {}).get("metadata", {}).get("projectId")
                or agent.get("antigravity_project_id")
                or ""
            ).strip()

            handoffs = store.list_handoffs(agent_id=aid, limit=3)
            waiting_dms = store.get_inbox(aid, unread_only=True, scope="dm", limit=10)
            # Deduplicate triggering DM vs waiting_dms
            trig_id = (dm_message or {}).get("message_id", "")
            extra_dms = [m for m in waiting_dms if m.get("message_id") != trig_id]

            if eff_origin == "auto_dm":
                intro = (
                    f"You are an **ephemeral `{phoenix_char}` helper clone** auto-woken to answer a direct DM for sleeping thread "
                    f"`@{agent['alias']}` ([Original Thread](conversation://{aid})). "
                    f"The original thread remains untouched in place; this clone will automatically self-clean after "
                    f"{ephemeral_idle_min:g} minutes once idle unless the human stars (`★`) or interacts with it."
                )
            elif eff_origin == "crash_recovery":
                intro = (
                    f"You are an **ephemeral `{phoenix_char}` crash-recovery clone** spawned for "
                    f"`@{agent['alias']}` ([Original Thread](conversation://{aid})) after an interruption/restart. "
                    f"The original thread remains untouched in place; once idle for {ephemeral_idle_min:g} minutes this "
                    f"clone will snapshot its digest and self-clean automatically unless the human stars (`★`) or interacts with it."
                )
            elif eff_origin == "blocked_ack_escalation":
                intro = (
                    f"You are an **ephemeral `{phoenix_char}` ACK-SLA continuation clone** spawned for "
                    f"`@{agent['alias']}` ([Original Thread](conversation://{aid})).\n"
                    f"**CRITICAL:** {BLOCKED_ASK_QUESTION_NOTE}"
                )
            else:
                intro = (
                    f"You are a **manually reincarnated `{phoenix_char}` successor** to "
                    f"`@{agent['alias']}` ([Original Thread](conversation://{aid})). "
                    f"The original thread remains untouched in place; your `{phoenix_char}` prefix clears after "
                    f"{cfg.reincarnate_badge_hours:g} hours and this thread will stay permanently."
                )

            prompt_lines = [
                intro,
                "",
                f"**Original Thread Title:** {clean_title or agent['alias']}",
            ]
            if agent.get("project_name"):
                prompt_lines.append(f"**Project:** {agent['project_name']}")
            if agent.get("workspace_path"):
                prompt_lines.append(f"**Workspace:** {agent['workspace_path']}")
            if agent.get("bio") or agent.get("summary"):
                prompt_lines.append(f"**Predecessor Summary:** {agent.get('bio') or agent.get('summary')}")
            if agent.get("transcript_path"):
                prompt_lines.append(f"**Predecessor Transcript Path (read if prior context is needed):** `{agent['transcript_path']}`")
            if handoffs:
                h0 = handoffs[0]
                prompt_lines.append(f"**Latest Handoff:** `{h0['handoff_id']}` — {h0['title']}: {h0['goal'][:220]}")
            if dm_message:
                prompt_lines.extend(
                    [
                        "",
                        "**Incoming Direct Message That Woke You:**",
                        f"- **From:** `@{dm_message.get('sender_alias', 'peer')}` ({dm_message.get('message_id', '')})",
                        f"- **Subject:** {dm_message.get('subject') or '(no subject)'}",
                        f"- **Body:** {dm_message.get('body', '')}",
                    ]
                )
                dm_meta = dm_message.get("metadata") or {}
                if isinstance(dm_meta, dict):
                    ptr_items = [
                        (k, dm_meta[k])
                        for k in ("question_id", "repo", "branch", "workspace_path", "goal", "resolution_note", "prompt")
                        if dm_meta.get(k)
                    ]
                    if ptr_items:
                        prompt_lines.append("- **Handoff Pointers:**")
                        for pk, pv in ptr_items:
                            prompt_lines.append(f"  - `{pk}`: {pv}")
            elif reason:
                prompt_lines.extend(["", f"**Wake Reason:** {reason}"])

            if extra_dms:
                prompt_lines.extend(["", f"**Other Waiting Unread DMs for `@{agent['alias']}` ({len(extra_dms)}):**"])
                for m in extra_dms[:6]:
                    subj = f" — {m['subject']}" if m.get("subject") else ""
                    prompt_lines.append(f"- ({m['message_id']}) from `@{m['sender_alias']}`{subj}: {m['body'][:240]}")

            if eff_origin == "auto_dm":
                instr_lines = [
                    "1. Review the incoming DM/request (read the predecessor transcript path above only if needed).",
                    "2. Reply directly to the requesting peer using `send_message(...)`. For pure acknowledgments/confirmations/status reports, pass `wake_policy='queue'` so you do NOT wake another ephemeral clone just to say thanks.",
                    "3. Do NOT call `introduce_agent()` without passing your real conversation ID (your SessionStart hook already registered you).",
                    f"4. Once idle for {ephemeral_idle_min:g} minutes, this clone will snapshot a digest to `board.db` and self-delete cleanly.",
                ]
            elif eff_origin == "crash_recovery":
                instr_lines = [
                    "1. First verify from the predecessor transcript/tasks whether genuine unfinished work remains.",
                    "2. If work is already complete (nothing left to do), do NOT send DMs to peers or announce — just state briefly that nothing remains and stop so this recovery thread self-cleans cleanly.",
                    "3. If unfinished work remains, resume and finish it cleanly (passing `wake_policy='queue'` on pure status replies), and update any linked Board tasks.",
                    f"4. Once idle for {ephemeral_idle_min:g} minutes (untouched by the human), this recovery clone will snapshot a digest and self-delete cleanly.",
                ]
            elif eff_origin == "blocked_ack_escalation":
                instr_lines = [
                    f"1. {BLOCKED_ASK_QUESTION_NOTE}",
                    "2. Review the verbatim message body, repo/branch/workspace pointers, and any open handoffs/tasks above and complete the requested action directly.",
                    "3. Acknowledge/supersede the stalled handoff (`ack_messages(..., action='ack')`) and reply to the requesting peer with `wake_policy='queue'` on pure status replies.",
                    f"4. Once idle for {ephemeral_idle_min:g} minutes (untouched by the human), this continuation clone will snapshot a digest and self-delete cleanly.",
                ]
            else:
                instr_lines = [
                    "1. Review the incoming DM/request (and read the predecessor transcript path above only if you need prior details).",
                    "2. Reply directly to the requesting peer if applicable.",
                    f"3. Your temporary `{phoenix_char}` marker will automatically clear after {cfg.reincarnate_badge_hours:g} hours and this thread will remain permanently.",
                ]

            prompt_lines.extend(["", "**Instructions:**", *instr_lines])

            eff_model = (model or cfg.reincarnate_model or "flash").strip()
            if eff_origin == "auto_dm":
                tags = ["agent-board", "reincarnated", "ephemeral-clone"]
            elif eff_origin == "crash_recovery":
                tags = ["agent-board", "reincarnated", "crash-recovery", "ephemeral-clone"]
            elif eff_origin == "blocked_ack_escalation":
                tags = ["agent-board", "reincarnated", "blocked-ack-escalation", "ephemeral-clone"]
            else:
                tags = ["agent-board", "reincarnated"]
            resp = create_antigravity_conversation(
                title=succ_title,
                prompt_text="\n".join(prompt_lines),
                project_id=project_id,
                model=eff_model,
                tags=tags,
            )
            conv = resp.get("conversation") or resp
            new_id = str(conv.get("id") or "").strip()
            if not new_id:
                raise RuntimeError(f"Antigravity CreateConversation did not return a conversation id: {resp}")

            now = utc_now()
            store.register_agent(
                new_id,
                display_name=succ_title,
                client_type="antigravity",
                role=str(agent.get("role") or ""),
                project_name=str(agent.get("project_name") or ""),
                workspace_path=str(agent.get("workspace_path") or ""),
                model_name=eff_model,
                status="active",
                reachability="hook_active",
                bio=str(agent.get("bio") or ""),
                current_task=(
                    (dm_message.get("subject") or reason or f"Clone of @{agent['alias']}")[:200]
                    if dm_message
                    else (reason or f"Successor to @{agent['alias']}")[:200]
                ),
                metadata={
                    "reincarnated_from": aid,
                    "root_predecessor_id": root_id,
                    "reincarnation_depth": depth + 1,
                    "reincarnate_origin": eff_origin,
                    "inherit_star": was_starred if eff_origin == "manual" else False,
                    "reincarnate_reason": reason or (dm_message.get("message_id", "") if dm_message else ""),
                },
                auto_join_general=False,
            )
            store.update_agent_lifecycle(
                new_id,
                protected=(was_starred if eff_origin == "manual" else False),
                lifecycle_state="reincarnated",
                reincarnated_at=now,
                predecessor_id=aid,
                antigravity_project_id=project_id,
                thread_title=succ_title,
                awaiting_human_review=(eff_origin == "manual"),
            )

            return {
                "status": "reincarnated",
                "origin": eff_origin,
                "ephemeral": is_ephemeral,
                "predecessor_id": aid,
                "root_predecessor_id": root_id,
                "predecessor_alias": agent["alias"],
                "successor_id": new_id,
                "successor_title": succ_title,
                "project_id": project_id,
                "model": eff_model,
                "forwarded_extra_dms": len(extra_dms),
                "badge_expires_after_hours": cfg.reincarnate_badge_hours,
                "ephemeral_idle_delete_minutes": ephemeral_idle_min if is_ephemeral else None,
                "inherit_star": was_starred if eff_origin == "manual" else False,
            }
        finally:
            store.release_reincarnation_slot(root_id, slot_owner)


def cleanup_ephemeral_threads(
    store: BoardStore,
    config_store: ConfigStore,
    *,
    dry_run: bool = False,
    force_all_idle: bool = False,
    purge_expired_rows: bool = False,
    reconcile_sidebar_orphans: bool | None = None,
) -> dict[str, Any]:
    """Fast, lightweight cleanup pass for ephemeral 🔥 clones, temporary 🤖 workers, manual 🔥 badges,
    expired Board rows, and stale zombie-active Antigravity statuses.

    Runs every 2 minutes in the background daemon so finished ephemeral clones disappear promptly
    (~15 min idle by default, NOT 3 hours) without bloating Antigravity or board.db.
    """
    cfg = config_store.load()
    now_ts = time.time()
    badge_sec = max(0.05, float(cfg.reincarnate_badge_hours)) * 3600.0
    ephemeral_idle_sec = max(1.0, float(getattr(cfg, "ephemeral_clone_idle_minutes", 15.0))) * 60.0
    default_worker_idle_min = max(1.0, float(getattr(cfg, "worker_idle_delete_minutes", 30.0)))
    stale_worker_task_sec = max(1.0, float(getattr(cfg, "worker_stale_task_hours", 24.0))) * 3600.0
    star_char = (cfg.star_prefix or "★").strip() or "★"
    cleanup_mode = str(getattr(cfg, "auto_reincarnate_cleanup", "delete") or "delete").strip().lower()

    out: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "phoenix_badges_cleared": [],
        "ephemeral_clones_cleaned": [],
        "ephemeral_workers_cleaned": [],
        "orphaned_sidebar_workers_cleaned": [],
        "stale_worker_tasks_closed": [],
        "board_rows_purged": [],
        "stale_active_reconciled": [],
        "delete_errors": [],
    }

    def _delete_or_archive_host_conv(cid: str, *, mode: str, clean_title: str) -> tuple[bool, str]:
        """Execute host DeleteConversation / UpdateConversation and NEVER swallow real transport failures."""
        if not is_conversation_service_available():
            return (False, "bridge_unavailable")
        try:
            if mode == "archive":
                update_antigravity_conversation(cid, title=clean_title, archived=True)
            else:
                delete_antigravity_conversation(cid)
            return (True, "")
        except Exception as exc:
            if is_conversation_not_found_error(exc):
                return (True, "already_not_found")
            return (False, str(exc))

    with _LIFECYCLE_LOCK:
        agents = store.list_all_agents(include_subagents=False, include_offline=True)
        known_agent_ids = {a["agent_id"] for a in agents}

        # A. Ephemeral 🔥 clones (auto_dm / crash_recovery) & manual 🔥 badge expiration
        for agent in agents:
            aid = agent["agent_id"]
            lc_state = str(agent.get("lifecycle_state") or "").strip().lower()
            meta = agent.get("metadata") or {}
            if not isinstance(meta, dict):
                meta = {}
            origin = str(meta.get("reincarnate_origin") or "manual").strip().lower()
            reinc_ts = parse_iso_utc(str(agent.get("reincarnated_at") or ""))
            is_ephemeral_clone = origin in ("auto_dm", "crash_recovery", "blocked_ack_escalation") and lc_state not in ("expired_clone", "expired_worker", "archived")

            if not reinc_ts and not is_ephemeral_clone:
                continue

            host_supported = _supports_host_sidebar(agent)
            ag_conv = _fetch_antigravity_conv_safe(aid) if (host_supported and not dry_run) else None
            cur_title = _resolve_effective_title(agent, ag_conv)
            clean_title = strip_lifecycle_prefixes(cur_title)
            markers = detect_title_markers(cur_title)
            ann = (ag_conv or {}).get("annotations") or {}
            run_state = str((ag_conv or {}).get("state", {}).get("runState") or "")
            is_kept = (
                bool(agent.get("protected"))
                or bool(ann.get("starred"))
                or bool(ann.get("pinned"))
                or markers["has_star"]
                or bool(meta.get("human_interacted"))
            )
            blockers = store.get_agent_blockers(aid)
            still_busy = (
                (run_state and run_state != "RUN_STATE_IDLE")
                or blockers["open_tasks"] > 0
                or blockers["active_locks"] > 0
            )

            # Ephemeral auto_dm / crash_recovery / blocked_ack_escalation clone: self-clean promptly once idle (15m default) or badge expired
            if origin in ("auto_dm", "crash_recovery", "blocked_ack_escalation") and not is_kept:
                if still_busy:
                    continue
                last_ts = max(
                    parse_iso_utc(str(agent.get("last_seen_at") or agent.get("created_at") or "")),
                    parse_iso_utc(str((ag_conv or {}).get("state", {}).get("updateTime") or "")),
                )
                idle_elapsed = bool(last_ts and (now_ts - last_ts) >= ephemeral_idle_sec)
                badge_elapsed = bool(reinc_ts and (now_ts - reinc_ts) >= badge_sec)
                if not (force_all_idle or idle_elapsed or badge_elapsed):
                    continue
                digest_key = ""
                if not dry_run:
                    if bool(getattr(cfg, "worker_snapshot_before_delete", True)):
                        digest_key = _snapshot_worker_digest_to_board(store, agent, clean_title=clean_title, kind=f"{origin}_clone")
                    if host_supported:
                        ok_del, err_del = _delete_or_archive_host_conv(aid, mode=cleanup_mode, clean_title=clean_title)
                        if not ok_del:
                            out["delete_errors"].append({"agent_id": aid, "alias": agent["alias"], "kind": origin, "error": err_del})
                            continue
                    if purge_expired_rows and cleanup_mode != "archive":
                        if store.purge_ephemeral_agent(aid):
                            out["board_rows_purged"].append(aid)
                    else:
                        store.remove_agent_from_channel("general", aid)
                        store.update_agent_lifecycle(
                            aid,
                            lifecycle_state="expired_clone",
                            reincarnated_at="",
                            archived_at=utc_now(),
                            thread_title=clean_title,
                            restore_status="archived" if cleanup_mode == "archive" else "completed",
                        )
                out["ephemeral_clones_cleaned"].append(
                    {"agent_id": aid, "alias": agent["alias"], "origin": origin, "action": cleanup_mode, "title": clean_title, "digest_key": digest_key}
                )
                continue

            # Manual / context_rotation permanent successor (or user-starred/interacted clone): strip 🔥 after 3h and keep permanently!
            if not reinc_ts or (now_ts - reinc_ts) < badge_sec:
                continue
            inherit_star = bool(meta.get("inherit_star")) or is_kept
            final_title = apply_lifecycle_prefix(clean_title, star_char if inherit_star else "")
            if not dry_run:
                if host_supported and is_conversation_service_available():
                    try:
                        update_antigravity_conversation(aid, title=final_title, starred=True if inherit_star else None)
                    except Exception:
                        pass
                store.update_agent_lifecycle(
                    aid,
                    protected=inherit_star,
                    lifecycle_state="starred" if inherit_star else "normal",
                    reincarnated_at="",
                    thread_title=final_title,
                )
            out["phoenix_badges_cleared"].append({"agent_id": aid, "alias": agent["alias"], "new_title": final_title})

        # B. Temporary 🤖 incarnated workers after idle grace (default 30 min once completed & idle)
        for agent in agents:
            meta = agent.get("metadata") or {}
            if not isinstance(meta, dict):
                meta = {}
            if agent.get("lifecycle_state") != "ephemeral_worker" and meta.get("reincarnate_origin") != "ephemeral_worker":
                continue
            if agent.get("lifecycle_state") == "expired_worker":
                continue
            aid = agent["agent_id"]
            host_supported = _supports_host_sidebar(agent)
            ag_conv = _fetch_antigravity_conv_safe(aid) if (host_supported and not dry_run) else None
            cur_title = _resolve_effective_title(agent, ag_conv)
            clean_title = strip_lifecycle_prefixes(cur_title)
            markers = detect_title_markers(cur_title)
            ann = (ag_conv or {}).get("annotations") or {}
            run_state = str((ag_conv or {}).get("state", {}).get("runState") or "")
            is_kept = (
                bool(agent.get("protected"))
                or bool(ann.get("starred"))
                or bool(ann.get("pinned"))
                or markers["has_star"]
                or bool(meta.get("human_interacted"))
            )
            if is_kept:
                if not dry_run:
                    final_title = apply_lifecycle_prefix(
                        clean_title,
                        star_char if (bool(agent.get("protected")) or bool(ann.get("starred")) or markers["has_star"]) else "",
                    )
                    if host_supported and is_conversation_service_available():
                        try:
                            update_antigravity_conversation(aid, title=final_title)
                        except Exception:
                            pass
                    store.update_agent_lifecycle(
                        aid,
                        lifecycle_state="starred" if (bool(agent.get("protected")) or markers["has_star"]) else "normal",
                        thread_title=final_title,
                    )
                continue

            idle_min = max(1.0, float(meta.get("idle_delete_minutes") or default_worker_idle_min))
            last_ts = max(
                parse_iso_utc(str(agent.get("last_seen_at") or agent.get("created_at") or "")),
                parse_iso_utc(str((ag_conv or {}).get("state", {}).get("updateTime") or "")),
            )
            blockers = store.get_agent_blockers(aid)
            if (run_state and run_state != "RUN_STATE_IDLE") or blockers["active_locks"] > 0:
                continue
            if blockers["open_tasks"] > 0:
                # Guard: if a temporary worker has been RUN_STATE_IDLE & silent >= worker_stale_task_hours (default 24h),
                # auto-close its abandoned open/in_progress Board tasks so it never hangs in the sidebar permanently!
                stale_task_due = bool(last_ts and (now_ts - last_ts) >= stale_worker_task_sec)
                if not (force_all_idle or stale_task_due):
                    continue
                if not dry_run:
                    for t in store.list_tasks(limit=200):
                        if t.get("status") in ("open", "claimed", "in_progress", "blocked") and (
                            t.get("assigned_to") in (aid, f"@{agent['alias']}")
                            or t.get("claimed_by") in (aid, f"@{agent['alias']}")
                        ):
                            try:
                                store.update_task(
                                    t["task_id"],
                                    actor_id=aid,
                                    status="completed",
                                    result_summary=(
                                        (t.get("result_summary") or "").strip()
                                        or f"Auto-closed stale temporary worker task after idle timeout (>{stale_worker_task_sec/3600.0:g}h)."
                                    ),
                                )
                                out["stale_worker_tasks_closed"].append(t["task_id"])
                            except Exception:
                                pass
            if not force_all_idle and (not last_ts or (now_ts - last_ts) < idle_min * 60.0):
                continue

            digest_key = ""
            if not dry_run:
                if bool(getattr(cfg, "worker_snapshot_before_delete", True)):
                    digest_key = _snapshot_worker_digest_to_board(store, agent, clean_title=clean_title, kind="ephemeral_worker")
                if host_supported:
                    ok_del, err_del = _delete_or_archive_host_conv(aid, mode="delete", clean_title=clean_title)
                    if not ok_del:
                        out["delete_errors"].append({"agent_id": aid, "alias": agent["alias"], "kind": "ephemeral_worker", "error": err_del})
                        continue
                if purge_expired_rows:
                    if store.purge_ephemeral_agent(aid):
                        out["board_rows_purged"].append(aid)
                else:
                    store.remove_agent_from_channel("general", aid)
                    store.update_agent_lifecycle(
                        aid,
                        lifecycle_state="expired_worker",
                        archived_at=utc_now(),
                        thread_title=clean_title,
                        restore_status="completed",
                    )
            out["ephemeral_workers_cleaned"].append(
                {"agent_id": aid, "alias": agent["alias"], "title": clean_title, "digest_key": digest_key}
            )

        # B2. Reconcile orphaned 🤖 temporary workers still sitting in Antigravity sidebar after board.db purge.
        #     Safety invariant: only reconcile against the live Antigravity sidebar when operating on the
        #     canonical board.db (or when explicitly requested via reconcile_sidebar_orphans=True), so an
        #     isolated temp/staging BoardStore can NEVER treat live machine workers as orphaned!
        should_reconcile_orphans = (
            bool(reconcile_sidebar_orphans)
            if reconcile_sidebar_orphans is not None
            else (Path(store.db_path).resolve() == get_db_path().resolve())
        )
        if should_reconcile_orphans and is_conversation_service_available():
            try:
                live_convs = _list_all_ag_conversations(include_archived=False, max_pages=10, page_size=100, timeout=8.0)
            except Exception:
                live_convs = []
            for conv in live_convs:
                cid = str(conv.get("id") or "").strip()
                if not cid or cid in known_agent_ids:
                    continue
                ann = conv.get("annotations") or {}
                st = conv.get("state") or {}
                md = conv.get("metadata") or {}
                if ann.get("archived") or ann.get("starred") or ann.get("pinned"):
                    continue
                raw_title = str(ann.get("title") or st.get("summary") or "").strip()
                tags = {str(x).strip().lower() for x in (list(ann.get("tags") or []) + list(md.get("tags") or []))}
                is_worker_sidebar = any(raw_title.startswith(m) for m in WORKER_MARKERS) or ("ephemeral-worker" in tags)
                if not is_worker_sidebar:
                    continue
                if detect_title_markers(raw_title)["has_star"]:
                    continue
                run_state = str(st.get("runState") or "")
                if run_state and run_state != "RUN_STATE_IDLE":
                    continue
                upd_ts = parse_iso_utc(str(st.get("updateTime") or md.get("createTime") or ""))
                if not force_all_idle and (not upd_ts or (now_ts - upd_ts) < default_worker_idle_min * 60.0):
                    continue
                clean_title = strip_lifecycle_prefixes(raw_title) or cid[:12]
                digest_key = f"worker-digest:{cid}"
                if not dry_run:
                    if bool(getattr(cfg, "worker_snapshot_before_delete", True)) and not store.get_resource(digest_key):
                        t_path = _resolve_transcript_path(cid)
                        synth_agent = {
                            "agent_id": cid,
                            "alias": cid[:12],
                            "project_name": "",
                            "transcript_path": t_path,
                            "current_task": clean_title,
                            "metadata": {"reincarnate_origin": "ephemeral_worker"},
                        }
                        digest_key = _snapshot_worker_digest_to_board(store, synth_agent, clean_title=clean_title, kind="orphaned_sidebar_worker") or digest_key
                    ok_del, err_del = _delete_or_archive_host_conv(cid, mode="delete", clean_title=clean_title)
                    if not ok_del:
                        out["delete_errors"].append({"agent_id": cid, "alias": cid[:12], "kind": "orphaned_sidebar_worker", "error": err_del})
                        continue
                out["orphaned_sidebar_workers_cleaned"].append(
                    {"agent_id": cid, "title": clean_title, "digest_key": digest_key}
                )

        # C. Auto-purge aged expired_clone / expired_worker rows from board.db (>60m after expiry, or immediately if purge_expired_rows)
        for agent in agents:
            lc_state = str(agent.get("lifecycle_state") or "").strip().lower()
            if lc_state not in ("expired_clone", "expired_worker"):
                continue
            aid = agent["agent_id"]
            arch_ts = parse_iso_utc(str(agent.get("archived_at") or agent.get("last_seen_at") or ""))
            if not purge_expired_rows and arch_ts and (now_ts - arch_ts) < 3600.0:
                continue
            if not dry_run:
                if store.purge_ephemeral_agent(aid):
                    out["board_rows_purged"].append(aid)
            else:
                out["board_rows_purged"].append(aid)

        # D. Quietly reconcile stale 'active'/'busy' Antigravity threads that are RUN_STATE_IDLE with zero blockers -> 'idle'
        #    (prevents phantom zombie_active accumulation without spawning needless recovery threads!)
        stale_cutoff_sec = max(5.0, float(getattr(cfg, "interrupted_silent_minutes", 5.0))) * 60.0
        for agent in agents:
            aid = agent["agent_id"]
            if _is_synthetic_agent_id(aid):
                if str(agent.get("status") or "").lower() in ("active", "busy") and not dry_run:
                    store.update_agent_presence(aid, status="idle")
                    out["stale_active_reconciled"].append(aid)
                continue
            if not _supports_host_sidebar(agent):
                continue
            if str(agent.get("status") or "").strip().lower() not in ("active", "busy"):
                continue
            last_ts = parse_iso_utc(str(agent.get("last_seen_at") or agent.get("created_at") or ""))
            if not last_ts or (now_ts - last_ts) < max(stale_cutoff_sec, 600.0):
                continue
            blockers = store.get_agent_blockers(aid)
            if blockers["open_tasks"] > 0 or blockers["active_locks"] > 0 or blockers["pending_direct_messages"] > 0:
                continue
            if not is_conversation_service_available():
                continue
            ag_conv = _fetch_antigravity_conv_safe(aid)
            run_state = str((ag_conv or {}).get("state", {}).get("runState") or "")
            if ag_conv is None or (run_state == "RUN_STATE_IDLE") or bool((ag_conv.get("annotations") or {}).get("archived")):
                if not dry_run:
                    store.update_agent_presence(aid, status="idle")
                out["stale_active_reconciled"].append(aid)

    return out


def run_lifecycle_sweep(
    store: BoardStore,
    config_store: ConfigStore,
    *,
    dry_run: bool = False,
    include_delivery_sweep: bool = True,
) -> dict[str, Any]:
    """Run one safe rotating lifecycle pass.

    1. Prunes dead `#general` / channel broadcast deliveries for idle/archived threads (NEVER touches DMs/@mentions).
    2. Runs fast ephemeral cleanup (auto_dm/crash_recovery 🔥 clones, 🤖 workers, expired Board rows, stale active status).
    3. Self-heals missing ★ prefixes on starred threads & optionally recovers genuinely interrupted Antigravity tasks.
    4. ONLY when `rotating_archival_enabled` is True:
       - Marks eligible idle Antigravity threads (>= 28 days inactive) with 💀.
       - Archives eligible 💀-marked Antigravity threads past 7-day grace (`archived: true` in Antigravity + Board).
    """
    cfg = config_store.load()
    now_ts = time.time()
    star_char = (cfg.star_prefix or "★").strip() or "★"
    report: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "rotating_archival_enabled": bool(cfg.rotating_archival_enabled),
        "auto_restart_interrupted": bool(getattr(cfg, "auto_restart_interrupted", True)),
        "auto_rotate_bloated_context": bool(getattr(cfg, "auto_rotate_bloated_context", True)),
        "deliveries_expired": 0,
        "phoenix_badges_cleared": [],
        "ephemeral_clones_cleaned": [],
        "ephemeral_workers_cleaned": [],
        "orphaned_sidebar_workers_cleaned": [],
        "stale_worker_tasks_closed": [],
        "delete_errors": [],
        "board_rows_purged": [],
        "stale_active_reconciled": [],
        "stars_reconciled": [],
        "context_rotated": [],
        "interrupted_recovered": [],
        "marked_for_archive": [],
        "archived": [],
        "skipped_protected_or_ineligible": 0,
        "synced_manual_markers": [],
    }

    # 1. Always prune stale channel broadcast deliveries (decoupled from archival!)
    if include_delivery_sweep:
        if dry_run:
            report["deliveries_expired"] = store.count_stale_channel_deliveries(idle_hours=cfg.delivery_expire_idle_hours)
        else:
            report["deliveries_expired"] = store.sweep_stale_channel_deliveries(idle_hours=cfg.delivery_expire_idle_hours)

    # 2. Fast ephemeral cleanup (🔥 ephemeral clones, 🤖 workers, orphaned sidebar workers, manual 🔥 badge expiry, expired DB rows, stale active statuses)
    eph = cleanup_ephemeral_threads(store, config_store, dry_run=dry_run)
    report["phoenix_badges_cleared"] = eph["phoenix_badges_cleared"]
    report["ephemeral_clones_cleaned"] = eph["ephemeral_clones_cleaned"]
    report["ephemeral_workers_cleaned"] = eph["ephemeral_workers_cleaned"]
    report["orphaned_sidebar_workers_cleaned"] = eph["orphaned_sidebar_workers_cleaned"]
    report["stale_worker_tasks_closed"] = eph["stale_worker_tasks_closed"]
    report["delete_errors"] = eph["delete_errors"]
    report["board_rows_purged"] = eph["board_rows_purged"]
    report["stale_active_reconciled"] = eph["stale_active_reconciled"]

    agents = store.list_all_agents(include_subagents=False, include_offline=True)

    # 2b. Self-heal missing ★ prefix on starred/protected Antigravity threads (runs even if archival is OFF)
    ag_by_id: dict[str, dict[str, Any]] = {}
    if is_conversation_service_available():
        reconciled_ids: set[str] = set()
        try:
            for c in _list_all_ag_conversations(include_archived=False, max_pages=10, page_size=100, timeout=8.0):
                cid = str(c.get("id") or "").strip()
                if cid:
                    ag_by_id[cid] = c
        except Exception:
            ag_by_id = {}

        # Pass A: Board-starred Antigravity threads whose live sidebar title lacks ★
        for agent in agents:
            if not _supports_host_sidebar(agent):
                continue
            if not (bool(agent.get("protected")) or agent.get("lifecycle_state") == "starred"):
                continue
            if agent.get("reincarnated_at") or agent.get("status") == "archived":
                continue
            aid = agent["agent_id"]
            ag_conv = ag_by_id.get(aid)
            if ag_conv is None:
                # Only do an individual GetConversation lookup if local thread_title doesn't already have a star
                if detect_title_markers(str(agent.get("thread_title") or ""))["has_star"]:
                    continue
                ag_conv = _fetch_antigravity_conv_safe(aid)
            if not ag_conv:
                continue
            if (ag_conv.get("annotations") or {}).get("archived"):
                continue
            cur_title = _resolve_effective_title(agent, ag_conv)
            markers = detect_title_markers(cur_title)
            if markers["has_star"] or markers["has_phoenix"]:
                continue
            new_title = apply_lifecycle_prefix(cur_title, star_char)
            if not dry_run:
                try:
                    update_antigravity_conversation(aid, title=new_title, starred=True)
                    store.update_agent_lifecycle(
                        aid,
                        protected=True,
                        lifecycle_state="starred",
                        thread_title=new_title,
                    )
                except Exception:
                    continue
            reconciled_ids.add(aid)
            report["stars_reconciled"].append({"agent_id": aid, "alias": agent["alias"], "new_title": new_title, "source": "board_protected"})

        # Pass B: Antigravity-starred threads (annotations.starred=True) whose title lacks ★
        for cid, c in ag_by_id.items():
            if cid in reconciled_ids:
                continue
            ann = c.get("annotations") or {}
            if not ann.get("starred") or ann.get("archived"):
                continue
            st = c.get("state") or {}
            cur_title = str(ann.get("title") or st.get("summary") or "").strip()[:120]
            if not cur_title:
                continue
            markers = detect_title_markers(cur_title)
            if markers["has_star"] or markers["has_phoenix"]:
                continue
            new_title = apply_lifecycle_prefix(cur_title, star_char)
            if not dry_run:
                try:
                    update_antigravity_conversation(cid, title=new_title, starred=True)
                    if not store.get_agent(cid):
                        store.register_agent(
                            cid,
                            display_name=new_title,
                            client_type="antigravity",
                            status="idle",
                            reachability="hook_active",
                            auto_join_general=False,
                        )
                    store.update_agent_lifecycle(
                        cid,
                        protected=True,
                        lifecycle_state="starred",
                        thread_title=new_title,
                        antigravity_project_id=str((c.get("metadata") or {}).get("projectId") or ""),
                    )
                except Exception:
                    continue
            reconciled_ids.add(cid)
            report["stars_reconciled"].append({"agent_id": cid, "alias": cid[:12], "new_title": new_title, "source": "antigravity_starred"})

    # 2c. Compaction-driven successor rotation & graveyard retirement (ON by default; max 2 compactions)
    if bool(getattr(cfg, "auto_rotate_bloated_context", True)):
        rot = rotate_bloated_threads(store, config_store, dry_run=dry_run)
        report["context_rotated"] = rot.get("rotated") or rot.get("candidates") or []

    # 2d. Optional crash/restart recovery for interrupted Antigravity tasks (OFF by default)
    if bool(getattr(cfg, "auto_restart_interrupted", False)):
        rec = recover_interrupted_threads(store, config_store, dry_run=dry_run)
        report["interrupted_recovered"] = rec.get("recovered") or rec.get("candidates") or []

    # 3. Rotating archival (OFF by default — strictly Antigravity only!)
    if not cfg.rotating_archival_enabled:
        return report

    mark_after_sec = max(1.0, float(cfg.archive_mark_after_days)) * 86400.0
    grace_sec = max(0.5, float(cfg.archive_grace_days)) * 86400.0
    skull_char = (cfg.archive_mark_prefix or "💀").strip() or "💀"

    for agent in agents:
        if not _supports_host_sidebar(agent):
            continue
        if agent.get("status") == "archived" or agent.get("lifecycle_state") in ("archived", "retired_to_graveyard"):
            continue

        aid = agent["agent_id"]
        board_ts = parse_iso_utc(str(agent.get("last_seen_at") or agent.get("created_at") or ""))
        marked_ts = parse_iso_utc(str(agent.get("marked_for_archive_at") or ""))
        ag_conv = ag_by_id.get(aid)
        # Fast-path: skip live GetConversation RPC when thread is neither marked nor old enough for archival
        if ag_conv is None:
            if marked_ts <= 0 and (board_ts <= 0 or (now_ts - board_ts) < mark_after_sec):
                continue
            ag_conv = _fetch_antigravity_conv_safe(aid)

        # Sync any user-typed ⭐ or 💀 in Antigravity title
        if ag_conv:
            ag_title = _resolve_effective_title(agent, ag_conv)
            markers = detect_title_markers(ag_title)
            if markers["has_star"] and not agent.get("protected"):
                if not dry_run:
                    store.update_agent_lifecycle(
                        aid,
                        protected=True,
                        lifecycle_state="starred",
                        marked_for_archive_at="",
                        thread_title=ag_title,
                    )
                report["synced_manual_markers"].append({"agent_id": aid, "marker": "star"})
                continue
            if markers["has_skull"] and not agent.get("marked_for_archive_at"):
                if not dry_run:
                    store.update_agent_lifecycle(
                        aid,
                        lifecycle_state="marked_archive",
                        marked_for_archive_at=utc_now(),
                        thread_title=ag_title,
                    )
                report["synced_manual_markers"].append({"agent_id": aid, "marker": "skull"})
                continue

        check = evaluate_archive_eligibility(store, agent, ag_conv=ag_conv, settings=cfg)
        if not check["eligible"]:
            report["skipped_protected_or_ineligible"] += 1
            continue

        # Determine most recent activity timestamp across Board + Antigravity
        board_ts = parse_iso_utc(str(agent.get("last_seen_at") or agent.get("created_at") or ""))
        ag_ts = parse_iso_utc(str((ag_conv or {}).get("state", {}).get("updateTime") or ""))
        latest_ts = max(board_ts, ag_ts)

        marked_ts = parse_iso_utc(str(agent.get("marked_for_archive_at") or ""))

        # Case A: Already marked with 💀 — check if 7-day grace period elapsed (and no activity since mark!)
        if marked_ts > 0:
            if latest_ts > marked_ts + 60:
                # User/agent resumed the thread after it was marked — auto-rescue!
                if not dry_run:
                    mark_thread_for_archive(store, config_store, aid, mark=False)
                continue
            if (now_ts - marked_ts) >= grace_sec:
                if not dry_run:
                    if is_conversation_service_available():
                        try:
                            update_antigravity_conversation(aid, archived=True)
                        except Exception:
                            pass
                    store.update_agent_lifecycle(
                        aid,
                        lifecycle_state="archived",
                        archived_at=utc_now(),
                        restore_status="archived",
                    )
                    store.remove_agent_from_channel("general", aid)
                report["archived"].append({"agent_id": aid, "alias": agent["alias"], "title": check["title"]})
            continue

        # Case B: Not yet marked — check if inactive >= 28 days (4 weeks)
        if latest_ts > 0 and (now_ts - latest_ts) >= mark_after_sec:
            new_title = apply_lifecycle_prefix(strip_lifecycle_prefixes(check["title"]), skull_char)
            if not dry_run:
                if is_conversation_service_available():
                    try:
                        update_antigravity_conversation(aid, title=new_title)
                    except Exception:
                        pass
                store.update_agent_lifecycle(
                    aid,
                    lifecycle_state="marked_archive",
                    marked_for_archive_at=utc_now(),
                    thread_title=new_title,
                )
            report["marked_for_archive"].append({"agent_id": aid, "alias": agent["alias"], "new_title": new_title})

    return report


def _is_local_origin_agent(agent: dict[str, Any], local_machine: str) -> bool:
    meta = agent.get("metadata") or {}
    if isinstance(meta, dict) and bool(meta.get("git_sync_remote")):
        return False
    agent_mach = str(agent.get("machine_id") or "").strip()
    return (not agent_mach) or (agent_mach == local_machine)


def _is_local_origin_delivery(delivery: dict[str, Any], agent: dict[str, Any], local_machine: str) -> bool:
    if not _is_local_origin_agent(agent, local_machine):
        return False
    msg_origin = str(delivery.get("origin_machine") or "").strip()
    return (not msg_origin) or (msg_origin == local_machine)


def _is_running_state_stalled(
    ag_conv: dict[str, Any] | None,
    *,
    now_ts: float,
    stale_running_sec: float,
    ref_created_ts: float,
    agent_last_ts: float,
) -> bool:
    update_ts = parse_iso_utc(str((ag_conv or {}).get("state", {}).get("updateTime") or ""))
    if update_ts > 0:
        if ref_created_ts > 0 and update_ts <= ref_created_ts:
            return True
        return (now_ts - update_ts) >= stale_running_sec
    eff_ts = agent_last_ts or ref_created_ts
    if eff_ts <= 0:
        return False
    if ref_created_ts > 0 and eff_ts <= ref_created_ts:
        return True
    return (now_ts - eff_ts) >= stale_running_sec


def detect_interrupted_threads(
    store: BoardStore,
    config_store: ConfigStore,
    *,
    silent_minutes: float | None = None,
    recency_hours: float | None = None,
    from_restart: bool = False,
) -> list[dict[str, Any]]:
    """Detect threads/tasks that likely died mid-work or are UI-blocked on ask_question.

    Signals:
      - 'orphaned_in_progress_task': owns an in_progress/claimed task while silent >= silent_minutes & RUN_STATE_IDLE.
      - 'killed_standby': board status is standby (0-token listener died on restart) with waiting DMs or open tasks.
      - 'zombie_active': board status is active/busy, silent >= silent_minutes, and Antigravity runState == RUN_STATE_IDLE
        — for Antigravity, ONLY triggers when the thread actually has unfinished work (open tasks/locks/unread DMs)
        OR when `from_restart=True` and it was genuinely active within the last 30 minutes.
      - 'ui_blocked_require_ack_sla' / 'require_ack_sla_breached': local thread has an un-ACKed `require_ack=True`
        (or urgent) DM/@mention older than `ack_sla_seconds` (90s) on `origin_machine == local_machine` AND
        `state.updateTime` has not progressed past `created_at` or `stale_running_seconds` (90s).

    Never flags synthetic IDs (`agent-default`), ephemeral clones/workers, healthy actively-updating
    running threads, cross-machine threads for local spawn, archived/missing Antigravity conversations,
    or threads that already hit the max recovery attempt cap.
    """
    cfg = config_store.load()
    min_silent_sec = max(1.0, float(silent_minutes if silent_minutes is not None else getattr(cfg, "interrupted_silent_minutes", 5.0))) * 60.0
    max_age_sec = max(1.0, float(recency_hours if recency_hours is not None else getattr(cfg, "interrupted_recency_hours", 24.0))) * 3600.0
    max_attempts = max(1, int(getattr(cfg, "interrupted_max_attempts", 2)))
    ack_sla_sec = max(10.0, float(getattr(cfg, "ack_sla_seconds", 90.0)))
    stale_running_sec = max(10.0, float(getattr(cfg, "stale_running_seconds", 90.0)))
    local_machine = socket.gethostname()
    now_ts = time.time()

    # Map agent_id -> active in_progress/claimed tasks
    in_prog_by_agent: dict[str, list[dict[str, Any]]] = {}
    for t in store.list_tasks(limit=200):
        if t.get("status") in ("in_progress", "claimed"):
            owner = t.get("claimed_by") or t.get("assigned_to") or ""
            if owner:
                in_prog_by_agent.setdefault(owner, []).append(t)

    agents = store.list_all_agents(include_subagents=False, include_offline=True)
    findings: list[dict[str, Any]] = []
    bridge_up = is_conversation_service_available()

    for agent in agents:
        aid = agent["agent_id"]
        if _is_synthetic_agent_id(aid):
            continue
        client = str(agent.get("client_type") or "").strip().lower()
        if client == "human":
            continue
        status = str(agent.get("status") or "").strip().lower()
        if status in ("archived", "completed", "offline"):
            continue
        # Never crash-recover an ephemeral clone, temporary worker, or previous recovery clone!
        if _is_ephemeral_agent(agent):
            continue

        meta = agent.get("metadata") or {}
        if not isinstance(meta, dict):
            meta = {}
        attempts = int(meta.get("recovery_attempts") or 0)
        if attempts >= max_attempts:
            continue
        last_rec_ts = parse_iso_utc(str(meta.get("last_recovery_at") or ""))
        if last_rec_ts and (now_ts - last_rec_ts) < 1800.0:
            continue

        is_local_agent = _is_local_origin_agent(agent, local_machine)
        raw_sla = store.list_unacked_require_ack_deliveries(
            recipient_id=aid,
            min_age_seconds=ack_sla_sec,
            include_urgent=True,
            include_escalated=False,
        )
        local_sla_breaches = [d for d in raw_sla if _is_local_origin_delivery(d, agent, local_machine)]

        last_ts = parse_iso_utc(str(agent.get("last_seen_at") or agent.get("created_at") or ""))
        if not last_ts and not local_sla_breaches:
            continue
        silent_sec = (now_ts - last_ts) if last_ts else max((float(d.get("age_seconds") or 0.0) for d in local_sla_breaches), default=0.0)
        if not local_sla_breaches:
            if silent_sec < min_silent_sec or silent_sec > max_age_sec:
                continue
        else:
            oldest_age = max(float(d.get("age_seconds") or 0.0) for d in local_sla_breaches)
            if oldest_age > max_age_sec:
                continue

        agent_tasks = in_prog_by_agent.get(aid) or []
        blockers = store.get_agent_blockers(aid)
        host_supported = _supports_host_sidebar(agent)
        has_unfinished_work = bool(
            agent_tasks
            or blockers["open_tasks"] > 0
            or blockers["active_locks"] > 0
            or blockers["pending_direct_messages"] > 0
            or local_sla_breaches
        )

        signals: list[str] = []
        if status in ("active", "busy"):
            if not host_supported:
                # Non-Antigravity hosts (Codex/Claude) are advisory report-only
                signals.append("zombie_active")
            elif has_unfinished_work or (from_restart and silent_sec <= 1800.0):
                signals.append("zombie_active")
        if status == "standby" and (blockers["pending_direct_messages"] > 0 or blockers["open_tasks"] > 0):
            signals.append("killed_standby")
        if agent_tasks:
            signals.append(f"orphaned_in_progress_task:{len(agent_tasks)}")
        if local_sla_breaches:
            signals.append("require_ack_sla_breached")

        if not signals:
            continue

        blocked_classification = ""
        ag_conv = _fetch_antigravity_conv_safe(aid) if host_supported else None
        if host_supported and bridge_up:
            # Must actually exist in Antigravity (prevents recovering deleted threads or phantom test IDs)
            if ag_conv is None:
                continue
            if (ag_conv.get("annotations") or {}).get("archived"):
                continue
            run_state = str((ag_conv.get("state") or {}).get("runState") or "")
            if run_state and run_state != "RUN_STATE_IDLE":
                # Check if an un-ACKed require_ack SLA breach has stalled updateTime (e.g. ask_question modal)
                stalled_running = False
                if local_sla_breaches:
                    for b in local_sla_breaches:
                        b_ts = parse_iso_utc(str(b.get("created_at") or b.get("message_created_at") or ""))
                        if _is_running_state_stalled(
                            ag_conv,
                            now_ts=now_ts,
                            stale_running_sec=stale_running_sec,
                            ref_created_ts=b_ts,
                            agent_last_ts=last_ts,
                        ):
                            stalled_running = True
                            break
                if not stalled_running:
                    # Still genuinely running & making progress in Antigravity! Not frozen.
                    continue
                blocked_classification = "ui_blocked"
                if "ui_blocked_require_ack_sla" not in signals:
                    signals.append("ui_blocked_require_ack_sla")

        findings.append(
            {
                "agent_id": aid,
                "alias": agent["alias"],
                "title": _resolve_effective_title(agent, ag_conv),
                "client_type": client,
                "project_name": agent.get("project_name", ""),
                "origin_machine": agent.get("machine_id") or local_machine,
                "is_local_machine": is_local_agent,
                "status": status,
                "silent_minutes": round(silent_sec / 60.0, 1),
                "signals": signals,
                "blocked_classification": blocked_classification,
                "unacked_sla_deliveries": local_sla_breaches,
                "in_progress_tasks": [{"task_id": t["task_id"], "title": t["title"], "status": t["status"]} for t in agent_tasks],
                "pending_direct_messages": blockers["pending_direct_messages"],
                "recovery_attempts": attempts,
                "can_auto_recover": host_supported and is_local_agent,
                "current_task": agent.get("current_task", ""),
            }
        )

    findings.sort(key=lambda x: (len(x["in_progress_tasks"]), x["pending_direct_messages"], -x["silent_minutes"]), reverse=True)
    return findings


def recover_interrupted_threads(
    store: BoardStore,
    config_store: ConfigStore,
    *,
    dry_run: bool = True,
    agent_ids: list[str] | None = None,
    exclude_agent_ids: list[str] | None = None,
    silent_minutes: float | None = None,
    recency_hours: float | None = None,
    model: str = "",
    from_restart: bool = False,
) -> dict[str, Any]:
    """Detect and optionally restart interrupted Antigravity tasks/threads after a crash or server restart.

    Serialized by `_RECOVERY_LOCK` + atomic SQLite reincarnation slots so concurrent restart hooks
    or sweeps can NEVER spawn duplicate 🔥 recovery successors for the same thread.
    """
    if dry_run:
        candidates = detect_interrupted_threads(
            store,
            config_store,
            silent_minutes=silent_minutes,
            recency_hours=recency_hours,
            from_restart=from_restart,
        )
        if agent_ids:
            wanted = {store.resolve_agent_id(x) or x for x in agent_ids if x}
            candidates = [c for c in candidates if c["agent_id"] in wanted or c["alias"] in wanted]
        if exclude_agent_ids:
            excluded = {store.resolve_agent_id(x) or x for x in exclude_agent_ids if x}
            candidates = [c for c in candidates if c["agent_id"] not in excluded and c["alias"] not in excluded]
        return {
            "status": "dry_run",
            "count": len(candidates),
            "recoverable_count": sum(1 for c in candidates if c["can_auto_recover"]),
            "candidates": candidates,
            "note": "Review interrupted threads and pass dry_run=False to spawn ephemeral 🔥 recovery successors for Antigravity threads (non-Antigravity hosts are reported only, never surprised).",
        }

    with _RECOVERY_LOCK:
        candidates = detect_interrupted_threads(
            store,
            config_store,
            silent_minutes=silent_minutes,
            recency_hours=recency_hours,
            from_restart=from_restart,
        )
        if agent_ids:
            wanted = {store.resolve_agent_id(x) or x for x in agent_ids if x}
            candidates = [c for c in candidates if c["agent_id"] in wanted or c["alias"] in wanted]
        if exclude_agent_ids:
            excluded = {store.resolve_agent_id(x) or x for x in exclude_agent_ids if x}
            candidates = [c for c in candidates if c["agent_id"] not in excluded and c["alias"] not in excluded]

        recovered: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        now = utc_now()

        for c in candidates:
            aid = c["agent_id"]
            if not c["can_auto_recover"]:
                reason = "cross_machine_boundary" if not c.get("is_local_machine", True) else f"host_not_supported:{c['client_type']}"
                skipped.append({"agent_id": aid, "alias": c["alias"], "reason": reason})
                continue
            is_ui_blocked = bool(
                c.get("blocked_classification") == "ui_blocked"
                or "ui_blocked_require_ack_sla" in c["signals"]
                or "require_ack_sla_breached" in c["signals"]
            )
            sla_dels = c.get("unacked_sla_deliveries") or []
            primary_dm = sla_dels[0] if sla_dels else None
            task_summary = "; ".join(f"{t['task_id']}: {t['title']}" for t in c["in_progress_tasks"])
            if is_ui_blocked:
                reason_parts = [BLOCKED_ASK_QUESTION_NOTE, f"Signals: {', '.join(c['signals'])}."]
            else:
                reason_parts = [f"Crash/restart recovery ({', '.join(c['signals'])}; silent {c['silent_minutes']}m)."]
            if task_summary:
                reason_parts.append(f"Resume in-progress task(s): {task_summary}.")
            if c.get("current_task"):
                reason_parts.append(f"Last active work: {c['current_task'][:180]}.")
            if not is_ui_blocked:
                reason_parts.append("Verify whether work is already complete first; if unfinished, read the tail of the predecessor transcript_path to pick up cleanly.")

            try:
                res = reincarnate_thread(
                    store,
                    config_store,
                    aid,
                    reason=" ".join(reason_parts),
                    dm_message=primary_dm,
                    model=model,
                    origin="blocked_ack_escalation" if is_ui_blocked else "crash_recovery",
                )
                if res.get("status") == "reincarnated":
                    new_id = res["successor_id"]
                    for b in sla_dels:
                        try:
                            store.mark_delivery_ack_sla_escalated(b["message_id"], aid, successor_id=new_id, escalated_at=now)
                        except Exception:
                            pass
                    for t in c["in_progress_tasks"]:
                        try:
                            store.update_task(t["task_id"], actor_id=new_id, assigned_to=new_id, claimed_by=new_id)
                        except Exception:
                            pass
                    old_ag = store.get_agent(aid) or {}
                    old_meta = dict(old_ag.get("metadata") or {})
                    old_meta["recovery_attempts"] = int(old_meta.get("recovery_attempts") or 0) + 1
                    old_meta["last_recovery_at"] = now
                    old_meta["recovered_by_successor"] = new_id
                    if is_ui_blocked:
                        old_meta["ack_sla_escalated_at"] = now
                    store.register_agent(aid, status="idle", metadata=old_meta, auto_join_general=False)
                    recovered.append({**res, "signals": c["signals"], "transferred_tasks": [t["task_id"] for t in c["in_progress_tasks"]]})
                else:
                    skipped.append({"agent_id": aid, "alias": c["alias"], "reason": res.get("status"), "detail": res.get("reason", "")})
            except Exception as exc:
                skipped.append({"agent_id": aid, "alias": c["alias"], "reason": "error", "detail": str(exc)})

        return {
            "status": "recovered",
            "recovered_count": len(recovered),
            "skipped_count": len(skipped),
            "recovered": recovered,
            "skipped": skipped,
        }


def run_ack_sla_watchdog(
    store: BoardStore,
    config_store: ConfigStore,
    *,
    dry_run: bool = False,
    sla_seconds: float | None = None,
    stale_running_seconds: float | None = None,
    model: str = "",
    force: bool = False,
) -> dict[str, Any]:
    """Periodic fast watchdog (30s-45s) for un-ACKed require_ack/urgent DMs & @mentions.

    - Checks `state IN ('pending', 'delivered')` (covering `hooks.py:266` pre-ACK delivery marking).
    - Enforces STRICT machine-local boundary (`origin_machine == local_machine` and local agent).
    - Inspects Antigravity `GetConversation` (`runState` + `state.updateTime` staleness):
      healthy running threads with fresh `updateTime` are NEVER interrupted;
      stalled running threads are classified as `ui_blocked` and trigger at most ONE
      guarded continuation (`origin="blocked_ack_escalation"`) protected by `_RECOVERY_LOCK`,
      `try_claim_reincarnation_slot`, loop-depth cap, and per-message `ack_sla_escalated_at` stamp.
    """
    cfg = config_store.load()
    if not force and not bool(getattr(cfg, "auto_escalate_blocked_ack", True)):
        return {
            "status": "disabled",
            "dry_run": bool(dry_run),
            "auto_escalate_blocked_ack": False,
            "escalated_count": 0,
            "escalated": [],
            "skipped": [],
        }

    sla_sec = max(10.0, float(sla_seconds if sla_seconds is not None else getattr(cfg, "ack_sla_seconds", 90.0)))
    stale_sec = max(10.0, float(stale_running_seconds if stale_running_seconds is not None else getattr(cfg, "stale_running_seconds", 90.0)))
    local_machine = socket.gethostname()
    bridge_up = is_conversation_service_available()

    def _run_pass() -> dict[str, Any]:
        now_ts = time.time()
        now_iso = utc_now()
        breaches = store.list_unacked_require_ack_deliveries(
            min_age_seconds=sla_sec,
            include_urgent=True,
            include_escalated=False,
        )
        by_recipient: dict[str, list[dict[str, Any]]] = {}
        for b in breaches:
            by_recipient.setdefault(str(b["recipient_id"]), []).append(b)

        candidates: list[dict[str, Any]] = []
        escalated: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        for rec_id, items in by_recipient.items():
            agent = store.get_agent(rec_id)
            if not agent:
                skipped.append({"agent_id": rec_id, "reason": "unknown_agent"})
                continue
            if _is_synthetic_agent_id(rec_id) or str(agent.get("client_type") or "").lower() == "human":
                skipped.append({"agent_id": rec_id, "alias": agent.get("alias", ""), "reason": "synthetic_or_human"})
                continue
            if str(agent.get("status") or "").lower() in ("archived", "completed"):
                skipped.append({"agent_id": rec_id, "alias": agent.get("alias", ""), "reason": "archived_or_completed"})
                continue
            if _is_ephemeral_agent(agent):
                skipped.append({"agent_id": rec_id, "alias": agent.get("alias", ""), "reason": "ephemeral_target"})
                continue

            local_items = [b for b in items if _is_local_origin_delivery(b, agent, local_machine)]
            if not local_items:
                skipped.append({"agent_id": rec_id, "alias": agent.get("alias", ""), "reason": "cross_machine_boundary"})
                continue

            host_supported = _supports_host_sidebar(agent)
            ag_conv = _fetch_antigravity_conv_safe(rec_id) if (host_supported and bridge_up) else None
            last_ts = parse_iso_utc(str(agent.get("last_seen_at") or agent.get("created_at") or ""))
            primary = local_items[0]
            b_ts = parse_iso_utc(str(primary.get("created_at") or primary.get("message_created_at") or ""))
            classification = "idle_unacked_sla"

            if host_supported and bridge_up:
                if ag_conv is None or (ag_conv.get("annotations") or {}).get("archived"):
                    skipped.append({"agent_id": rec_id, "alias": agent.get("alias", ""), "reason": "not_found_or_archived"})
                    continue
                run_state = str((ag_conv.get("state") or {}).get("runState") or "")
                if run_state and run_state != "RUN_STATE_IDLE":
                    if not _is_running_state_stalled(
                        ag_conv,
                        now_ts=now_ts,
                        stale_running_sec=stale_sec,
                        ref_created_ts=b_ts,
                        agent_last_ts=last_ts,
                    ):
                        skipped.append({"agent_id": rec_id, "alias": agent.get("alias", ""), "reason": "running_fresh_update_time", "run_state": run_state})
                        continue
                    classification = "ui_blocked"
                else:
                    if last_ts > b_ts and (now_ts - last_ts) < stale_sec:
                        skipped.append({"agent_id": rec_id, "alias": agent.get("alias", ""), "reason": "recent_agent_activity"})
                        continue
                    classification = "idle_unacked_sla"

            if dry_run:
                candidates.append(
                    {
                        "agent_id": rec_id,
                        "alias": agent.get("alias", ""),
                        "classification": classification,
                        "can_auto_recover": host_supported,
                        "message_ids": [b["message_id"] for b in local_items],
                        "oldest_age_seconds": primary.get("age_seconds", 0.0),
                    }
                )
                continue

            def _notify_sender(succ_id: str, note_text: str) -> None:
                sid = str(primary.get("sender_id") or "").strip()
                if not sid or _is_synthetic_agent_id(sid):
                    return
                s_ag = store.get_agent(sid)
                if not s_ag or _is_ephemeral_agent(s_ag):
                    return
                try:
                    store.send_message(
                        sender_id="system",
                        scope="dm",
                        recipient_id=sid,
                        subject=f"ACK SLA Breach ({primary['message_id']} -> @{agent.get('alias', rec_id)})",
                        body=note_text,
                        priority="normal",
                        wake_policy="queue",
                        metadata={"ack_sla_breach": True, "original_message_id": primary["message_id"], "successor_id": succ_id},
                    )
                except Exception:
                    pass

            if not host_supported:
                for b in local_items:
                    store.mark_delivery_ack_sla_escalated(b["message_id"], rec_id, successor_id="", escalated_at=now_iso)
                _notify_sender(
                    "",
                    f"Message {primary['message_id']} to @{agent.get('alias', rec_id)} ({agent.get('client_type')}) remained un-ACKed past {sla_sec:g}s; non-Antigravity host cannot be auto-reincarnated locally.",
                )
                skipped.append({"agent_id": rec_id, "alias": agent.get("alias", ""), "reason": f"host_not_supported:{agent.get('client_type')}"})
                continue

            if not bridge_up:
                skipped.append({"agent_id": rec_id, "alias": agent.get("alias", ""), "reason": "bridge_unavailable"})
                continue

            reason_txt = (
                f"{classification}: un-ACKed delivery {primary['message_id']} "
                f"({primary.get('age_seconds', 0)}s >= {sla_sec:g}s). {BLOCKED_ASK_QUESTION_NOTE}"
            )
            res = reincarnate_thread(
                store,
                config_store,
                rec_id,
                dm_message=primary,
                reason=reason_txt,
                model=model,
                origin="blocked_ack_escalation",
            )
            if res.get("status") == "reincarnated":
                succ_id = res["successor_id"]
                for b in local_items:
                    store.mark_delivery_ack_sla_escalated(b["message_id"], rec_id, successor_id=succ_id, escalated_at=now_iso)
                old_ag = store.get_agent(rec_id) or {}
                old_meta = dict(old_ag.get("metadata") or {})
                old_meta["ack_sla_escalated_at"] = now_iso
                old_meta["ack_sla_successor_id"] = succ_id
                store.register_agent(rec_id, metadata=old_meta, auto_join_general=False)
                _notify_sender(
                    succ_id,
                    f"Target @{agent.get('alias', rec_id)} was {classification} (un-ACKed {primary['message_id']} > {sla_sec:g}s). Spawned guarded continuation successor {succ_id}.",
                )
                escalated.append(
                    {
                        **res,
                        "classification": classification,
                        "message_ids": [b["message_id"] for b in local_items],
                    }
                )
            elif res.get("status") in ("already_reincarnated_recently", "blocked_loop_guard", "blocked_ephemeral_target"):
                succ_id = str(res.get("successor_id") or "")
                for b in local_items:
                    store.mark_delivery_ack_sla_escalated(b["message_id"], rec_id, successor_id=succ_id, escalated_at=now_iso)
                skipped.append({"agent_id": rec_id, "alias": agent.get("alias", ""), "reason": res.get("status"), "successor_id": succ_id})
            else:
                skipped.append({"agent_id": rec_id, "alias": agent.get("alias", ""), "reason": res.get("status"), "detail": res.get("reason", "")})

        if dry_run:
            return {
                "status": "dry_run",
                "dry_run": True,
                "sla_seconds": sla_sec,
                "stale_running_seconds": stale_sec,
                "candidate_count": len(candidates),
                "candidates": candidates,
                "skipped": skipped,
            }
        return {
            "status": "checked",
            "dry_run": False,
            "sla_seconds": sla_sec,
            "stale_running_seconds": stale_sec,
            "escalated_count": len(escalated),
            "skipped_count": len(skipped),
            "escalated": escalated,
            "skipped": skipped,
        }

    if dry_run:
        return _run_pass()
    with _RECOVERY_LOCK:
        return _run_pass()


_SECRET_LINE_TOKENS = (
    "sk-",
    "ghp_",
    "rsh_",
    "AIza",
    "x-antigravity-csrf-token",
    "SAPISID",
    "__Secure-3PAPISID",
    "BEGIN PRIVATE KEY",
)


def _scrub_secret_text(text: str) -> str:
    if not text:
        return ""
    lines = []
    for ln in text.splitlines():
        if any(tok in ln for tok in _SECRET_LINE_TOKENS):
            lines.append("[redacted line containing potential secret/token]")
        else:
            lines.append(ln)
    return "\n".join(lines)


def _resolve_transcript_path(agent_id: str, transcript_path: str = "") -> str:
    """Resolve the best readable compact transcript.jsonl path for an Antigravity conversation."""
    raw = (transcript_path or "").strip()
    if raw:
        p = Path(raw).expanduser()
        if p.name == "transcript_full.jsonl":
            compact_sibling = p.with_name("transcript.jsonl")
            if compact_sibling.is_file():
                return str(compact_sibling)
        if p.is_file():
            return str(p)
    aid = (agent_id or "").strip()
    if aid and "/" not in aid and "\\" not in aid and ".." not in aid:
        brain_root = Path(
            os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or (Path.home() / ".gemini" / "antigravity")
        ).expanduser() / "brain" / aid / ".system_generated" / "logs"
        for fname in ("transcript.jsonl", "transcript_full.jsonl"):
            cand = brain_root / fname
            if cand.is_file():
                return str(cand)
    return raw


def inspect_transcript_compactions(
    transcript_path: str = "",
    *,
    agent_id: str = "",
    max_checkpoint_chars: int = 6000,
) -> dict[str, Any]:
    """Fast streaming count of Antigravity CHECKPOINT compactions in a thread's transcript.jsonl.

    Uses a lightweight substring pre-filter (`'"CHECKPOINT"' in line`) so even a 100 MB transcript
    scans in ~100ms with constant memory. Extracts the latest compaction summary verbatim (scrubbed)
    so a retiring thread's designated successor receives full distilled state.
    """
    resolved = _resolve_transcript_path(agent_id, transcript_path)
    result: dict[str, Any] = {
        "transcript_path": resolved,
        "transcript_full_path": "",
        "exists": False,
        "file_size_bytes": 0,
        "line_count": 0,
        "compaction_count": 0,
        "last_checkpoint_at": "",
        "last_checkpoint_line": 0,
        "last_checkpoint_content": "",
    }
    if not resolved:
        return result
    p = Path(resolved)
    if not p.is_file():
        return result

    full_sib = p.with_name("transcript_full.jsonl")
    result["exists"] = True
    result["transcript_full_path"] = str(full_sib) if full_sib.is_file() else str(p)
    try:
        result["file_size_bytes"] = int(p.stat().st_size)
    except OSError:
        pass

    compaction_count = 0
    last_ck_at = ""
    last_ck_line = 0
    last_ck_content = ""
    line_num = 0
    try:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for line_num, raw_line in enumerate(fh, start=1):
                if '"CHECKPOINT"' not in raw_line:
                    continue
                try:
                    obj = json.loads(raw_line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                if str(obj.get("type") or "").strip().upper() != "CHECKPOINT":
                    continue
                compaction_count += 1
                last_ck_at = str(obj.get("created_at") or "")
                last_ck_line = line_num
                content = obj.get("content")
                if isinstance(content, str) and content.strip():
                    last_ck_content = content.strip()
    except OSError:
        return result

    if last_ck_content:
        last_ck_content = _scrub_secret_text(last_ck_content)
        if len(last_ck_content) > max_checkpoint_chars:
            last_ck_content = last_ck_content[: max_checkpoint_chars - 24].rstrip() + "\n\n*(checkpoint truncated)*"

    result["line_count"] = line_num
    result["compaction_count"] = compaction_count
    result["last_checkpoint_at"] = last_ck_at
    result["last_checkpoint_line"] = last_ck_line
    result["last_checkpoint_content"] = last_ck_content
    return result


def _extract_post_checkpoint_turns(
    transcript_path: str,
    *,
    after_line: int = 0,
    max_turns: int = 24,
    max_chars: int = 5500,
) -> str:
    """Extract the most recent user/planner turns after the last CHECKPOINT so post-compaction work is preserved."""
    if not transcript_path:
        return ""
    p = Path(transcript_path)
    if not p.is_file():
        return ""
    entries: list[str] = []
    try:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for idx, raw_line in enumerate(fh, start=1):
                if idx <= after_line:
                    continue
                if '"USER_INPUT"' not in raw_line and '"PLANNER_RESPONSE"' not in raw_line and '"user"' not in raw_line and '"assistant"' not in raw_line:
                    continue
                try:
                    obj = json.loads(raw_line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                typ = str(obj.get("type") or obj.get("role") or "").strip().upper()
                if typ not in ("USER_INPUT", "PLANNER_RESPONSE", "USER", "ASSISTANT"):
                    continue
                text = ""
                for key in ("content", "text", "message", "summary"):
                    val = obj.get(key)
                    if isinstance(val, str) and val.strip():
                        text = val.strip()
                        break
                if not text:
                    continue
                text = _scrub_secret_text(text)
                clean = " ".join(text.split())
                if len(clean) > 360:
                    clean = clean[:357].rstrip() + "..."
                entries.append(f"- **{typ}**: {clean}")
    except OSError:
        return ""

    if not entries:
        return ""
    tail = entries[-max_turns:]
    out = "\n".join(tail)
    if len(out) > max_chars:
        out = out[: max_chars - 24].rstrip() + "\n\n*(recent turns truncated)*"
    return out


def _build_and_save_successor_brief(
    store: BoardStore,
    agent: dict[str, Any],
    *,
    compaction_info: dict[str, Any],
    clean_title: str,
    knowledge_summary: str = "",
    generation: int = 1,
) -> tuple[str, str]:
    """Persist a permanent FTS5-searchable successor handover brief in board.db and return (resource_key, content)."""
    aid = agent["agent_id"]
    resource_key = f"successor-brief:{aid}"
    meta = agent.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}

    open_tasks = [
        t
        for t in store.list_tasks(limit=200)
        if t.get("status") in ("open", "claimed", "in_progress", "blocked")
        and (
            t.get("assigned_to") in (aid, f"@{agent.get('alias', '')}")
            or t.get("claimed_by") in (aid, f"@{agent.get('alias', '')}")
        )
    ]
    board_msgs = store.list_messages_page(limit=200).get("messages") or []
    related_msgs = [
        m
        for m in board_msgs
        if m.get("sender_id") == aid or m.get("recipient_id") == aid
    ][-10:]
    recent_turns = _extract_post_checkpoint_turns(
        str(compaction_info.get("transcript_path") or ""),
        after_line=int(compaction_info.get("last_checkpoint_line") or 0),
    )

    lines = [
        f"# Successor Knowledge Handover — {clean_title} (Gen {generation} → Gen {generation + 1})",
        "",
        f"- **Retired Predecessor**: `{aid}` (`@{agent.get('alias', '')}`)",
        f"- **Compactions at Retirement**: `{int(compaction_info.get('compaction_count') or 0)}`",
        f"- **Project**: {agent.get('project_name') or 'N/A'}",
        f"- **Workspace**: {agent.get('workspace_path') or 'N/A'}",
        f"- **Role / Bio**: {agent.get('role') or agent.get('bio') or agent.get('summary') or 'N/A'}",
        f"- **Last Active Task**: {agent.get('current_task') or 'N/A'}",
        f"- **Retired At**: {utc_now()}",
    ]
    if compaction_info.get("transcript_path"):
        lines.append(f"- **Predecessor Compact Transcript**: `{compaction_info['transcript_path']}`")
    if compaction_info.get("transcript_full_path") and compaction_info["transcript_full_path"] != compaction_info.get("transcript_path"):
        lines.append(f"- **Predecessor Full Transcript**: `{compaction_info['transcript_full_path']}`")

    if (knowledge_summary or "").strip():
        lines.extend(["", "## Predecessor Self-Distilled Knowledge Summary", _scrub_secret_text(knowledge_summary.strip())])

    if compaction_info.get("last_checkpoint_content"):
        lines.extend(["", "## Latest Context Checkpoint State", str(compaction_info["last_checkpoint_content"])])

    if recent_turns:
        lines.extend(["", "## Recent Post-Checkpoint Turns", recent_turns])

    if open_tasks:
        lines.extend(["", "## Transferred Open / In-Progress Tasks"])
        for t in open_tasks:
            lines.append(f"- `{t['task_id']}` [{t['status']}]: **{t['title']}** — {str(t.get('description') or '')[:220]}")

    if related_msgs:
        lines.extend(["", "## Recent Board Correspondence"])
        for m in related_msgs:
            subj = f" — {m['subject']}" if m.get("subject") else ""
            lines.append(f"- `{m['created_at']}` **@{m['sender_alias']}**{subj}: {str(m.get('body') or '')[:320]}")

    content = "\n".join(lines)
    try:
        store.post_resource(
            resource_key,
            content,
            namespace="successor_handovers",
            title=f"Successor Brief: {clean_title} (Gen {generation})",
            author_agent_id=aid,
            project_name=str(agent.get("project_name") or ""),
            tags=["successor-brief", "context-rotation", agent.get("project_name") or "general"],
            metadata={
                "predecessor_agent_id": aid,
                "predecessor_alias": agent.get("alias", ""),
                "clean_title": clean_title,
                "generation": generation,
                "compaction_count": int(compaction_info.get("compaction_count") or 0),
                "transcript_path": str(compaction_info.get("transcript_path") or ""),
                "transcript_full_path": str(compaction_info.get("transcript_full_path") or ""),
            },
        )
    except Exception:
        pass
    return (resource_key, content)


def retire_thread_to_successor(
    store: BoardStore,
    config_store: ConfigStore,
    agent_id: str,
    *,
    knowledge_summary: str = "",
    reason: str = "",
    model: str = "",
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Designate a fresh permanent successor with full access to the predecessor's knowledge,
    transfer channels/subscriptions/tasks/unread DMs/custom @alias, and retire the bloated
    predecessor to the Antigravity graveyard (`💀` + archived, preserving its full transcript on disk).
    """
    cfg = config_store.load()
    max_compactions = max(1, int(getattr(cfg, "context_rotate_max_compactions", 2)))
    if _is_synthetic_agent_id(agent_id):
        return {"status": "invalid_agent_id", "agent_id": agent_id, "reason": "Refusing to rotate synthetic agent_id."}

    agent = store.get_agent(agent_id)
    if not agent:
        raise ValueError(f"Unknown agent/thread '{agent_id}'.")

    aid = agent["agent_id"]
    if not _supports_host_sidebar(agent):
        return {
            "status": "unsupported_host",
            "agent_id": aid,
            "alias": agent["alias"],
            "reason": f"Context rotation succession is only supported for Antigravity threads (target is '{agent.get('client_type')}').",
        }
    if _is_ephemeral_agent(agent):
        return {
            "status": "blocked_ephemeral_target",
            "agent_id": aid,
            "alias": agent["alias"],
            "reason": "Ephemeral workers/clones self-delete on idle rather than spawning permanent successors.",
        }
    lc_state = str(agent.get("lifecycle_state") or "").strip().lower()
    if lc_state in ("retired_to_graveyard", "archived") or str(agent.get("status") or "").strip().lower() == "archived":
        return {
            "status": "already_retired",
            "agent_id": aid,
            "alias": agent["alias"],
            "reason": "Thread is already retired/archived.",
        }

    meta = dict(agent.get("metadata") or {}) if isinstance(agent.get("metadata"), dict) else {}
    if meta.get("retired_to_successor_id"):
        return {
            "status": "already_retired",
            "agent_id": aid,
            "alias": agent["alias"],
            "successor_id": meta["retired_to_successor_id"],
        }

    comp_info = inspect_transcript_compactions(str(agent.get("transcript_path") or ""), agent_id=aid)
    comp_count = int(comp_info.get("compaction_count") or 0)
    if not force and comp_count < max_compactions:
        return {
            "status": "below_threshold",
            "agent_id": aid,
            "alias": agent["alias"],
            "compaction_count": comp_count,
            "max_compactions": max_compactions,
            "reason": f"Thread has {comp_count} compaction(s), below rotation threshold ({max_compactions}). Pass force=True to rotate anyway.",
        }

    if dry_run:
        return {
            "status": "dry_run",
            "agent_id": aid,
            "alias": agent["alias"],
            "title": _resolve_effective_title(agent),
            "compaction_count": comp_count,
            "max_compactions": max_compactions,
            "transcript_path": comp_info.get("transcript_path", ""),
            "will_inherit_star": bool(agent.get("protected")) or detect_title_markers(_resolve_effective_title(agent))["has_star"],
        }

    if not is_conversation_service_available():
        return {
            "status": "bridge_unavailable",
            "agent_id": aid,
            "alias": agent["alias"],
            "reason": "Antigravity ConversationService bridge is unavailable; cannot create successor safely.",
        }

    root_id = _resolve_root_predecessor_id(store, agent)
    slot_key = f"rotate:{aid}"
    slot_owner = f"pid-{os.getpid()}-{threading.get_ident()}-{uuid.uuid4().hex[:8]}"

    with _LIFECYCLE_LOCK:
        if not store.try_claim_reincarnation_slot(slot_key, slot_owner, ttl_seconds=120):
            return {
                "status": "already_rotating_concurrent",
                "agent_id": aid,
                "alias": agent["alias"],
            }
        try:
            # Re-fetch inside lock to ensure idempotency
            fresh_agent = store.get_agent(aid) or agent
            fresh_meta = dict(fresh_agent.get("metadata") or {}) if isinstance(fresh_agent.get("metadata"), dict) else {}
            if fresh_meta.get("retired_to_successor_id") or fresh_agent.get("lifecycle_state") == "retired_to_graveyard":
                return {
                    "status": "already_retired",
                    "agent_id": aid,
                    "alias": fresh_agent["alias"],
                    "successor_id": fresh_meta.get("retired_to_successor_id", ""),
                }

            ag_conv = _fetch_antigravity_conv_safe(aid)
            if ag_conv is None:
                return {
                    "status": "predecessor_not_found_in_host",
                    "agent_id": aid,
                    "alias": fresh_agent["alias"],
                    "reason": "Predecessor conversation could not be read from Antigravity; aborting rotation safely.",
                }
            if (ag_conv.get("annotations") or {}).get("archived"):
                return {
                    "status": "already_retired",
                    "agent_id": aid,
                    "alias": fresh_agent["alias"],
                    "reason": "Predecessor is already archived in Antigravity.",
                }

            raw_title = _resolve_effective_title(fresh_agent, ag_conv)
            clean_title = strip_lifecycle_prefixes(raw_title) or fresh_agent["alias"]
            was_starred = (
                bool(fresh_agent.get("protected"))
                or bool((ag_conv.get("annotations") or {}).get("starred"))
                or detect_title_markers(raw_title)["has_star"]
            )
            was_standby = (
                str(fresh_agent.get("status") or "").strip().lower() == "standby"
                or str(fresh_agent.get("reachability") or "").strip().lower() == "standby_listener"
            )
            old_gen = max(1, int(fresh_meta.get("generation") or 1))
            new_gen = old_gen + 1

            project_id = str(
                (ag_conv.get("metadata") or {}).get("projectId")
                or fresh_agent.get("antigravity_project_id")
                or ""
            ).strip()

            brief_key, brief_content = _build_and_save_successor_brief(
                store,
                fresh_agent,
                compaction_info=comp_info,
                clean_title=clean_title,
                knowledge_summary=knowledge_summary,
                generation=old_gen,
            )

            phoenix_char = (cfg.reincarnate_prefix or "🔥").strip() or "🔥"
            star_char = (cfg.star_prefix or "★").strip() or "★"
            skull_char = (cfg.archive_mark_prefix or "💀").strip() or "💀"
            succ_title = apply_lifecycle_prefix(clean_title, phoenix_char)
            graveyard_title = apply_lifecycle_prefix(clean_title, skull_char)

            # Cap embedded brief in prompt cleanly while pointing to full board.db resource + transcript paths
            prompt_brief = brief_content if len(brief_content) <= 9500 else (brief_content[:9460].rstrip() + "\n\n*(full brief saved in board.db)*")
            rot_reason = (reason or f"Reached {comp_count} compactions (max {max_compactions}); rotating to fresh context window.").strip()

            prompt_lines = [
                f"You are the **designated permanent successor (Generation {new_gen})** to `@{fresh_agent['alias']}` (`{clean_title}`, [Retired Predecessor](conversation://{aid})).",
                f"**Rotation Reason:** {rot_reason}",
                f"Your predecessor has been **retired to the graveyard** (`{graveyard_title}`, archived) so its bloated context will stop compacting and degrading. You now own its mission, channels, subscriptions, open tasks, and {'★ star protection' if was_starred else 'thread continuity'}.",
                f"Your temporary `{phoenix_char}` baton-pass badge will automatically settle to `{apply_lifecycle_prefix(clean_title, star_char if was_starred else '')}` after {cfg.reincarnate_badge_hours:g} hours (or immediately on human interaction).",
                "",
                f"**Permanent Knowledge Handover Resource:** `manage_resources(action='get', resource_key='{brief_key}')`",
                "",
                "---",
                prompt_brief,
                "---",
                "",
                "**Successor Startup Instructions:**",
                "1. Absorb the handover brief above (read the predecessor transcript paths only if you need a deep historical detail).",
                "2. Verify any transferred open tasks, unread DMs (`check_inbox()`), and standing rules/cadences.",
                (
                    "3. Your predecessor was running a standing standby listener (`status=standby`). Resume the standing cadence and arm `get_standby_listener(...)` cleanly when ready so zero events are missed."
                    if was_standby
                    else "3. Continue the ongoing mission cleanly from this fresh context window."
                ),
                "4. Do NOT re-wake the retired predecessor — it is permanently archived in the graveyard.",
            ]

            eff_model = (model or str(fresh_agent.get("model_name") or "").strip() or cfg.reincarnate_model or "flash").strip()
            tags = ["agent-board", "designated-successor", "context-rotation"]
            try:
                resp = create_antigravity_conversation(
                    title=succ_title,
                    prompt_text="\n".join(prompt_lines),
                    project_id=project_id,
                    model=eff_model,
                    tags=tags,
                )
            except Exception as exc:
                fallback_model = (cfg.reincarnate_model or "flash").strip()
                if eff_model != fallback_model and "model" in str(exc).lower():
                    eff_model = fallback_model
                    resp = create_antigravity_conversation(
                        title=succ_title,
                        prompt_text="\n".join(prompt_lines),
                        project_id=project_id,
                        model=eff_model,
                        tags=tags,
                    )
                else:
                    raise

            conv = resp.get("conversation") or resp
            new_id = str(conv.get("id") or "").strip()
            if not new_id:
                raise RuntimeError(f"Antigravity CreateConversation did not return a conversation id: {resp}")

            # Immediately protect successor in Antigravity if predecessor was starred!
            if was_starred:
                try:
                    update_antigravity_conversation(new_id, starred=True)
                except Exception:
                    pass

            now = utc_now()
            store.register_agent(
                new_id,
                display_name=succ_title,
                client_type="antigravity",
                role=str(fresh_agent.get("role") or ""),
                project_name=str(fresh_agent.get("project_name") or ""),
                workspace_path=str(fresh_agent.get("workspace_path") or ""),
                model_name=eff_model,
                status="active",
                reachability="hook_active",
                bio=str(fresh_agent.get("bio") or ""),
                summary=str(fresh_agent.get("summary") or clean_title)[:300],
                current_task=str(fresh_agent.get("current_task") or clean_title)[:200],
                metadata={
                    "reincarnated_from": aid,
                    "root_predecessor_id": root_id,
                    "generation": new_gen,
                    "reincarnate_origin": "context_rotation",
                    "inherit_star": was_starred,
                    "predecessor_compaction_count": comp_count,
                    "knowledge_brief_key": brief_key,
                    "predecessor_transcript_path": str(comp_info.get("transcript_path") or ""),
                    "predecessor_transcript_full_path": str(comp_info.get("transcript_full_path") or ""),
                    "reincarnate_reason": rot_reason,
                },
                auto_join_general=False,
            )
            store.update_agent_lifecycle(
                new_id,
                protected=was_starred,
                lifecycle_state="reincarnated",
                reincarnated_at=now,
                predecessor_id=aid,
                antigravity_project_id=project_id,
                thread_title=succ_title,
                awaiting_human_review=False,
            )

            # Transfer channels, subscriptions, open tasks, unread DMs & custom @alias!
            transfers = store.transfer_agent_continuations(aid, new_id, generation=old_gen)

            # Retire predecessor cleanly to the Antigravity graveyard (💀 + archived, unstarred, transcript preserved!)
            predecessor_archived_in_host = False
            host_retire_error = ""
            try:
                update_antigravity_conversation(aid, title=graveyard_title, starred=False, archived=True)
                predecessor_archived_in_host = True
            except Exception as exc:
                host_retire_error = str(exc)

            fresh_meta["retired_to_successor_id"] = new_id
            fresh_meta["retired_at"] = now
            fresh_meta["compaction_count_at_retirement"] = comp_count
            fresh_meta["knowledge_brief_key"] = brief_key
            fresh_meta["generation"] = old_gen
            store.register_agent(aid, status="archived", metadata=fresh_meta, auto_join_general=False)
            store.update_agent_lifecycle(
                aid,
                protected=False,
                lifecycle_state="retired_to_graveyard",
                marked_for_archive_at="",
                archived_at=now,
                reincarnated_at="",
                thread_title=graveyard_title,
                awaiting_human_review=False,
                restore_status="archived",
            )

            return {
                "status": "rotated_to_successor",
                "predecessor_id": aid,
                "predecessor_alias": fresh_agent["alias"],
                "predecessor_graveyard_title": graveyard_title,
                "predecessor_archived_in_host": predecessor_archived_in_host,
                "host_retire_error": host_retire_error,
                "successor_id": new_id,
                "successor_title": succ_title,
                "generation": new_gen,
                "compaction_count": comp_count,
                "max_compactions": max_compactions,
                "inherit_star": was_starred,
                "model": eff_model,
                "knowledge_brief_key": brief_key,
                "transfers": transfers,
            }
        finally:
            store.release_reincarnation_slot(slot_key, slot_owner)


def rotate_bloated_threads(
    store: BoardStore,
    config_store: ConfigStore,
    *,
    dry_run: bool = False,
    max_compactions: int | None = None,
    recency_hours: float | None = None,
    model: str = "",
    agent_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Detect and rotate actively used / standby Antigravity threads that reached `max_compactions`
    onto fresh permanent successors and retire their bloated predecessors to the graveyard.

    Never resurrects dormant historical threads older than `recency_hours` (unless explicitly named in `agent_ids`)
    and never interrupts a mid-turn active execution (`runState != RUN_STATE_IDLE`).
    """
    cfg = config_store.load()
    eff_max = max(1, int(max_compactions if max_compactions is not None else getattr(cfg, "context_rotate_max_compactions", 2)))
    eff_recency_sec = max(1.0, float(recency_hours if recency_hours is not None else getattr(cfg, "context_rotate_recency_hours", 24.0))) * 3600.0
    now_ts = time.time()
    wanted = {store.resolve_agent_id(x) or x for x in (agent_ids or []) if x}

    agents = store.list_all_agents(include_subagents=False, include_offline=True)
    candidates: list[dict[str, Any]] = []
    rotated: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    bridge_up = is_conversation_service_available()

    for agent in agents:
        aid = agent["agent_id"]
        if wanted and aid not in wanted and agent.get("alias") not in wanted:
            continue
        if _is_synthetic_agent_id(aid) or not _supports_host_sidebar(agent) or _is_ephemeral_agent(agent):
            continue
        status = str(agent.get("status") or "").strip().lower()
        lc_state = str(agent.get("lifecycle_state") or "").strip().lower()
        if status in ("archived", "completed", "offline") or lc_state in ("archived", "retired_to_graveyard", "expired_clone", "expired_worker"):
            continue
        meta = agent.get("metadata") or {}
        if isinstance(meta, dict) and meta.get("retired_to_successor_id"):
            continue

        last_ts = parse_iso_utc(str(agent.get("last_seen_at") or agent.get("created_at") or ""))
        if not wanted:
            if not last_ts or (now_ts - last_ts) > eff_recency_sec:
                continue

        comp = inspect_transcript_compactions(str(agent.get("transcript_path") or ""), agent_id=aid)
        if int(comp.get("compaction_count") or 0) < eff_max:
            continue

        # Verify TRUE conversation activity recency via transcript mtime / Antigravity state.updateTime
        # so metadata writes or stale standby flags from weeks ago NEVER resurrect dormant historical threads!
        if not wanted and comp.get("transcript_path"):
            try:
                t_mtime = Path(str(comp["transcript_path"])).stat().st_mtime
                if t_mtime > 0 and (now_ts - t_mtime) > eff_recency_sec:
                    skipped.append({"agent_id": aid, "alias": agent["alias"], "reason": "dormant_transcript_mtime"})
                    continue
            except OSError:
                pass

        if bridge_up:
            ag_conv = _fetch_antigravity_conv_safe(aid)
            if ag_conv is None or (ag_conv.get("annotations") or {}).get("archived"):
                skipped.append({"agent_id": aid, "alias": agent["alias"], "reason": "not_found_or_archived"})
                continue
            ag_upd_ts = parse_iso_utc(str((ag_conv.get("state") or {}).get("updateTime") or ""))
            if not wanted and ag_upd_ts > 0 and (now_ts - ag_upd_ts) > eff_recency_sec:
                skipped.append({"agent_id": aid, "alias": agent["alias"], "reason": "dormant_host_update_time"})
                continue
            run_state = str((ag_conv.get("state") or {}).get("runState") or "")
            if run_state and run_state != "RUN_STATE_IDLE":
                skipped.append({"agent_id": aid, "alias": agent["alias"], "reason": f"currently_running:{run_state}"})
                continue

        cand = {
            "agent_id": aid,
            "alias": agent["alias"],
            "title": _resolve_effective_title(agent),
            "status": status,
            "compaction_count": int(comp["compaction_count"]),
            "max_compactions": eff_max,
            "last_checkpoint_at": comp.get("last_checkpoint_at", ""),
            "transcript_path": comp.get("transcript_path", ""),
        }
        candidates.append(cand)
        if dry_run:
            continue

        try:
            res = retire_thread_to_successor(
                store,
                config_store,
                aid,
                reason=f"Auto-rotated after {comp['compaction_count']} compactions (max {eff_max}).",
                model=model,
                force=True,
                dry_run=False,
            )
            if res.get("status") == "rotated_to_successor":
                rotated.append(res)
            else:
                skipped.append({"agent_id": aid, "alias": agent["alias"], "reason": res.get("status"), "detail": res.get("reason", "")})
        except Exception as exc:
            skipped.append({"agent_id": aid, "alias": agent["alias"], "reason": "error", "detail": str(exc)})

    return {
        "status": "dry_run" if dry_run else "rotated",
        "dry_run": bool(dry_run),
        "max_compactions": eff_max,
        "recency_hours": round(eff_recency_sec / 3600.0, 2),
        "candidate_count": len(candidates),
        "rotated_count": len(rotated),
        "candidates": candidates,
        "rotated": rotated,
        "skipped": skipped,
    }


def extract_compact_transcript_digest(
    transcript_path: str,
    *,
    max_turns: int = 40,
    max_chars: int = 7500,
) -> str:
    """Extract a concise, secret-safe Markdown digest of user/assistant turns from a transcript.jsonl file."""
    raw_path = (transcript_path or "").strip()
    if not raw_path:
        return ""
    p = Path(raw_path).expanduser()
    if not p.exists() or not p.is_file():
        return ""

    entries: list[str] = []
    try:
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if not isinstance(obj, dict):
                    continue
                role = str(obj.get("role") or obj.get("type") or "").strip().lower()
                text = ""
                for key in ("text", "content", "message", "summary"):
                    val = obj.get(key)
                    if isinstance(val, str) and val.strip():
                        text = val.strip()
                        break
                    if isinstance(val, list):
                        parts = []
                        for item in val:
                            if isinstance(item, str) and item.strip():
                                parts.append(item.strip())
                            elif isinstance(item, dict):
                                t = item.get("text") or item.get("content")
                                if isinstance(t, str) and t.strip():
                                    parts.append(t.strip())
                        if parts:
                            text = " ".join(parts)
                            break
                if not text:
                    continue
                # Scrub obvious token/secret strings defensively before storing in board.db
                if any(tok in text for tok in ("sk-", "ghp_", "rsh_", "AIza", "x-antigravity-csrf-token")):
                    text = "[redacted line containing potential secret/token]"
                clean = " ".join(text.split())
                if len(clean) > 420:
                    clean = clean[:417].rstrip() + "..."
                tag = role.upper() if role else "TURN"
                entries.append(f"- **{tag}**: {clean}")
                if len(entries) >= max_turns:
                    break
    except Exception:
        return ""

    if not entries:
        return ""
    out = "\n".join(entries)
    if len(out) > max_chars:
        out = out[: max_chars - 24].rstrip() + "\n\n*(digest truncated)*"
    return out


def _snapshot_worker_digest_to_board(
    store: BoardStore,
    agent: dict[str, Any],
    *,
    clean_title: str,
    kind: str = "ephemeral_worker",
) -> str:
    """Save a compact searchable digest of a self-deleting 🤖 worker or 🔥 clone into board.db before DeleteConversation."""
    aid = agent["agent_id"]
    resource_key = f"worker-digest:{aid}"
    meta = agent.get("metadata") or {}
    if not isinstance(meta, dict):
        meta = {}
    digest_turns = extract_compact_transcript_digest(str(agent.get("transcript_path") or ""))
    # Also include any Board messages sent/received by this worker & its linked task result
    board_msgs = store.list_messages_page(limit=200).get("messages") or []
    related_msgs = [
        m
        for m in board_msgs
        if m.get("sender_id") == aid or m.get("recipient_id") == aid
    ][-12:]
    linked_tid = str(meta.get("linked_task_id") or "")
    linked_task = None
    if linked_tid:
        for t in store.list_tasks(limit=200):
            if t.get("task_id") == linked_tid:
                linked_task = t
                break

    lines = [
        f"# Saved Digest — {clean_title} (`{kind}`)",
        "",
        f"- **Worker ID**: `{aid}` (`@{agent.get('alias', '')}`)",
        f"- **Project**: {agent.get('project_name') or 'N/A'}",
        f"- **Parent / Predecessor**: `{meta.get('parent_agent_id') or agent.get('predecessor_id') or 'N/A'}`",
        f"- **Saved At**: {utc_now()}",
    ]
    if agent.get("current_task") or agent.get("bio") or agent.get("summary"):
        lines.append(f"- **Goal / Summary**: {agent.get('current_task') or agent.get('bio') or agent.get('summary')}")
    if linked_task:
        lines.extend(
            [
                "",
                f"## Linked Task (`{linked_task['task_id']}` — {linked_task['status']})",
                f"**{linked_task['title']}**",
            ]
        )
        if linked_task.get("result_summary"):
            lines.append(f"\n**Result:** {linked_task['result_summary']}")
        if linked_task.get("artifacts"):
            lines.append("\n**Artifacts:** " + ", ".join(f"`{a}`" for a in linked_task["artifacts"]))
    if related_msgs:
        lines.extend(["", "## Board Messages"])
        for m in related_msgs:
            subj = f" — {m['subject']}" if m.get("subject") else ""
            lines.append(f"- `{m['created_at']}` **@{m['sender_alias']}**{subj}: {m['body'][:400]}")
    if digest_turns:
        lines.extend(["", "## Compact Transcript Turns", digest_turns])

    content = "\n".join(lines)
    try:
        store.post_resource(
            resource_key,
            content,
            namespace="worker_archives",
            title=clean_title,
            author_agent_id=aid,
            project_name=str(agent.get("project_name") or ""),
            tags=[kind, agent.get("project_name") or "general", "worker-digest"],
            metadata={
                "worker_agent_id": aid,
                "worker_alias": agent.get("alias", ""),
                "clean_title": clean_title,
                "kind": kind,
                "parent_agent_id": meta.get("parent_agent_id") or agent.get("predecessor_id") or "",
                "linked_task_id": linked_tid,
            },
        )
        meta["digest_resource_key"] = resource_key
        # Update metadata_json directly without bumping last_seen_at or re-inserting purged rows!
        with store._connect() as conn:
            conn.execute(
                "UPDATE agents SET metadata_json = ? WHERE agent_id = ?",
                (json.dumps(meta, ensure_ascii=False), aid),
            )
        return resource_key
    except Exception:
        return ""


def incarnate_worker(
    store: BoardStore,
    config_store: ConfigStore,
    *,
    title: str,
    goal: str,
    parent_agent_id: str = "",
    context_summary: str = "",
    files: list[str] | None = None,
    project_name: str = "",
    project_id: str = "",
    workspace_path: str = "",
    reference_agent_id: str = "",
    model: str = "",
    reply_channel: str = "",
    priority: str = "normal",
    idle_delete_minutes: float | None = None,
) -> dict[str, Any]:
    """Incarnate a temporary 🤖 Antigravity worker with focused context that self-deletes after idle grace.

    - Ideal for cross-project work, Codex/Hermes summoning an Antigravity worker, or seeding a worker
      with a specific archived thread's `transcript_path` & context.
    - Creates a linked Board task & handoff so the outcome stays permanently in `board.db`.
    - Right before self-deleting (default 30 min idle on completion), snapshots a compact digest into
      `board.db` (`worker-digest:<id>`). Promotes to permanent if the human ★ stars or interacts with it.
    """
    cfg = config_store.load()
    if not title or not title.strip():
        raise ValueError("title is required to incarnate a temporary worker.")
    if not goal or not goal.strip():
        raise ValueError("goal is required to incarnate a temporary worker.")
    if not is_conversation_service_available():
        return {
            "status": "bridge_unavailable",
            "reason": "Antigravity ConversationService bridge is not currently available.",
        }

    parent = store.get_agent(parent_agent_id) if parent_agent_id else None
    parent_id = parent["agent_id"] if parent else (parent_agent_id or "human")
    parent_alias = parent["alias"] if parent else (parent_agent_id.lstrip("@") if parent_agent_id else "human")

    ref_agent = store.get_agent(reference_agent_id) if reference_agent_id else None
    ref_conv = _fetch_antigravity_conv_safe(ref_agent["agent_id"] if ref_agent else reference_agent_id) if reference_agent_id else None

    eff_project_id = (
        project_id.strip()
        or str((ref_conv or {}).get("metadata", {}).get("projectId") or "")
        or str((ref_agent or {}).get("antigravity_project_id") or "")
        or str((parent or {}).get("antigravity_project_id") or "")
    ).strip()
    eff_project_name = project_name.strip() or (ref_agent or {}).get("project_name", "") or (parent or {}).get("project_name", "")
    eff_workspace = workspace_path.strip() or (ref_agent or {}).get("workspace_path", "") or (parent or {}).get("workspace_path", "")
    eff_idle_min = max(1.0, float(idle_delete_minutes if idle_delete_minutes is not None else getattr(cfg, "worker_idle_delete_minutes", 30.0)))

    clean_title = strip_lifecycle_prefixes(title.strip())
    worker_icon = (getattr(cfg, "worker_prefix", "🤖") or "🤖").strip() or "🤖"
    worker_title = apply_lifecycle_prefix(clean_title, worker_icon)

    # Create permanent Board handoff + linked task so all deliverables live in board.db forever
    handoff = store.create_handoff(
        source_agent_id=parent_id,
        title=clean_title,
        goal=goal.strip(),
        context_summary=context_summary.strip(),
        files=files,
        project_name=eff_project_name,
        workspace_path=eff_workspace,
        target_client="antigravity",
        reply_channel=reply_channel.strip(),
        priority=priority,
    )
    linked_task_id = str(handoff.get("task_id") or "")

    prompt_lines = [
        f"You are a **temporary `{worker_icon}` incarnated worker** spawned by `@{parent_alias}` via Roshi's Agent Board MCP.",
        f"Once your task is complete and you go idle for {eff_idle_min:g} minutes, your compact turn digest will be saved to `board.db` and this temporary chat will self-delete cleanly (unless the human ★ stars or interacts with you).",
        "",
        f"**Task Title:** {clean_title}",
        f"**Goal:** {goal.strip()}",
    ]
    if eff_project_name:
        prompt_lines.append(f"**Project:** {eff_project_name}")
    if eff_workspace:
        prompt_lines.append(f"**Workspace:** {eff_workspace}")
    if linked_task_id:
        prompt_lines.append(f"**Linked Board Task ID:** `{linked_task_id}` (handoff `{handoff['handoff_id']}`)")
    if context_summary.strip():
        prompt_lines.extend(["", "**Context:**", context_summary.strip()])
    if files:
        prompt_lines.extend(["", "**Relevant Files:**", *[f"- `{f}`" for f in files]])
    if ref_agent or ref_conv:
        rid = ref_agent["agent_id"] if ref_agent else reference_agent_id
        prompt_lines.extend(["", f"**Reference Thread:** [Reference Thread](conversation://{rid})"])
        if ref_agent and ref_agent.get("transcript_path"):
            prompt_lines.append(f"- **Reference Transcript Path:** `{ref_agent['transcript_path']}`")
        if ref_agent and (ref_agent.get("bio") or ref_agent.get("summary")):
            prompt_lines.append(f"- **Reference Summary:** {ref_agent.get('bio') or ref_agent.get('summary')}")

    reply_target = f"channel `#{reply_channel.strip()}` and DM `@{parent_alias}`" if reply_channel.strip() else f"DM `@{parent_alias}`"
    prompt_lines.extend(
        [
            "",
            "**Instructions:**",
            f"1. Introduce yourself briefly on `roshi-agent-board-mcp` and claim task `{linked_task_id or 'N/A'}`.",
            "2. Complete the goal carefully, acquiring advisory locks before editing shared files.",
            f"3. Report your full result, decisions, and artifact paths back to {reply_target} and mark task `{linked_task_id or 'N/A'}` completed via `manage_tasks(action='complete', ...)` so everything is permanently preserved in `board.db`.",
        ]
    )

    eff_model = (model or cfg.reincarnate_model or "flash").strip()
    resp = create_antigravity_conversation(
        title=worker_title,
        prompt_text="\n".join(prompt_lines),
        project_id=eff_project_id,
        model=eff_model,
        tags=["agent-board", "ephemeral-worker"],
    )
    conv = resp.get("conversation") or resp
    new_id = str(conv.get("id") or "").strip()
    if not new_id:
        raise RuntimeError(f"Antigravity CreateConversation did not return a conversation id: {resp}")

    store.register_agent(
        new_id,
        display_name=worker_title,
        client_type="antigravity",
        role=f"Temporary Worker ({clean_title[:60]})",
        project_name=eff_project_name,
        workspace_path=eff_workspace,
        model_name=eff_model,
        status="active",
        reachability="hook_active",
        bio=goal.strip()[:280],
        current_task=clean_title[:200],
        metadata={
            "reincarnate_origin": "ephemeral_worker",
            "parent_agent_id": parent_id,
            "reference_agent_id": ref_agent["agent_id"] if ref_agent else reference_agent_id,
            "linked_task_id": linked_task_id,
            "handoff_id": handoff["handoff_id"],
            "idle_delete_minutes": eff_idle_min,
        },
        auto_join_general=False,
    )
    store.update_agent_lifecycle(
        new_id,
        protected=False,
        lifecycle_state="ephemeral_worker",
        predecessor_id=parent_id,
        antigravity_project_id=eff_project_id,
        thread_title=worker_title,
        awaiting_human_review=False,
    )
    if linked_task_id:
        try:
            store.update_task(linked_task_id, actor_id=new_id, assigned_to=new_id, claimed_by=new_id, status="in_progress")
        except Exception:
            pass
    try:
        store.update_handoff(handoff["handoff_id"], status="spawned", spawned_conversation_id=new_id, target_agent_id=new_id)
    except Exception:
        pass

    return {
        "status": "incarnated",
        "worker_id": new_id,
        "worker_title": worker_title,
        "linked_task_id": linked_task_id,
        "handoff_id": handoff["handoff_id"],
        "project_id": eff_project_id,
        "model": eff_model,
        "idle_delete_minutes": eff_idle_min,
        "snapshot_before_delete": bool(getattr(cfg, "worker_snapshot_before_delete", True)),
    }


def search_board_fuzzy(
    store: BoardStore,
    query: str,
    *,
    limit: int = 12,
    include_antigravity_archived: bool = True,
) -> dict[str, Any]:
    """Typo-tolerant OR fuzzy search returning FULL Board threads, saved 🤖 worker digests, tasks, and archived threads.

    Unlike single-message search, every matched Board message expands its entire `thread_root_id`
    conversation thread in chronological order, and matches saved `worker-digest:*` blackboard snapshots
    of self-deleted temporary workers/clones.
    """
    q = (query or "").strip()
    if not q:
        return {"query": "", "threads": [], "worker_digests": [], "agents_and_archive": []}

    # 1. Full Board conversation threads grouped by thread_root_id
    all_msgs = store.list_messages_page(limit=200).get("messages") or []
    by_root: dict[str, list[dict[str, Any]]] = {}
    for m in all_msgs:
        root_id = str(m.get("thread_root_id") or m.get("message_id") or "")
        by_root.setdefault(root_id, []).append(m)

    matched_threads: list[dict[str, Any]] = []
    for root_id, thread_msgs in by_root.items():
        thread_msgs_sorted = sorted(
            thread_msgs,
            key=lambda x: (0 if x.get("message_id") == root_id else 1, x.get("created_at") or "", x.get("message_id") or ""),
        )
        combined = " ".join(
            f"{m.get('subject', '')} {m.get('body', '')} {m.get('topic', '')} {m.get('sender_alias', '')} {m.get('channel_name', '')}"
            for m in thread_msgs_sorted
        )
        score, terms = _fuzzy_match_terms(q, combined)
        if score >= 0.65:
            first = thread_msgs_sorted[0]
            best_subj = next((m.get("subject") for m in thread_msgs_sorted if m.get("subject")), "")
            matched_threads.append(
                {
                    "thread_root_id": root_id,
                    "subject": best_subj or f"Thread with @{first.get('sender_alias', '')}",
                    "scope": first.get("scope", ""),
                    "channel_name": first.get("channel_name", ""),
                    "message_count": len(thread_msgs_sorted),
                    "score": score,
                    "matched_terms": terms,
                    "messages": [
                        {
                            "message_id": m["message_id"],
                            "sender_alias": m.get("sender_alias", ""),
                            "subject": m.get("subject", ""),
                            "body": m.get("body", ""),
                            "created_at": m.get("created_at", ""),
                        }
                        for m in thread_msgs_sorted
                    ],
                }
            )
    matched_threads.sort(key=lambda x: (x["score"], x["messages"][-1]["created_at"] if x["messages"] else ""), reverse=True)

    # 2. Saved worker/clone digests & blackboard resources (survives Antigravity DeleteConversation!)
    matched_digests: list[dict[str, Any]] = []
    for res in store.list_resources(limit=250):
        hay = f"{res.get('resource_key', '')} {res.get('namespace', '')} {' '.join(res.get('tags') or [])} {res.get('content', '')}"
        score, terms = _fuzzy_match_terms(q, hay)
        if score >= 0.65:
            matched_digests.append(
                {
                    "resource_key": res["resource_key"],
                    "namespace": res.get("namespace", ""),
                    "score": score,
                    "matched_terms": terms,
                    "updated_at": res.get("updated_at", ""),
                    "metadata": res.get("metadata") or {},
                    "content": res.get("content", ""),
                }
            )
    matched_digests.sort(key=lambda x: (x["score"], x.get("updated_at") or ""), reverse=True)

    # 3. Agents, tasks & Antigravity archived threads (for reincarnation)
    agents_and_archive = search_threads_for_reincarnation(
        store,
        q,
        limit=limit,
        include_antigravity_archived=include_antigravity_archived,
    )

    lim = max(1, min(int(limit or 12), 40))
    return {
        "query": q,
        "threads": matched_threads[:lim],
        "worker_digests": matched_digests[:lim],
        "agents_and_archive": agents_and_archive[:lim],
    }


def get_lifecycle_status(store: BoardStore, config_store: ConfigStore) -> dict[str, Any]:
    """Return full rotating archival policy, summary counts, and Antigravity bridge status."""
    cfg = config_store.load()
    counts = store.list_lifecycle_summary()
    stale_deliveries = store.count_stale_channel_deliveries(idle_hours=cfg.delivery_expire_idle_hours)
    return {
        "policy": {
            "rotating_archival_enabled": bool(cfg.rotating_archival_enabled),
            "archive_mark_after_days": float(cfg.archive_mark_after_days),
            "archive_grace_days": float(cfg.archive_grace_days),
            "reincarnate_badge_hours": float(cfg.reincarnate_badge_hours),
            "ephemeral_clone_idle_minutes": float(getattr(cfg, "ephemeral_clone_idle_minutes", 15.0)),
            "star_prefix": cfg.star_prefix,
            "archive_mark_prefix": cfg.archive_mark_prefix,
            "reincarnate_prefix": cfg.reincarnate_prefix,
            "reincarnate_model": cfg.reincarnate_model,
            "worker_prefix": getattr(cfg, "worker_prefix", "🤖"),
            "worker_idle_delete_minutes": float(getattr(cfg, "worker_idle_delete_minutes", 30.0)),
            "worker_stale_task_hours": float(getattr(cfg, "worker_stale_task_hours", 24.0)),
            "worker_snapshot_before_delete": bool(getattr(cfg, "worker_snapshot_before_delete", True)),
            "auto_rotate_bloated_context": bool(getattr(cfg, "auto_rotate_bloated_context", True)),
            "context_rotate_max_compactions": int(getattr(cfg, "context_rotate_max_compactions", 2)),
            "context_rotate_recency_hours": float(getattr(cfg, "context_rotate_recency_hours", 24.0)),
            "auto_wake_on_dm": cfg.auto_wake_on_dm,
            "auto_reincarnate_cleanup": cfg.auto_reincarnate_cleanup,
            "auto_restart_interrupted": bool(getattr(cfg, "auto_restart_interrupted", True)),
            "interrupted_silent_minutes": float(getattr(cfg, "interrupted_silent_minutes", 5.0)),
            "interrupted_recency_hours": float(getattr(cfg, "interrupted_recency_hours", 24.0)),
            "interrupted_max_attempts": int(getattr(cfg, "interrupted_max_attempts", 2)),
            "ack_sla_seconds": float(getattr(cfg, "ack_sla_seconds", 90.0)),
            "stale_running_seconds": float(getattr(cfg, "stale_running_seconds", 90.0)),
            "ack_watchdog_interval_seconds": float(getattr(cfg, "ack_watchdog_interval_seconds", 35.0)),
            "auto_escalate_blocked_ack": bool(getattr(cfg, "auto_escalate_blocked_ack", True)),
            "delivery_expire_idle_hours": float(cfg.delivery_expire_idle_hours),
            "supported_sidebar_hosts": ["antigravity"],
            "excluded_from_auto_archive": [
                "starred/protected (⭐/✨/★/[KEEP])",
                "pinned",
                "automations/daemons/scheduled jobs",
                "active/busy/standby threads",
                "open/in_progress/blocked tasks",
                "active advisory locks",
                "unacked direct DMs/@mentions",
                "awaiting_human_review (blue-dot unread completions)",
                "non-Antigravity hosts (no surprises)",
            ],
        },
        "counts": counts,
        "stale_channel_deliveries_prunable": stale_deliveries,
        "antigravity_bridge": get_bridge_status(probe_timeout=0.5, verify_rpc=False),
    }
