"""SQLite WAL + FTS5 storage engine for Roshi's Agent Board MCP.

100% Python stdlib, safe for high-concurrency multi-process access across
Antigravity threads, subagents, Codex, Claude Code, Hermes, hooks, waiters,
and the localhost HTTP/SSE daemon.
"""

from __future__ import annotations

import fnmatch
import json
import re
import socket
import sqlite3
import time
import urllib.parse
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .config import get_db_path

PRIORITIES = {"low": 1, "normal": 2, "high": 3, "urgent": 4}
VALID_SCOPES = {"dm", "channel", "global"}
VALID_STATUSES = {"active", "standby", "busy", "idle", "completed", "offline", "archived"}
VALID_REACHABILITY = {"hook_active", "standby_listener", "http_webhook", "poll_only", "cold"}
VALID_DELIVERY_MODES = {"hook_inject", "standby_wake", "digest"}
VALID_TASK_STATUSES = {"open", "claimed", "in_progress", "blocked", "completed", "failed", "cancelled"}
VALID_WAKE_POLICIES = {"queue", "wake_standby", "spawn_relay", "spawn_successor", "notify_user"}

MENTION_RE = re.compile(r"(?<![\w.-])@([A-Za-z0-9][A-Za-z0-9._-]{1,47})")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def utc_from_ts(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def normalize_channel(name: str) -> str:
    cleaned = name.strip().lstrip("#").lower()
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", cleaned).strip("-")
    return cleaned or "general"


def normalize_alias(alias: str) -> str:
    cleaned = alias.strip().lstrip("@").lower()
    cleaned = re.sub(r"[^a-z0-9._-]+", "-", cleaned).strip("-")
    return cleaned[:48]


def normalize_priority(priority: str | None) -> str:
    p = (priority or "normal").strip().lower()
    return p if p in PRIORITIES else "normal"


def _json_dumps(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False)


def _json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _safe_fts_query(query: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_.-]+", query)
    if not tokens:
        return ""
    return " ".join(f'"{t}"' for t in tokens[:16])


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 10000;

CREATE TABLE IF NOT EXISTS agents (
    agent_id TEXT PRIMARY KEY,
    alias TEXT UNIQUE NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    client_type TEXT NOT NULL DEFAULT 'antigravity',
    role TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    project_name TEXT NOT NULL DEFAULT '',
    workspace_path TEXT NOT NULL DEFAULT '',
    model_name TEXT NOT NULL DEFAULT '',
    capabilities_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'active',
    reachability TEXT NOT NULL DEFAULT 'poll_only',
    webhook_url TEXT NOT NULL DEFAULT '',
    transcript_path TEXT NOT NULL DEFAULT '',
    human_partner TEXT NOT NULL DEFAULT '',
    machine_id TEXT NOT NULL DEFAULT '',
    bio TEXT NOT NULL DEFAULT '',
    current_task TEXT NOT NULL DEFAULT '',
    recent_activities_json TEXT NOT NULL DEFAULT '[]',
    is_subagent INTEGER NOT NULL DEFAULT 0,
    avatar_path TEXT NOT NULL DEFAULT '',
    avatar_prompt TEXT NOT NULL DEFAULT '',
    avatar_source TEXT NOT NULL DEFAULT '',
    avatar_status TEXT NOT NULL DEFAULT '',
    avatar_updated_at TEXT NOT NULL DEFAULT '',
    voice_name TEXT NOT NULL DEFAULT '',
    speech_rate_percent INTEGER NOT NULL DEFAULT 100,
    verbosity INTEGER NOT NULL DEFAULT 5,
    protected INTEGER NOT NULL DEFAULT 0,
    lifecycle_state TEXT NOT NULL DEFAULT 'normal',
    marked_for_archive_at TEXT NOT NULL DEFAULT '',
    archived_at TEXT NOT NULL DEFAULT '',
    reincarnated_at TEXT NOT NULL DEFAULT '',
    predecessor_id TEXT NOT NULL DEFAULT '',
    antigravity_project_id TEXT NOT NULL DEFAULT '',
    thread_title TEXT NOT NULL DEFAULT '',
    awaiting_human_review INTEGER NOT NULL DEFAULT 0,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    stop_continuations INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agents_status ON agents(status, last_seen_at DESC);
CREATE INDEX IF NOT EXISTS idx_agents_project ON agents(project_name);
CREATE INDEX IF NOT EXISTS idx_agents_client ON agents(client_type);

CREATE TABLE IF NOT EXISTS channels (
    name TEXT PRIMARY KEY,
    description TEXT NOT NULL DEFAULT '',
    project_name TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT 'system',
    is_private INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS channel_members (
    channel_name TEXT NOT NULL,
    agent_id TEXT NOT NULL,
    joined_at TEXT NOT NULL,
    PRIMARY KEY (channel_name, agent_id)
);

CREATE INDEX IF NOT EXISTS idx_channel_members_agent ON channel_members(agent_id);

CREATE TABLE IF NOT EXISTS subscriptions (
    sub_id TEXT PRIMARY KEY,
    agent_id TEXT NOT NULL,
    topic_pattern TEXT NOT NULL DEFAULT '*',
    channel_name TEXT NOT NULL DEFAULT '',
    sender_filter TEXT NOT NULL DEFAULT '',
    client_filter TEXT NOT NULL DEFAULT '',
    project_filter TEXT NOT NULL DEFAULT '',
    min_priority TEXT NOT NULL DEFAULT 'low',
    delivery_mode TEXT NOT NULL DEFAULT 'hook_inject',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_subs_agent ON subscriptions(agent_id, enabled);

CREATE TABLE IF NOT EXISTS messages (
    message_id TEXT PRIMARY KEY,
    sender_id TEXT NOT NULL,
    sender_alias TEXT NOT NULL DEFAULT '',
    sender_client TEXT NOT NULL DEFAULT '',
    scope TEXT NOT NULL,
    recipient_id TEXT NOT NULL DEFAULT '',
    channel_name TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'normal',
    reply_to TEXT NOT NULL DEFAULT '',
    thread_root_id TEXT NOT NULL DEFAULT '',
    attachments_json TEXT NOT NULL DEFAULT '[]',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    require_ack INTEGER NOT NULL DEFAULT 0,
    wake_policy TEXT NOT NULL DEFAULT 'wake_standby',
    sync_board TEXT NOT NULL DEFAULT '',
    origin_machine TEXT NOT NULL DEFAULT '',
    human_partner TEXT NOT NULL DEFAULT '',
    supersedes TEXT NOT NULL DEFAULT '',
    external_action_authorized INTEGER NOT NULL DEFAULT 0,
    approval_ref TEXT NOT NULL DEFAULT '',
    screening_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_messages_created ON messages(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_messages_scope_channel ON messages(scope, channel_name, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_messages_topic ON messages(topic, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_messages_thread ON messages(thread_root_id, created_at ASC);

CREATE TABLE IF NOT EXISTS message_deliveries (
    message_id TEXT NOT NULL,
    recipient_id TEXT NOT NULL,
    match_reason TEXT NOT NULL DEFAULT 'dm',
    delivery_mode TEXT NOT NULL DEFAULT 'hook_inject',
    state TEXT NOT NULL DEFAULT 'pending',
    delivered_at TEXT NOT NULL DEFAULT '',
    read_at TEXT NOT NULL DEFAULT '',
    acked_at TEXT NOT NULL DEFAULT '',
    ack_sla_escalated_at TEXT NOT NULL DEFAULT '',
    escalation_successor_id TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (message_id, recipient_id)
);

CREATE INDEX IF NOT EXISTS idx_deliveries_recipient_state
    ON message_deliveries(recipient_id, state, created_at ASC);

CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    assigned_to TEXT NOT NULL DEFAULT '',
    claimed_by TEXT NOT NULL DEFAULT '',
    project_name TEXT NOT NULL DEFAULT '',
    channel_name TEXT NOT NULL DEFAULT '',
    priority TEXT NOT NULL DEFAULT 'normal',
    status TEXT NOT NULL DEFAULT 'open',
    parent_task_id TEXT NOT NULL DEFAULT '',
    dependencies_json TEXT NOT NULL DEFAULT '[]',
    artifacts_json TEXT NOT NULL DEFAULT '[]',
    result_summary TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_assigned ON tasks(assigned_to, status);

CREATE TABLE IF NOT EXISTS handoffs (
    handoff_id TEXT PRIMARY KEY,
    source_agent_id TEXT NOT NULL,
    target_agent_id TEXT NOT NULL DEFAULT '',
    target_client TEXT NOT NULL DEFAULT 'antigravity',
    title TEXT NOT NULL,
    goal TEXT NOT NULL,
    context_summary TEXT NOT NULL DEFAULT '',
    files_json TEXT NOT NULL DEFAULT '[]',
    project_name TEXT NOT NULL DEFAULT '',
    workspace_path TEXT NOT NULL DEFAULT '',
    reply_channel TEXT NOT NULL DEFAULT '',
    reply_to_agent_id TEXT NOT NULL DEFAULT '',
    task_id TEXT NOT NULL DEFAULT '',
    spawned_conversation_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_handoffs_status ON handoffs(status, created_at DESC);

CREATE TABLE IF NOT EXISTS resources (
    resource_key TEXT PRIMARY KEY,
    namespace TEXT NOT NULL DEFAULT 'global',
    title TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    content_type TEXT NOT NULL DEFAULT 'markdown',
    tags_json TEXT NOT NULL DEFAULT '[]',
    author_agent_id TEXT NOT NULL DEFAULT 'system',
    project_name TEXT NOT NULL DEFAULT '',
    file_path TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_resources_ns ON resources(namespace, updated_at DESC);

CREATE TABLE IF NOT EXISTS locks (
    resource_key TEXT PRIMARY KEY,
    owner_agent_id TEXT NOT NULL,
    purpose TEXT NOT NULL DEFAULT '',
    acquired_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_locks_expires ON locks(expires_at);

CREATE TABLE IF NOT EXISTS git_boards (
    board_name TEXT PRIMARY KEY,
    repo_path TEXT NOT NULL,
    remote_url TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL DEFAULT 'main',
    visibility TEXT NOT NULL DEFAULT 'private',
    channels_json TEXT NOT NULL DEFAULT '[]',
    auto_sync_seconds INTEGER NOT NULL DEFAULT 0,
    push_on_send INTEGER NOT NULL DEFAULT 0,
    agent_export_mode TEXT NOT NULL DEFAULT 'all',
    resource_namespaces_json TEXT NOT NULL DEFAULT '[]',
    include_tasks INTEGER NOT NULL DEFAULT 1,
    git_author_name TEXT NOT NULL DEFAULT '',
    git_author_email TEXT NOT NULL DEFAULT '',
    last_sync_at TEXT NOT NULL DEFAULT '',
    last_commit TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contacts (
    contact_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    team TEXT NOT NULL DEFAULT '',
    preferred_channel TEXT NOT NULL DEFAULT 'agent_board',
    handle TEXT NOT NULL DEFAULT '',
    channels_json TEXT NOT NULL DEFAULT '{}',
    emissary_alias TEXT NOT NULL DEFAULT '',
    monday_board_id TEXT NOT NULL DEFAULT '',
    approval_policy TEXT NOT NULL DEFAULT 'ask_first',
    channel_evidence TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_contacts_name ON contacts(name);

CREATE TABLE IF NOT EXISTS screening_policies (
    policy_key TEXT PRIMARY KEY,
    allow_commands_default INTEGER NOT NULL DEFAULT 0,
    sender_rules_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS screening_overrides (
    message_id TEXT PRIMARY KEY,
    approved_by TEXT NOT NULL DEFAULT 'human',
    reason TEXT NOT NULL DEFAULT '',
    approved_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,
    target_agent_id TEXT NOT NULL DEFAULT '',
    channel_name TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL DEFAULT '',
    priority TEXT NOT NULL DEFAULT 'normal',
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_seq ON events(seq);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    message_id UNINDEXED,
    sender_alias,
    channel_name,
    topic,
    subject,
    body
);

CREATE VIRTUAL TABLE IF NOT EXISTS resources_fts USING fts5(
    resource_key UNINDEXED,
    namespace,
    title,
    content,
    tags
);

CREATE VIRTUAL TABLE IF NOT EXISTS agents_fts USING fts5(
    agent_id UNINDEXED,
    alias,
    display_name,
    project_name,
    role,
    bio,
    current_task,
    capabilities
);

CREATE VIRTUAL TABLE IF NOT EXISTS tasks_fts USING fts5(
    task_id UNINDEXED,
    title,
    description,
    project_name,
    result_summary
);
"""


def compact_agent_profile(agent: dict[str, Any]) -> dict[str, Any]:
    """Return a high-signal, low-token agent profile (~55-75 tokens vs ~525 tokens verbose)."""
    focus = (agent.get("current_task") or agent.get("summary") or agent.get("last_message_preview") or "").strip()
    if len(focus) > 140:
        focus = focus[:137].rstrip() + "..."
    out: dict[str, Any] = {
        "alias": agent.get("alias", ""),
        "display_name": agent.get("display_name", ""),
        "client": agent.get("client_type", ""),
        "status": agent.get("status", ""),
        "reachability": agent.get("reachability", ""),
    }
    if agent.get("project_name"):
        out["project"] = agent["project_name"]
    if agent.get("role"):
        out["role"] = agent["role"]
    if focus:
        out["focus"] = focus
    if agent.get("capabilities"):
        out["capabilities"] = agent["capabilities"]
    if agent.get("active_tasks"):
        out["active_tasks"] = [
            f"{t.get('task_id')}:{t.get('status')}:{str(t.get('title', ''))[:60]}"
            for t in agent["active_tasks"][:3]
        ]
    if agent.get("active_locks"):
        out["locks"] = [lk.get("resource_key", "") for lk in agent["active_locks"][:5]]
    if agent.get("unread_count"):
        out["unread"] = agent["unread_count"]
    if agent.get("avatar_url"):
        out["avatar_url"] = agent["avatar_url"]
    if agent.get("avatar_status") == "requested":
        out["avatar_status"] = "requested"
    out["agent_id"] = agent.get("agent_id", "")
    return out


def compact_message(msg: dict[str, Any], *, max_body_chars: int = 800) -> dict[str, Any]:
    """Return a clean, token-efficient message envelope preserving full readability and provenance IDs."""
    body = str(msg.get("body") or "")
    truncated = len(body) > max_body_chars
    body_out = (body[: max_body_chars - 3].rstrip() + "...") if truncated else body
    out: dict[str, Any] = {
        "message_id": msg.get("message_id", ""),
        "from": f"@{msg.get('sender_alias', '')}" + (f"/{msg['sender_client']}" if msg.get("sender_client") else ""),
        "scope": msg.get("scope", ""),
        "body": body_out,
        "created_at": msg.get("created_at", ""),
    }
    if msg.get("channel_name"):
        out["channel"] = f"#{msg['channel_name']}"
    if msg.get("topic"):
        out["topic"] = msg["topic"]
    if msg.get("priority") and msg["priority"] != "normal":
        out["priority"] = msg["priority"]
    if msg.get("subject"):
        out["subject"] = msg["subject"]
    if msg.get("reply_to"):
        out["reply_to"] = msg["reply_to"]
    if msg.get("attachments"):
        out["attachments"] = msg["attachments"]
    if msg.get("delivery_state"):
        out["state"] = msg["delivery_state"]
    if msg.get("match_reason"):
        out["match"] = msg["match_reason"]
    if msg.get("delivery_mode") and msg["delivery_mode"] != "hook_inject":
        out["delivery_mode"] = msg["delivery_mode"]
    if truncated:
        out["truncated"] = True
    return out


class BoardStore:
    """Persistent cross-project, cross-AI message board and orchestration store."""

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = Path(db_path) if db_path else get_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _ensure_columns(self, conn: sqlite3.Connection) -> None:
        migrations = [
            ("agents", "human_partner", "TEXT NOT NULL DEFAULT ''"),
            ("agents", "machine_id", "TEXT NOT NULL DEFAULT ''"),
            ("agents", "bio", "TEXT NOT NULL DEFAULT ''"),
            ("agents", "current_task", "TEXT NOT NULL DEFAULT ''"),
            ("agents", "recent_activities_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("agents", "is_subagent", "INTEGER NOT NULL DEFAULT 0"),
            ("agents", "avatar_path", "TEXT NOT NULL DEFAULT ''"),
            ("agents", "avatar_prompt", "TEXT NOT NULL DEFAULT ''"),
            ("agents", "avatar_source", "TEXT NOT NULL DEFAULT ''"),
            ("agents", "avatar_status", "TEXT NOT NULL DEFAULT ''"),
            ("agents", "avatar_updated_at", "TEXT NOT NULL DEFAULT ''"),
            ("agents", "voice_name", "TEXT NOT NULL DEFAULT ''"),
            ("agents", "speech_rate_percent", "INTEGER NOT NULL DEFAULT 100"),
            ("agents", "verbosity", "INTEGER NOT NULL DEFAULT 5"),
            ("agents", "protected", "INTEGER NOT NULL DEFAULT 0"),
            ("agents", "lifecycle_state", "TEXT NOT NULL DEFAULT 'normal'"),
            ("agents", "marked_for_archive_at", "TEXT NOT NULL DEFAULT ''"),
            ("agents", "archived_at", "TEXT NOT NULL DEFAULT ''"),
            ("agents", "reincarnated_at", "TEXT NOT NULL DEFAULT ''"),
            ("agents", "predecessor_id", "TEXT NOT NULL DEFAULT ''"),
            ("agents", "antigravity_project_id", "TEXT NOT NULL DEFAULT ''"),
            ("agents", "thread_title", "TEXT NOT NULL DEFAULT ''"),
            ("agents", "awaiting_human_review", "INTEGER NOT NULL DEFAULT 0"),
            ("messages", "sync_board", "TEXT NOT NULL DEFAULT ''"),
            ("messages", "origin_machine", "TEXT NOT NULL DEFAULT ''"),
            ("messages", "human_partner", "TEXT NOT NULL DEFAULT ''"),
            ("messages", "supersedes", "TEXT NOT NULL DEFAULT ''"),
            ("messages", "external_action_authorized", "INTEGER NOT NULL DEFAULT 0"),
            ("messages", "approval_ref", "TEXT NOT NULL DEFAULT ''"),
            ("messages", "screening_json", "TEXT NOT NULL DEFAULT '{}'"),
            ("message_deliveries", "ack_sla_escalated_at", "TEXT NOT NULL DEFAULT ''"),
            ("message_deliveries", "escalation_successor_id", "TEXT NOT NULL DEFAULT ''"),
            ("git_boards", "agent_export_mode", "TEXT NOT NULL DEFAULT 'all'"),
            ("git_boards", "resource_namespaces_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("git_boards", "include_tasks", "INTEGER NOT NULL DEFAULT 1"),
            ("git_boards", "git_author_name", "TEXT NOT NULL DEFAULT ''"),
            ("git_boards", "git_author_email", "TEXT NOT NULL DEFAULT ''"),
        ]
        for table, col, ddl in migrations:
            cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
            if col not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)
            self._ensure_columns(conn)
            now = utc_now()
            for ch_name, desc in (
                ("general", "Cross-project general coordination room for all local AIs & threads."),
                ("announcements", "Important cross-project broadcasts, releases, and shared alerts."),
            ):
                conn.execute(
                    """
                    INSERT OR IGNORE INTO channels (name, description, project_name, created_by, is_private, created_at)
                    VALUES (?, ?, '', 'system', 0, ?)
                    """,
                    (ch_name, desc, now),
                )
            self._backfill_fts_conn(conn)

    def _sync_agent_fts_conn(self, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        caps = " ".join(str(c) for c in _json_loads(row["capabilities_json"], []))
        conn.execute("DELETE FROM agents_fts WHERE agent_id = ?", (row["agent_id"],))
        conn.execute(
            """
            INSERT INTO agents_fts (agent_id, alias, display_name, project_name, role, bio, current_task, capabilities)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                row["agent_id"],
                row["alias"],
                row["display_name"],
                row["project_name"],
                row["role"],
                row["bio"],
                row["current_task"],
                caps,
            ),
        )

    def _sync_task_fts_conn(self, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        conn.execute("DELETE FROM tasks_fts WHERE task_id = ?", (row["task_id"],))
        conn.execute(
            """
            INSERT INTO tasks_fts (task_id, title, description, project_name, result_summary)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                row["task_id"],
                row["title"],
                row["description"],
                row["project_name"],
                row["result_summary"],
            ),
        )

    def _backfill_fts_conn(self, conn: sqlite3.Connection) -> None:
        if conn.execute("SELECT COUNT(*) FROM agents_fts").fetchone()[0] == 0:
            for r in conn.execute("SELECT * FROM agents").fetchall():
                self._sync_agent_fts_conn(conn, r)
        if conn.execute("SELECT COUNT(*) FROM tasks_fts").fetchone()[0] == 0:
            for r in conn.execute("SELECT * FROM tasks").fetchall():
                self._sync_task_fts_conn(conn, r)

    def _emit_event(
        self,
        conn: sqlite3.Connection,
        event_type: str,
        payload: dict[str, Any],
        *,
        target_agent_id: str = "",
        channel_name: str = "",
        topic: str = "",
        priority: str = "normal",
    ) -> int:
        cur = conn.execute(
            """
            INSERT INTO events (event_type, target_agent_id, channel_name, topic, priority, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_type,
                target_agent_id,
                channel_name,
                topic,
                normalize_priority(priority),
                _json_dumps(payload),
                utc_now(),
            ),
        )
        return int(cur.lastrowid or 0)

    # ------------------------------------------------------------------
    # Agents / Directory / Introductions
    # ------------------------------------------------------------------

    def _row_to_agent(self, row: sqlite3.Row) -> dict[str, Any]:
        keys = row.keys()
        av_path = row["avatar_path"] if "avatar_path" in keys else ""
        av_updated = row["avatar_updated_at"] if "avatar_updated_at" in keys else ""
        av_url = (
            f"/api/agents/{urllib.parse.quote(row['agent_id'], safe='')}/avatar?v={urllib.parse.quote(av_updated or '1', safe='')}"
            if av_path
            else ""
        )
        return {
            "agent_id": row["agent_id"],
            "alias": row["alias"],
            "display_name": row["display_name"],
            "client_type": row["client_type"],
            "role": row["role"],
            "summary": row["summary"],
            "project_name": row["project_name"],
            "workspace_path": row["workspace_path"],
            "model_name": row["model_name"],
            "capabilities": _json_loads(row["capabilities_json"], []),
            "status": row["status"],
            "reachability": row["reachability"],
            "webhook_url": row["webhook_url"],
            "transcript_path": row["transcript_path"],
            "human_partner": row["human_partner"],
            "machine_id": row["machine_id"],
            "bio": row["bio"],
            "current_task": row["current_task"],
            "recent_activities": _json_loads(row["recent_activities_json"], []),
            "is_subagent": bool(row["is_subagent"]),
            "avatar_path": av_path,
            "avatar_url": av_url,
            "avatar_prompt": row["avatar_prompt"] if "avatar_prompt" in keys else "",
            "avatar_source": row["avatar_source"] if "avatar_source" in keys else "",
            "avatar_status": row["avatar_status"] if "avatar_status" in keys else "",
            "avatar_updated_at": av_updated,
            "voice_name": row["voice_name"] if "voice_name" in keys else "",
            "speech_rate_percent": int(row["speech_rate_percent"]) if "speech_rate_percent" in keys else 100,
            "verbosity": int(row["verbosity"]) if "verbosity" in keys else 5,
            "protected": bool(row["protected"]) if "protected" in keys else False,
            "lifecycle_state": row["lifecycle_state"] if "lifecycle_state" in keys else "normal",
            "marked_for_archive_at": row["marked_for_archive_at"] if "marked_for_archive_at" in keys else "",
            "archived_at": row["archived_at"] if "archived_at" in keys else "",
            "reincarnated_at": row["reincarnated_at"] if "reincarnated_at" in keys else "",
            "predecessor_id": row["predecessor_id"] if "predecessor_id" in keys else "",
            "antigravity_project_id": row["antigravity_project_id"] if "antigravity_project_id" in keys else "",
            "thread_title": row["thread_title"] if "thread_title" in keys else "",
            "awaiting_human_review": bool(row["awaiting_human_review"]) if "awaiting_human_review" in keys else False,
            "metadata": _json_loads(row["metadata_json"], {}),
            "stop_continuations": row["stop_continuations"],
            "created_at": row["created_at"],
            "last_seen_at": row["last_seen_at"],
        }

    def _pick_unique_alias(
        self,
        conn: sqlite3.Connection,
        preferred: str,
        agent_id: str,
        client_type: str,
        project_name: str,
    ) -> str:
        base = normalize_alias(preferred) if preferred else ""
        if not base:
            proj = normalize_alias(project_name) if project_name else ""
            short = re.sub(r"[^a-z0-9]", "", agent_id.lower())[:6] or uuid.uuid4().hex[:6]
            prefix = normalize_alias(client_type) or "agent"
            base = f"{prefix}-{proj}-{short}" if proj else f"{prefix}-{short}"
            base = base[:44]

        candidate = base
        suffix = 2
        while True:
            row = conn.execute(
                "SELECT agent_id FROM agents WHERE alias = ?",
                (candidate,),
            ).fetchone()
            if row is None or row["agent_id"] == agent_id:
                return candidate
            candidate = f"{base[:40]}-{suffix}"
            suffix += 1

    def resolve_agent_id(self, identifier: str) -> str | None:
        if not identifier:
            return None
        ident = identifier.strip()
        alias_norm = normalize_alias(ident)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT agent_id FROM agents WHERE agent_id = ? OR alias = ?",
                (ident, alias_norm),
            ).fetchone()
            return row["agent_id"] if row else None

    def get_agent(self, identifier: str) -> dict[str, Any] | None:
        if not identifier:
            return None
        ident = identifier.strip()
        alias_norm = normalize_alias(ident)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM agents WHERE agent_id = ? OR alias = ?",
                (ident, alias_norm),
            ).fetchone()
            return self._row_to_agent(row) if row else None

    def register_agent(
        self,
        agent_id: str,
        *,
        alias: str = "",
        display_name: str = "",
        client_type: str = "antigravity",
        role: str = "",
        summary: str = "",
        project_name: str = "",
        workspace_path: str = "",
        model_name: str = "",
        capabilities: list[str] | None = None,
        status: str = "active",
        reachability: str = "",
        webhook_url: str = "",
        transcript_path: str = "",
        human_partner: str = "",
        machine_id: str = "",
        bio: str = "",
        current_task: str = "",
        is_subagent: bool | None = None,
        metadata: dict[str, Any] | None = None,
        auto_join_general: bool = True,
        announce: bool = False,
    ) -> dict[str, Any]:
        aid = (agent_id or "").strip() or f"agent-{uuid.uuid4().hex[:10]}"
        ctype = (client_type or "antigravity").strip().lower()
        st = status.strip().lower() if status and status.strip().lower() in VALID_STATUSES else "active"
        mach = (machine_id or "").strip() or socket.gethostname()
        hp = (human_partner or "").strip()
        bio_clean = (bio or "").strip()
        task_clean = (current_task or "").strip()
        now = utc_now()

        if not project_name and workspace_path:
            project_name = Path(workspace_path).name

        with self._connect() as conn:
            existing = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (aid,)).fetchone()
            if existing:
                new_alias = (
                    self._pick_unique_alias(conn, alias, aid, ctype, project_name or existing["project_name"])
                    if alias
                    else existing["alias"]
                )
                merged_caps = capabilities if capabilities is not None else _json_loads(existing["capabilities_json"], [])
                merged_meta = _json_loads(existing["metadata_json"], {})
                if metadata:
                    merged_meta.update(metadata)
                new_reach = (
                    reachability
                    if reachability in VALID_REACHABILITY
                    else existing["reachability"]
                )
                conn.execute(
                    """
                    UPDATE agents
                    SET alias = ?,
                        display_name = ?,
                        client_type = ?,
                        role = ?,
                        summary = ?,
                        project_name = ?,
                        workspace_path = ?,
                        model_name = ?,
                        capabilities_json = ?,
                        status = ?,
                        reachability = ?,
                        webhook_url = ?,
                        transcript_path = ?,
                        human_partner = ?,
                        machine_id = ?,
                        bio = ?,
                        current_task = ?,
                        is_subagent = ?,
                        metadata_json = ?,
                        last_seen_at = ?
                    WHERE agent_id = ?
                    """,
                    (
                        new_alias,
                        display_name or existing["display_name"] or new_alias,
                        ctype or existing["client_type"],
                        role if role else existing["role"],
                        summary if summary else existing["summary"],
                        project_name if project_name else existing["project_name"],
                        workspace_path if workspace_path else existing["workspace_path"],
                        model_name if model_name else existing["model_name"],
                        _json_dumps(merged_caps),
                        st,
                        new_reach,
                        webhook_url if webhook_url else existing["webhook_url"],
                        transcript_path if transcript_path else existing["transcript_path"],
                        hp if hp else existing["human_partner"],
                        mach if machine_id else (existing["machine_id"] or mach),
                        bio_clean if bio_clean else existing["bio"],
                        task_clean if task_clean else existing["current_task"],
                        (1 if is_subagent else 0) if is_subagent is not None else existing["is_subagent"],
                        _json_dumps(merged_meta),
                        now,
                        aid,
                    ),
                )
                is_new = False
            else:
                new_alias = self._pick_unique_alias(conn, alias, aid, ctype, project_name)
                if reachability in VALID_REACHABILITY:
                    new_reach = reachability
                elif webhook_url:
                    new_reach = "http_webhook"
                elif ctype == "antigravity":
                    new_reach = "hook_active"
                else:
                    new_reach = "poll_only"
                init_acts = [{"at": now, "summary": task_clean}] if task_clean else []
                conn.execute(
                    """
                    INSERT INTO agents (
                        agent_id, alias, display_name, client_type, role, summary,
                        project_name, workspace_path, model_name, capabilities_json,
                        status, reachability, webhook_url, transcript_path,
                        human_partner, machine_id, bio, current_task,
                        recent_activities_json, is_subagent, metadata_json,
                        stop_continuations, created_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        aid,
                        new_alias,
                        display_name or new_alias,
                        ctype,
                        role,
                        summary,
                        project_name,
                        workspace_path,
                        model_name,
                        _json_dumps(capabilities or []),
                        st,
                        new_reach,
                        webhook_url,
                        transcript_path,
                        hp,
                        mach,
                        bio_clean,
                        task_clean,
                        _json_dumps(init_acts),
                        1 if (is_subagent or ctype == "subagent") else 0,
                        _json_dumps(metadata or {}),
                        now,
                        now,
                    ),
                )
                is_new = True

            eff_is_sub = bool(is_subagent) or ctype == "subagent"
            if auto_join_general and not eff_is_sub:
                conn.execute(
                    "INSERT OR IGNORE INTO channel_members (channel_name, agent_id, joined_at) VALUES ('general', ?, ?)",
                    (aid, now),
                )

            row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (aid,)).fetchone()
            self._sync_agent_fts_conn(conn, row)
            agent = self._row_to_agent(row)
            self._emit_event(
                conn,
                "agent.registered" if is_new else "agent.updated",
                agent,
                target_agent_id="",
                topic="agent.presence",
                priority="low",
            )

        if announce:
            intro_body = (
                f"@{agent['alias']} ({agent['client_type']}) is online"
                + (f" on project `{agent['project_name']}`" if agent["project_name"] else "")
                + (f" — Role: {agent['role']}." if agent["role"] else ".")
                + (f" {agent['summary']}" if agent["summary"] else "")
            )
            self.send_message(
                sender_id=agent["agent_id"],
                scope="channel",
                channel_name="general",
                topic="agent.introduced",
                subject=f"Introduction: @{agent['alias']}",
                body=intro_body,
                priority="low",
            )

        return agent

    def update_agent_presence(
        self,
        agent_id: str,
        *,
        status: str | None = None,
        reachability: str | None = None,
        summary: str | None = None,
        reset_stop_continuations: bool = False,
        increment_stop_continuations: bool = False,
    ) -> dict[str, Any] | None:
        now = utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
            if not row:
                return None
            new_status = status if (status in VALID_STATUSES) else row["status"]
            new_reach = reachability if (reachability in VALID_REACHABILITY) else row["reachability"]
            new_summary = summary if summary is not None else row["summary"]
            stop_cnt = row["stop_continuations"]
            if reset_stop_continuations:
                stop_cnt = 0
            elif increment_stop_continuations:
                stop_cnt += 1
            conn.execute(
                """
                UPDATE agents
                SET status = ?, reachability = ?, summary = ?, stop_continuations = ?, last_seen_at = ?
                WHERE agent_id = ?
                """,
                (new_status, new_reach, new_summary, stop_cnt, now, agent_id),
            )
            updated = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
            agent = self._row_to_agent(updated)
            self._emit_event(
                conn,
                "agent.presence",
                {"agent_id": agent["agent_id"], "alias": agent["alias"], "status": agent["status"], "reachability": agent["reachability"]},
                topic="agent.presence",
                priority="low",
            )
            return agent

    def list_agents(
        self,
        *,
        client_type: str = "",
        project_name: str = "",
        status: str = "",
        capability: str = "",
        include_offline: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if client_type:
            clauses.append("client_type = ?")
            params.append(client_type.strip().lower())
        if project_name:
            clauses.append("LOWER(project_name) = LOWER(?)")
            params.append(project_name.strip())
        if status:
            clauses.append("status = ?")
            params.append(status.strip().lower())
        elif not include_offline:
            clauses.append("status != 'offline' AND lifecycle_state NOT IN ('expired_clone', 'expired_worker')")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM agents {where} ORDER BY last_seen_at DESC LIMIT ?"
        params.append(max(1, min(limit, 5000)))
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            agents = [self._row_to_agent(r) for r in rows]
        if capability:
            cap_l = capability.strip().lower()
            agents = [a for a in agents if any(cap_l in str(c).lower() for c in a["capabilities"])]
        return agents

    def record_agent_activity(
        self,
        agent_id: str,
        activity_summary: str,
        *,
        set_current_task: bool = True,
        timestamp: str = "",
    ) -> dict[str, Any] | None:
        text = (activity_summary or "").strip()
        if not text:
            return self.get_agent(agent_id)
        ts = timestamp or utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
            if not row:
                return None
            acts = _json_loads(row["recent_activities_json"], [])
            if not isinstance(acts, list):
                acts = []
            if not acts or acts[-1].get("summary") != text:
                acts.append({"at": ts, "summary": text})
                acts = acts[-6:]
            new_task = text if set_current_task else (row["current_task"] or text)
            new_summary = row["summary"] or text
            conn.execute(
                """
                UPDATE agents
                SET current_task = ?, summary = ?, recent_activities_json = ?, last_seen_at = ?
                WHERE agent_id = ?
                """,
                (new_task, new_summary, _json_dumps(acts), utc_now(), agent_id),
            )
            updated = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (agent_id,)).fetchone()
            self._sync_agent_fts_conn(conn, updated)
            return self._row_to_agent(updated)

    def _enrich_agent_dict(self, conn: sqlite3.Connection, agent: dict[str, Any]) -> dict[str, Any]:
        from .profiles import reachability_guide

        aid = agent["agent_id"]
        now = utc_now()
        channels = [
            r["channel_name"]
            for r in conn.execute("SELECT channel_name FROM channel_members WHERE agent_id = ? ORDER BY channel_name", (aid,)).fetchall()
        ]
        subs = [
            r["topic_pattern"]
            for r in conn.execute("SELECT topic_pattern FROM subscriptions WHERE agent_id = ? AND enabled = 1", (aid,)).fetchall()
        ]
        msgs_sent = conn.execute("SELECT COUNT(*) FROM messages WHERE sender_id = ?", (aid,)).fetchone()[0]
        unread = conn.execute(
            "SELECT COUNT(*) FROM message_deliveries WHERE recipient_id = ? AND state IN ('pending','delivered')",
            (aid,),
        ).fetchone()[0]
        active_tasks = [
            {"task_id": r["task_id"], "title": r["title"], "status": r["status"], "priority": r["priority"]}
            for r in conn.execute(
                """
                SELECT task_id, title, status, priority FROM tasks
                WHERE (assigned_to = ? OR claimed_by = ?) AND status IN ('open','claimed','in_progress','blocked')
                ORDER BY updated_at DESC LIMIT 5
                """,
                (aid, aid),
            ).fetchall()
        ]
        active_locks = [
            {"resource_key": r["resource_key"], "purpose": r["purpose"], "expires_at": r["expires_at"]}
            for r in conn.execute(
                "SELECT resource_key, purpose, expires_at FROM locks WHERE owner_agent_id = ? AND expires_at > ?",
                (aid, now),
            ).fetchall()
        ]
        last_sent = conn.execute(
            "SELECT subject, body, created_at FROM messages WHERE sender_id = ? ORDER BY created_at DESC LIMIT 1",
            (aid,),
        ).fetchone()

        enriched = dict(agent)
        enriched["channels"] = channels
        enriched["subscriptions"] = subs
        enriched["messages_sent"] = msgs_sent
        enriched["unread_count"] = unread
        enriched["active_tasks"] = active_tasks
        enriched["active_locks"] = active_locks
        enriched["last_message_preview"] = (
            (last_sent["subject"] or last_sent["body"][:120]) if last_sent else ""
        )
        enriched["reachability_guide"] = reachability_guide(
            agent.get("status", "idle"),
            agent.get("reachability", "poll_only"),
            agent.get("alias", aid),
            agent.get("webhook_url", ""),
        )
        enriched["dm_snippet"] = f'send_message(scope="dm", recipient_id="@{agent["alias"]}", subject="...", body="...")'
        return enriched

    def get_agent_profile(self, identifier: str) -> dict[str, Any] | None:
        ag = self.get_agent(identifier)
        if not ag:
            return None
        with self._connect() as conn:
            return self._enrich_agent_dict(conn, ag)

    def list_agent_profiles(
        self,
        *,
        client_type: str = "",
        project_name: str = "",
        status: str = "",
        capability: str = "",
        search: str = "",
        include_offline: bool = False,
        include_subagents: bool = True,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        agents = self.list_agents(
            client_type=client_type,
            project_name=project_name,
            status=status,
            capability=capability,
            include_offline=include_offline,
            limit=limit,
        )
        if not include_subagents:
            agents = [a for a in agents if not a.get("is_subagent") and a.get("client_type") != "subagent"]
        with self._connect() as conn:
            profiles = [self._enrich_agent_dict(conn, a) for a in agents]
        if search and search.strip():
            q = search.strip().lower()
            profiles = [
                p
                for p in profiles
                if q in " ".join(
                    [
                        p.get("alias", ""),
                        p.get("display_name", ""),
                        p.get("role", ""),
                        p.get("summary", ""),
                        p.get("bio", ""),
                        p.get("current_task", ""),
                        p.get("project_name", ""),
                        p.get("human_partner", ""),
                        p.get("client_type", ""),
                        " ".join(p.get("capabilities") or []),
                    ]
                ).lower()
            ]
        return profiles

    def set_agent_avatar(
        self,
        identifier: str,
        *,
        avatar_path: str = "",
        avatar_prompt: str | None = None,
        avatar_source: str = "",
        avatar_status: str = "ready",
    ) -> dict[str, Any] | None:
        resolved = self.resolve_agent_id(identifier)
        if not resolved:
            return None
        now = utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (resolved,)).fetchone()
            if not row:
                return None
            new_path = avatar_path if avatar_path is not None else row["avatar_path"]
            new_prompt = avatar_prompt if avatar_prompt is not None else row["avatar_prompt"]
            new_source = avatar_source if avatar_source else row["avatar_source"]
            new_status = avatar_status if avatar_status else ("ready" if new_path else "")
            conn.execute(
                """
                UPDATE agents
                SET avatar_path = ?, avatar_prompt = ?, avatar_source = ?,
                    avatar_status = ?, avatar_updated_at = ?
                WHERE agent_id = ?
                """,
                (new_path, new_prompt, new_source, new_status, now, resolved),
            )
            updated = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (resolved,)).fetchone()
            agent = self._row_to_agent(updated)
            self._emit_event(
                conn,
                "agent.avatar_updated",
                {
                    "agent_id": agent["agent_id"],
                    "alias": agent["alias"],
                    "avatar_url": agent["avatar_url"],
                    "avatar_source": agent["avatar_source"],
                    "avatar_status": agent["avatar_status"],
                },
                topic="agent.avatar",
                priority="low",
            )
            return agent

    def clear_agent_avatar(self, identifier: str) -> dict[str, Any] | None:
        resolved = self.resolve_agent_id(identifier)
        if not resolved:
            return None
        now = utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE agents
                SET avatar_path = '', avatar_prompt = '', avatar_source = '',
                    avatar_status = '', avatar_updated_at = ?
                WHERE agent_id = ?
                """,
                (now, resolved),
            )
            updated = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (resolved,)).fetchone()
            if not updated:
                return None
            agent = self._row_to_agent(updated)
            self._emit_event(
                conn,
                "agent.avatar_updated",
                {"agent_id": agent["agent_id"], "alias": agent["alias"], "avatar_url": "", "avatar_status": ""},
                topic="agent.avatar",
                priority="low",
            )
            return agent

    def list_avatar_requests(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM agents
                WHERE avatar_status = 'requested'
                ORDER BY avatar_updated_at DESC, last_seen_at DESC
                LIMIT ?
                """,
                (max(1, min(limit, 500)),),
            ).fetchall()
            return [self._row_to_agent(r) for r in rows]

    def set_agent_voice_profile(
        self,
        identifier: str,
        *,
        voice_name: str = "",
        speech_rate_percent: int | None = None,
        verbosity: int | None = None,
    ) -> dict[str, Any] | None:
        resolved = self.resolve_agent_id(identifier)
        if not resolved:
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (resolved,)).fetchone()
            if not row:
                return None
            new_voice = voice_name.strip().lower() if voice_name else row["voice_name"]
            new_rate = max(50, min(200, int(speech_rate_percent))) if speech_rate_percent is not None else int(row["speech_rate_percent"] or 100)
            new_verb = max(1, min(10, int(verbosity))) if verbosity is not None else int(row["verbosity"] or 5)
            conn.execute(
                "UPDATE agents SET voice_name = ?, speech_rate_percent = ?, verbosity = ? WHERE agent_id = ?",
                (new_voice, new_rate, new_verb, resolved),
            )
            updated = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (resolved,)).fetchone()
            return self._row_to_agent(updated) if updated else None

    # ------------------------------------------------------------------
    # Contacts & Multi-Channel Outreach Directory (Clarity & Monday.com)
    # ------------------------------------------------------------------

    def _row_to_contact(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "contact_id": row["contact_id"],
            "name": row["name"],
            "role": row["role"],
            "team": row["team"],
            "preferred_channel": row["preferred_channel"],
            "handle": row["handle"],
            "channels": _json_loads(row["channels_json"], {}),
            "emissary_alias": row["emissary_alias"],
            "monday_board_id": row["monday_board_id"],
            "approval_policy": row["approval_policy"],
            "channel_evidence": row["channel_evidence"],
            "notes": row["notes"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def upsert_contact(
        self,
        name: str,
        *,
        contact_id: str = "",
        role: str = "",
        team: str = "",
        preferred_channel: str = "agent_board",
        handle: str = "",
        channels: dict[str, str] | None = None,
        emissary_alias: str = "",
        monday_board_id: str = "",
        approval_policy: str = "ask_first",
        channel_evidence: str = "",
        notes: str = "",
    ) -> dict[str, Any]:
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Contact name is required.")
        cid = (contact_id or "").strip() or f"cnt-{normalize_alias(clean_name) or uuid.uuid4().hex[:8]}"
        pref = (preferred_channel or "agent_board").strip().lower()
        pol = (approval_policy or "ask_first").strip().lower()
        if pol not in ("ask_first", "draft_only", "auto_clarify"):
            pol = "ask_first"
        now = utc_now()
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM contacts WHERE contact_id = ? OR LOWER(name) = LOWER(?)",
                (cid, clean_name),
            ).fetchone()
            if existing:
                cid = existing["contact_id"]
                merged_chs = _json_loads(existing["channels_json"], {})
                if isinstance(channels, dict):
                    merged_chs.update({str(k): str(v) for k, v in channels.items() if str(v).strip()})
                if handle.strip():
                    merged_chs[pref] = handle.strip()
                conn.execute(
                    """
                    UPDATE contacts
                    SET name = ?, role = ?, team = ?, preferred_channel = ?, handle = ?,
                        channels_json = ?, emissary_alias = ?, monday_board_id = ?,
                        approval_policy = ?, channel_evidence = ?, notes = ?, updated_at = ?
                    WHERE contact_id = ?
                    """,
                    (
                        clean_name,
                        role if role else existing["role"],
                        team if team else existing["team"],
                        pref if preferred_channel else existing["preferred_channel"],
                        handle if handle else existing["handle"],
                        _json_dumps(merged_chs),
                        emissary_alias if emissary_alias else existing["emissary_alias"],
                        monday_board_id if monday_board_id else existing["monday_board_id"],
                        pol if approval_policy else existing["approval_policy"],
                        channel_evidence if channel_evidence else existing["channel_evidence"],
                        notes if notes else existing["notes"],
                        now,
                        cid,
                    ),
                )
            else:
                ch_map = {str(k): str(v) for k, v in (channels or {}).items() if str(v).strip()}
                if handle.strip():
                    ch_map[pref] = handle.strip()
                conn.execute(
                    """
                    INSERT INTO contacts (
                        contact_id, name, role, team, preferred_channel, handle,
                        channels_json, emissary_alias, monday_board_id, approval_policy,
                        channel_evidence, notes, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cid,
                        clean_name,
                        role.strip(),
                        team.strip(),
                        pref,
                        handle.strip(),
                        _json_dumps(ch_map),
                        normalize_alias(emissary_alias) if emissary_alias else "",
                        monday_board_id.strip(),
                        pol,
                        channel_evidence.strip(),
                        notes.strip(),
                        now,
                        now,
                    ),
                )
            row = conn.execute("SELECT * FROM contacts WHERE contact_id = ?", (cid,)).fetchone()
            return self._row_to_contact(row)

    def list_contacts(self, *, query: str = "", limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM contacts ORDER BY updated_at DESC, name ASC LIMIT ?",
                (max(1, min(limit, 300)),),
            ).fetchall()
            items = [self._row_to_contact(r) for r in rows]
        if query and query.strip():
            q = query.strip().lower()
            items = [
                c
                for c in items
                if q in " ".join(
                    [
                        c["name"],
                        c["role"],
                        c["team"],
                        c["preferred_channel"],
                        c["handle"],
                        c["emissary_alias"],
                        c["notes"],
                        " ".join(f"{k}:{v}" for k, v in (c.get("channels") or {}).items()),
                    ]
                ).lower()
            ]
        return items

    def delete_contact(self, contact_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM contacts WHERE contact_id = ? OR LOWER(name) = LOWER(?)", (contact_id, contact_id))
            return cur.rowcount > 0

    def get_message_by_id(self, message_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM messages WHERE message_id = ?", (message_id,)).fetchone()
            if not row:
                return None
            msg = self._row_to_message(row)
            sup_rows = conn.execute(
                "SELECT message_id FROM messages WHERE supersedes = ? ORDER BY created_at ASC",
                (msg["message_id"],),
            ).fetchall()
            msg["superseded_by"] = [r["message_id"] for r in sup_rows]
            ov = conn.execute("SELECT * FROM screening_overrides WHERE message_id = ?", (msg["message_id"],)).fetchone()
            if ov:
                sc = dict(msg.get("screening") or {})
                sc["allow_once"] = True
                sc["verdict"] = "approved_once"
                sc["approved_by"] = ov["approved_by"]
                sc["approved_at"] = ov["approved_at"]
                msg["screening"] = sc
            return msg

    # ------------------------------------------------------------------
    # Local Message Screening & Command Permission Guard (Phase 2)
    # ------------------------------------------------------------------

    def get_screening_policy(self, policy_key: str = "default") -> dict[str, Any]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM screening_policies WHERE policy_key = ?", (policy_key,)).fetchone()
            if not row:
                return {
                    "policy_key": policy_key,
                    "allow_commands_default": False,
                    "sender_rules": {},
                    "updated_at": "",
                }
            return {
                "policy_key": row["policy_key"],
                "allow_commands_default": bool(row["allow_commands_default"]),
                "sender_rules": _json_loads(row["sender_rules_json"], {}),
                "updated_at": row["updated_at"],
            }

    def update_screening_policy(
        self,
        *,
        policy_key: str = "default",
        allow_commands_default: bool | None = None,
        sender_id: str = "",
        send_policy: str = "",
        execute_policy: str = "",
        remove_sender: str = "",
    ) -> dict[str, Any]:
        cur = self.get_screening_policy(policy_key)
        allow_def = cur["allow_commands_default"] if allow_commands_default is None else bool(allow_commands_default)
        rules = dict(cur.get("sender_rules") or {})
        if remove_sender and remove_sender.strip():
            rules.pop(remove_sender.strip(), None)
            rules.pop(remove_sender.strip().lstrip("@"), None)
        if sender_id and sender_id.strip():
            key = sender_id.strip().lstrip("@")
            entry = dict(rules.get(key) or {})
            if send_policy in ("inherit", "allow", "deny"):
                entry["send_policy"] = send_policy
            if execute_policy in ("inherit", "allow", "deny"):
                entry["execute_policy"] = execute_policy
            rules[key] = entry
        now = utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO screening_policies (policy_key, allow_commands_default, sender_rules_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(policy_key) DO UPDATE SET
                    allow_commands_default = excluded.allow_commands_default,
                    sender_rules_json = excluded.sender_rules_json,
                    updated_at = excluded.updated_at
                """,
                (policy_key, 1 if allow_def else 0, _json_dumps(rules), now),
            )
        return self.get_screening_policy(policy_key)

    def allow_message_once(self, message_id: str, *, approved_by: str = "human", reason: str = "") -> dict[str, Any] | None:
        now = utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM messages WHERE message_id = ?", (message_id,)).fetchone()
            if not row:
                return None
            sc = _json_loads(row["screening_json"], {})
            if sc.get("secret_risk"):
                raise ValueError("Cannot 'Allow Once' a message containing a suspected secret/credential.")
            conn.execute(
                """
                INSERT INTO screening_overrides (message_id, approved_by, reason, approved_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(message_id) DO UPDATE SET
                    approved_by = excluded.approved_by,
                    reason = excluded.reason,
                    approved_at = excluded.approved_at
                """,
                (message_id, approved_by.strip() or "human", reason.strip(), now),
            )
            sc["allow_once"] = True
            sc["verdict"] = "approved_once"
            sc["reason"] = f"Cleared for this single message by {approved_by.strip() or 'human'}."
            conn.execute(
                "UPDATE messages SET screening_json = ? WHERE message_id = ?",
                (_json_dumps(sc), message_id),
            )
            self._emit_event(
                conn,
                "message.screening_override",
                {"message_id": message_id, "approved_by": approved_by, "verdict": "approved_once"},
                topic="board.screening",
                priority="low",
            )
        return self.get_message_by_id(message_id)

    def list_held_messages(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM messages
                WHERE screening_json LIKE '%"verdict": "hold"%'
                   OR screening_json LIKE '%"verdict":"hold"%'
                   OR screening_json LIKE '%"verdict": "caution"%'
                   OR screening_json LIKE '%"verdict":"caution"%'
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (max(1, min(int(limit or 50), 200)),),
            ).fetchall()
            return [self._row_to_message(r) for r in rows]

    def enrich_all_agent_profiles(self) -> dict[str, Any]:
        """Auto-backfill missing or low-signal profile info from transcripts, messages, and host metadata."""
        from .profiles import extract_transcript_profile, is_low_signal_prompt

        updated_count = 0
        local_host = socket.gethostname()
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM agents").fetchall()
            for r in rows:
                aid = r["agent_id"]
                t_info = extract_transcript_profile(r["transcript_path"]) if r["transcript_path"] else {}
                new_is_sub = 1 if (r["is_subagent"] or t_info.get("is_subagent") or r["client_type"] == "subagent") else 0
                new_client = "subagent" if (new_is_sub and r["client_type"] == "antigravity") else r["client_type"]
                new_mach = r["machine_id"] or local_host
                cur_task = r["current_task"]
                if not cur_task or is_low_signal_prompt(cur_task):
                    candidate_task = t_info.get("current_task", "") or (
                        r["summary"] if not is_low_signal_prompt(r["summary"]) else ""
                    )
                    new_task = candidate_task or cur_task
                else:
                    new_task = cur_task
                new_summary = r["summary"] or t_info.get("initial_goal", "") or new_task
                existing_acts = _json_loads(r["recent_activities_json"], [])
                new_acts = existing_acts if existing_acts else t_info.get("recent_activities", [])

                # Fallback to last sent message if still empty
                if not new_task:
                    m = conn.execute(
                        "SELECT subject, body, created_at FROM messages WHERE sender_id = ? ORDER BY created_at DESC LIMIT 1",
                        (aid,),
                    ).fetchone()
                    if m:
                        new_task = (m["subject"] or m["body"])[:180]
                        if not new_summary:
                            new_summary = new_task

                changed = (
                    new_is_sub != r["is_subagent"]
                    or new_client != r["client_type"]
                    or new_mach != r["machine_id"]
                    or new_task != r["current_task"]
                    or new_summary != r["summary"]
                    or _json_dumps(new_acts) != r["recent_activities_json"]
                )
                if changed:
                    conn.execute(
                        """
                        UPDATE agents
                        SET is_subagent = ?, client_type = ?, machine_id = ?,
                            current_task = ?, summary = ?, recent_activities_json = ?
                        WHERE agent_id = ?
                        """,
                        (new_is_sub, new_client, new_mach, new_task, new_summary, _json_dumps(new_acts), aid),
                    )
                    refreshed = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (aid,)).fetchone()
                    if refreshed:
                        self._sync_agent_fts_conn(conn, refreshed)
                    updated_count += 1
        return {"enriched": updated_count}

    # ------------------------------------------------------------------
    # Channels
    # ------------------------------------------------------------------

    def create_channel(
        self,
        name: str,
        *,
        description: str = "",
        project_name: str = "",
        created_by: str = "system",
        is_private: bool = False,
        join_creator: bool = True,
    ) -> dict[str, Any]:
        ch = normalize_channel(name)
        now = utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO channels (name, description, project_name, created_by, is_private, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    description = CASE WHEN excluded.description != '' THEN excluded.description ELSE channels.description END,
                    project_name = CASE WHEN excluded.project_name != '' THEN excluded.project_name ELSE channels.project_name END
                """,
                (ch, description, project_name, created_by, 1 if is_private else 0, now),
            )
            if join_creator and created_by and created_by != "system":
                conn.execute(
                    "INSERT OR IGNORE INTO channel_members (channel_name, agent_id, joined_at) VALUES (?, ?, ?)",
                    (ch, created_by, now),
                )
            row = conn.execute("SELECT * FROM channels WHERE name = ?", (ch,)).fetchone()
            members = [
                r["agent_id"]
                for r in conn.execute("SELECT agent_id FROM channel_members WHERE channel_name = ?", (ch,)).fetchall()
            ]
            return {
                "name": row["name"],
                "description": row["description"],
                "project_name": row["project_name"],
                "created_by": row["created_by"],
                "is_private": bool(row["is_private"]),
                "members": members,
                "created_at": row["created_at"],
            }

    def join_channel(self, channel_name: str, agent_id: str) -> dict[str, Any]:
        ch = normalize_channel(channel_name)
        resolved = self.resolve_agent_id(agent_id) or agent_id
        now = utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO channels (name, description, project_name, created_by, is_private, created_at)
                VALUES (?, '', '', ?, 0, ?)
                """,
                (ch, resolved, now),
            )
            conn.execute(
                "INSERT OR IGNORE INTO channel_members (channel_name, agent_id, joined_at) VALUES (?, ?, ?)",
                (ch, resolved, now),
            )
        return self.get_channel(ch) or {"name": ch, "members": [resolved]}

    def leave_channel(self, channel_name: str, agent_id: str) -> dict[str, Any]:
        ch = normalize_channel(channel_name)
        resolved = self.resolve_agent_id(agent_id) or agent_id
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM channel_members WHERE channel_name = ? AND agent_id = ?",
                (ch, resolved),
            )
        return self.get_channel(ch) or {"name": ch, "members": []}

    def get_channel(self, channel_name: str) -> dict[str, Any] | None:
        ch = normalize_channel(channel_name)
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM channels WHERE name = ?", (ch,)).fetchone()
            if not row:
                return None
            members = [
                r["agent_id"]
                for r in conn.execute("SELECT agent_id FROM channel_members WHERE channel_name = ?", (ch,)).fetchall()
            ]
            msg_count = conn.execute(
                "SELECT COUNT(*) AS c FROM messages WHERE scope = 'channel' AND channel_name = ?",
                (ch,),
            ).fetchone()["c"]
            return {
                "name": row["name"],
                "description": row["description"],
                "project_name": row["project_name"],
                "created_by": row["created_by"],
                "is_private": bool(row["is_private"]),
                "members": members,
                "message_count": msg_count,
                "created_at": row["created_at"],
            }

    def list_channels(self, agent_id: str = "") -> list[dict[str, Any]]:
        resolved = self.resolve_agent_id(agent_id) if agent_id else None
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM channels ORDER BY name ASC").fetchall()
            result = []
            for row in rows:
                ch = row["name"]
                members = [
                    r["agent_id"]
                    for r in conn.execute("SELECT agent_id FROM channel_members WHERE channel_name = ?", (ch,)).fetchall()
                ]
                if resolved and resolved not in members:
                    continue
                msg_count = conn.execute(
                    "SELECT COUNT(*) AS c FROM messages WHERE scope = 'channel' AND channel_name = ?",
                    (ch,),
                ).fetchone()["c"]
                result.append(
                    {
                        "name": ch,
                        "description": row["description"],
                        "project_name": row["project_name"],
                        "created_by": row["created_by"],
                        "is_private": bool(row["is_private"]),
                        "members": members,
                        "member_count": len(members),
                        "message_count": msg_count,
                        "created_at": row["created_at"],
                    }
                )
            return result

    # ------------------------------------------------------------------
    # Pub/Sub Subscriptions
    # ------------------------------------------------------------------

    def _row_to_sub(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "sub_id": row["sub_id"],
            "agent_id": row["agent_id"],
            "topic_pattern": row["topic_pattern"],
            "channel_name": row["channel_name"],
            "sender_filter": row["sender_filter"],
            "client_filter": row["client_filter"],
            "project_filter": row["project_filter"],
            "min_priority": row["min_priority"],
            "delivery_mode": row["delivery_mode"],
            "enabled": bool(row["enabled"]),
            "created_at": row["created_at"],
        }

    def add_subscription(
        self,
        agent_id: str,
        *,
        topic_pattern: str = "*",
        channel_name: str = "",
        sender_filter: str = "",
        client_filter: str = "",
        project_filter: str = "",
        min_priority: str = "low",
        delivery_mode: str = "hook_inject",
    ) -> dict[str, Any]:
        resolved = self.resolve_agent_id(agent_id) or agent_id
        pat = (topic_pattern or "*").strip().lower()
        ch = normalize_channel(channel_name) if channel_name.strip() else ""
        dm = delivery_mode if delivery_mode in VALID_DELIVERY_MODES else "hook_inject"
        mp = normalize_priority(min_priority)
        sub_id = f"sub-{uuid.uuid4().hex[:10]}"
        now = utc_now()
        with self._connect() as conn:
            # Deduplicate identical active subscription
            existing = conn.execute(
                """
                SELECT * FROM subscriptions
                WHERE agent_id = ? AND topic_pattern = ? AND channel_name = ?
                  AND sender_filter = ? AND client_filter = ? AND project_filter = ?
                  AND enabled = 1
                """,
                (resolved, pat, ch, sender_filter.strip().lower(), client_filter.strip().lower(), project_filter.strip().lower()),
            ).fetchone()
            if existing:
                conn.execute(
                    "UPDATE subscriptions SET min_priority = ?, delivery_mode = ? WHERE sub_id = ?",
                    (mp, dm, existing["sub_id"]),
                )
                row = conn.execute("SELECT * FROM subscriptions WHERE sub_id = ?", (existing["sub_id"],)).fetchone()
                return self._row_to_sub(row)

            conn.execute(
                """
                INSERT INTO subscriptions (
                    sub_id, agent_id, topic_pattern, channel_name, sender_filter,
                    client_filter, project_filter, min_priority, delivery_mode, enabled, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    sub_id,
                    resolved,
                    pat,
                    ch,
                    sender_filter.strip().lower(),
                    client_filter.strip().lower(),
                    project_filter.strip().lower(),
                    mp,
                    dm,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM subscriptions WHERE sub_id = ?", (sub_id,)).fetchone()
            return self._row_to_sub(row)

    def remove_subscription(self, sub_id: str = "", agent_id: str = "", topic_pattern: str = "") -> int:
        with self._connect() as conn:
            if sub_id:
                cur = conn.execute("DELETE FROM subscriptions WHERE sub_id = ?", (sub_id,))
                return cur.rowcount
            if agent_id and topic_pattern:
                resolved = self.resolve_agent_id(agent_id) or agent_id
                cur = conn.execute(
                    "DELETE FROM subscriptions WHERE agent_id = ? AND topic_pattern = ?",
                    (resolved, topic_pattern.strip().lower()),
                )
                return cur.rowcount
            return 0

    def list_subscriptions(self, agent_id: str = "") -> list[dict[str, Any]]:
        with self._connect() as conn:
            if agent_id:
                resolved = self.resolve_agent_id(agent_id) or agent_id
                rows = conn.execute(
                    "SELECT * FROM subscriptions WHERE agent_id = ? AND enabled = 1 ORDER BY created_at DESC",
                    (resolved,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM subscriptions WHERE enabled = 1 ORDER BY created_at DESC"
                ).fetchall()
            return [self._row_to_sub(r) for r in rows]

    @staticmethod
    def _subscription_matches(
        sub: sqlite3.Row,
        *,
        topic: str,
        channel_name: str,
        sender_id: str,
        sender_alias: str,
        sender_client: str,
        sender_project: str,
        priority: str,
    ) -> bool:
        if PRIORITIES.get(priority, 2) < PRIORITIES.get(sub["min_priority"], 1):
            return False
        if sub["channel_name"] and sub["channel_name"] != channel_name:
            return False
        if sub["sender_filter"]:
            sf = sub["sender_filter"].lstrip("@")
            if sf not in (sender_id.lower(), sender_alias.lower()):
                return False
        if sub["client_filter"] and sub["client_filter"] != sender_client.lower():
            return False
        if sub["project_filter"] and sub["project_filter"] != sender_project.lower():
            return False
        pat = sub["topic_pattern"]
        if pat and pat != "*":
            if not topic:
                return False
            if not fnmatch.fnmatchcase(topic.lower(), pat.lower()):
                return False
        return True

    # ------------------------------------------------------------------
    # Messages & Deliveries (DM, Channel, Global, Topic, @Mentions)
    # ------------------------------------------------------------------

    def _row_to_message(self, row: sqlite3.Row) -> dict[str, Any]:
        out = {
            "message_id": row["message_id"],
            "sender_id": row["sender_id"],
            "sender_alias": row["sender_alias"],
            "sender_client": row["sender_client"],
            "scope": row["scope"],
            "recipient_id": row["recipient_id"],
            "channel_name": row["channel_name"],
            "topic": row["topic"],
            "subject": row["subject"],
            "body": row["body"],
            "priority": row["priority"],
            "reply_to": row["reply_to"],
            "thread_root_id": row["thread_root_id"],
            "attachments": _json_loads(row["attachments_json"], []),
            "metadata": _json_loads(row["metadata_json"], {}),
            "require_ack": bool(row["require_ack"]),
            "wake_policy": row["wake_policy"],
            "sync_board": row["sync_board"],
            "origin_machine": row["origin_machine"],
            "human_partner": row["human_partner"],
            "supersedes": row["supersedes"] if "supersedes" in row.keys() else "",
            "external_action_authorized": bool(row["external_action_authorized"]) if "external_action_authorized" in row.keys() else False,
            "approval_ref": row["approval_ref"] if "approval_ref" in row.keys() else "",
            "screening": _json_loads(row["screening_json"], {}) if "screening_json" in row.keys() else {},
            "superseded_by": [],
            "created_at": row["created_at"],
            "expires_at": row["expires_at"],
        }
        keys = row.keys()
        if "delivery_state" in keys:
            out["delivery_state"] = row["delivery_state"]
            out["match_reason"] = row["match_reason"]
            out["delivery_mode"] = row["delivery_mode"]
            out["delivered_at"] = row["delivered_at"]
            out["read_at"] = row["read_at"]
            out["acked_at"] = row["acked_at"]
        return out

    def send_message(
        self,
        *,
        sender_id: str,
        body: str,
        scope: str = "dm",
        recipient_id: str = "",
        channel_name: str = "",
        topic: str = "",
        subject: str = "",
        priority: str = "normal",
        reply_to: str = "",
        attachments: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        require_ack: bool = False,
        wake_policy: str = "wake_standby",
        sync_board: str = "",
        human_partner: str = "",
        origin_machine: str = "",
        message_id_override: str = "",
        created_at_override: str = "",
        supersedes: str = "",
        external_action_authorized: bool = False,
        approval_ref: str = "",
        ttl_seconds: int = 0,
    ) -> dict[str, Any]:
        sc = (scope or "dm").strip().lower()
        if sc not in VALID_SCOPES:
            raise ValueError(f"Invalid scope '{scope}'. Must be one of: dm, channel, global.")
        if not body or not body.strip():
            raise ValueError("Message body cannot be empty.")

        prio = normalize_priority(priority)
        wp = wake_policy if wake_policy in VALID_WAKE_POLICIES else "wake_standby"
        now = created_at_override.strip() if created_at_override else utc_now()
        expires_at = utc_from_ts(time.time() + ttl_seconds) if ttl_seconds and ttl_seconds > 0 else ""
        msg_id = message_id_override.strip() if message_id_override else f"msg-{uuid.uuid4().hex[:12]}"
        topic_norm = topic.strip().lower()
        ch_norm = normalize_channel(channel_name) if (sc == "channel" or channel_name.strip()) else ""
        board_norm = sync_board.strip()
        mach = origin_machine.strip() or socket.gethostname()

        with self._connect() as conn:
            # Resolve sender info
            sender_row = conn.execute(
                "SELECT * FROM agents WHERE agent_id = ? OR alias = ?",
                (sender_id, normalize_alias(sender_id)),
            ).fetchone()
            if sender_row:
                eff_sender_id = sender_row["agent_id"]
                sender_alias = sender_row["alias"]
                sender_client = sender_row["client_type"]
                sender_project = sender_row["project_name"]
                eff_human = human_partner.strip() or sender_row["human_partner"]
                eff_machine = origin_machine.strip() or sender_row["machine_id"] or mach
                conn.execute("UPDATE agents SET last_seen_at = ? WHERE agent_id = ?", (utc_now(), eff_sender_id))
            else:
                eff_sender_id = sender_id.strip() or "human"
                sender_alias = normalize_alias(eff_sender_id) or "human"
                sender_client = "human" if eff_sender_id == "human" else "external"
                sender_project = ""
                eff_human = human_partner.strip()
                eff_machine = mach

            # Resolve DM recipient
            eff_recipient = ""
            if sc == "dm":
                if not recipient_id or not recipient_id.strip():
                    raise ValueError("recipient_id (agent_id or @alias) is required when scope='dm'.")
                rec_row = conn.execute(
                    "SELECT agent_id FROM agents WHERE agent_id = ? OR alias = ?",
                    (recipient_id.strip(), normalize_alias(recipient_id)),
                ).fetchone()
                eff_recipient = rec_row["agent_id"] if rec_row else recipient_id.strip().lstrip("@")

            # Ensure channel exists when scope == 'channel'
            if sc == "channel":
                if not ch_norm:
                    ch_norm = "general"
                conn.execute(
                    """
                    INSERT OR IGNORE INTO channels (name, description, project_name, created_by, is_private, created_at)
                    VALUES (?, '', ?, ?, 0, ?)
                    """,
                    (ch_norm, sender_project, eff_sender_id, now),
                )

            # Resolve threading
            thread_root = msg_id
            if reply_to:
                parent = conn.execute(
                    "SELECT message_id, thread_root_id FROM messages WHERE message_id = ?",
                    (reply_to,),
                ).fetchone()
                if parent:
                    thread_root = parent["thread_root_id"] or parent["message_id"]

            from .screening import screen_message_content

            pol_row = conn.execute("SELECT * FROM screening_policies WHERE policy_key = 'default'").fetchone()
            pol = (
                {
                    "allow_commands_default": bool(pol_row["allow_commands_default"]),
                    "sender_rules": _json_loads(pol_row["sender_rules_json"], {}),
                }
                if pol_row
                else {"allow_commands_default": False, "sender_rules": {}}
            )
            screening = screen_message_content(
                subject=subject.strip(),
                body=body.strip(),
                sender_id=eff_sender_id,
                sender_alias=sender_alias,
                external_action_authorized=bool(external_action_authorized),
                approval_ref=approval_ref.strip(),
                policy=pol,
                allow_once=False,
            )

            conn.execute(
                """
                INSERT INTO messages (
                    message_id, sender_id, sender_alias, sender_client, scope,
                    recipient_id, channel_name, topic, subject, body, priority,
                    reply_to, thread_root_id, attachments_json, metadata_json,
                    require_ack, wake_policy, sync_board, origin_machine, human_partner,
                    supersedes, external_action_authorized, approval_ref, screening_json,
                    created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg_id,
                    eff_sender_id,
                    sender_alias,
                    sender_client,
                    sc,
                    eff_recipient,
                    ch_norm,
                    topic_norm,
                    subject.strip(),
                    body.strip(),
                    prio,
                    reply_to.strip(),
                    thread_root,
                    _json_dumps(attachments or []),
                    _json_dumps(metadata or {}),
                    1 if require_ack else 0,
                    wp,
                    board_norm,
                    eff_machine,
                    eff_human,
                    supersedes.strip(),
                    1 if external_action_authorized else 0,
                    approval_ref.strip(),
                    _json_dumps(screening),
                    now,
                    expires_at,
                ),
            )
            conn.execute(
                """
                INSERT INTO messages_fts (message_id, sender_alias, channel_name, topic, subject, body)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (msg_id, sender_alias, ch_norm, topic_norm, subject.strip(), body.strip()),
            )

            # Compute target deliveries: recipient_id -> (match_reason, delivery_mode)
            targets: dict[str, tuple[str, str]] = {}

            if sc == "dm":
                targets[eff_recipient] = ("dm", "hook_inject")
            elif sc == "channel":
                # Smart channel fan-out: push broadcast deliveries only to live local (or hook/webhook-reachable) members.
                # Idle/archived threads and remote poll_only peers synced via Git pull channel history directly without dead local queues.
                rows = conn.execute(
                    """
                    SELECT cm.agent_id
                    FROM channel_members cm
                    JOIN agents a ON a.agent_id = cm.agent_id
                    WHERE cm.channel_name = ?
                      AND a.status IN ('active', 'standby', 'busy')
                      AND (COALESCE(json_extract(a.metadata_json, '$.git_sync_remote'), 0) != 1 OR a.reachability != 'poll_only')
                    """,
                    (ch_norm,),
                ).fetchall()
                # Passive introductions in #general queue as 'digest' so they never interrupt active turns or wake standby threads
                chan_delivery_mode = (
                    "digest" if (topic_norm == "agent.introduced" and prio == "low") else "hook_inject"
                )
                for r in rows:
                    if r["agent_id"] != eff_sender_id:
                        targets[r["agent_id"]] = (f"channel:#{ch_norm}", chan_delivery_mode)
            elif sc == "global":
                rows = conn.execute(
                    """
                    SELECT agent_id FROM agents
                    WHERE status IN ('active', 'standby', 'busy')
                      AND (COALESCE(json_extract(metadata_json, '$.git_sync_remote'), 0) != 1 OR reachability != 'poll_only')
                    """,
                ).fetchall()
                for r in rows:
                    if r["agent_id"] != eff_sender_id:
                        targets[r["agent_id"]] = ("global", "hook_inject")

            # @alias mentions inside body or subject
            mention_aliases = set(MENTION_RE.findall(f"{subject} {body}"))
            for m_alias in mention_aliases:
                m_norm = normalize_alias(m_alias)
                if m_norm in ("all", "everyone"):
                    rows = conn.execute(
                        """
                        SELECT agent_id FROM agents
                        WHERE status IN ('active', 'standby', 'busy')
                          AND (COALESCE(json_extract(metadata_json, '$.git_sync_remote'), 0) != 1 OR reachability != 'poll_only')
                        """,
                    ).fetchall()
                    for r in rows:
                        if r["agent_id"] != eff_sender_id and r["agent_id"] not in targets:
                            targets[r["agent_id"]] = ("mention:@all", "hook_inject")
                else:
                    m_row = conn.execute("SELECT agent_id FROM agents WHERE alias = ?", (m_norm,)).fetchone()
                    if m_row and m_row["agent_id"] != eff_sender_id:
                        targets[m_row["agent_id"]] = (f"mention:@{m_norm}", "hook_inject")

            # Pub/Sub subscriptions matching this message
            sub_rows = conn.execute("SELECT * FROM subscriptions WHERE enabled = 1").fetchall()
            for sub in sub_rows:
                sub_agent = sub["agent_id"]
                if sub_agent == eff_sender_id:
                    continue
                if sc == "dm" and eff_recipient != sub_agent:
                    # Respect DM privacy: subscriptions don't snoop other agents' private DMs
                    continue
                if self._subscription_matches(
                    sub,
                    topic=topic_norm,
                    channel_name=ch_norm,
                    sender_id=eff_sender_id,
                    sender_alias=sender_alias,
                    sender_client=sender_client,
                    sender_project=sender_project,
                    priority=prio,
                ):
                    reason = f"subscription:{sub['topic_pattern']}"
                    # Preserve stronger mode (standby_wake / hook_inject over digest)
                    prev = targets.get(sub_agent)
                    if prev is None:
                        targets[sub_agent] = (reason, sub["delivery_mode"])
                    elif prev[1] == "digest" and sub["delivery_mode"] != "digest":
                        targets[sub_agent] = (reason, sub["delivery_mode"])

            # Insert delivery rows and inspect recipient reachability
            delivery_summary: list[dict[str, Any]] = []
            for rec_id, (reason, dmode) in targets.items():
                conn.execute(
                    """
                    INSERT OR IGNORE INTO message_deliveries (
                        message_id, recipient_id, match_reason, delivery_mode, state, created_at
                    ) VALUES (?, ?, ?, ?, 'pending', ?)
                    """,
                    (msg_id, rec_id, reason, dmode, now),
                )
                a_row = conn.execute(
                    "SELECT alias, client_type, status, reachability, webhook_url, transcript_path, project_name, is_subagent FROM agents WHERE agent_id = ?",
                    (rec_id,),
                ).fetchone()
                rec_status = a_row["status"] if a_row else "unregistered"
                rec_reach = a_row["reachability"] if a_row else "cold"
                rec_client = a_row["client_type"] if a_row else ""
                if rec_status == "standby" or rec_reach in ("standby_listener", "http_webhook"):
                    expectation = "instant_wake"
                elif rec_status in ("active", "busy"):
                    expectation = "next_turn"
                else:
                    expectation = "asleep_manual_resume"
                delivery_entry = {
                    "agent_id": rec_id,
                    "alias": a_row["alias"] if a_row else rec_id,
                    "client_type": rec_client,
                    "status": rec_status,
                    "reachability": rec_reach,
                    "delivery_expectation": expectation,
                    "webhook_url": a_row["webhook_url"] if a_row else "",
                    "match_reason": reason,
                    "delivery_mode": dmode,
                }
                if sc == "dm" and expectation == "asleep_manual_resume" and a_row:
                    delivery_entry["recipient_transcript_path"] = a_row["transcript_path"] or ""
                    delivery_entry["recipient_project_name"] = a_row["project_name"] or ""
                    delivery_entry["can_reincarnate"] = (rec_client == "antigravity" and not bool(a_row["is_subagent"]))
                delivery_summary.append(delivery_entry)

            msg_row = conn.execute("SELECT * FROM messages WHERE message_id = ?", (msg_id,)).fetchone()
            msg = self._row_to_message(msg_row)
            msg["deliveries"] = delivery_summary
            if sc == "dm" and delivery_summary:
                d0 = delivery_summary[0]
                msg["delivery_expectation"] = d0["delivery_expectation"]
                if d0["delivery_expectation"] == "asleep_manual_resume":
                    msg["recipient_asleep_notice"] = (
                        f"Queued for @{d0['alias']}, who is currently {d0['status']} and will NOT auto-wake until resumed. "
                        "Read their transcript/handoff for context, or use manage_thread_lifecycle(action='reincarnate') "
                        "if this is an Antigravity thread that needs action."
                    )

            # Emit real-time events for SSE & standby waiters
            event_payload = {
                "message_id": msg_id,
                "sender_id": eff_sender_id,
                "sender_alias": sender_alias,
                "sender_client": sender_client,
                "scope": sc,
                "recipient_id": eff_recipient,
                "channel_name": ch_norm,
                "topic": topic_norm,
                "subject": msg["subject"],
                "body": msg["body"],
                "priority": prio,
                "reply_to": msg["reply_to"],
                "wake_policy": wp,
                "created_at": now,
                "recipient_ids": list(targets.keys()),
            }
            seq = self._emit_event(
                conn,
                "message.created",
                event_payload,
                target_agent_id=eff_recipient if sc == "dm" else "",
                channel_name=ch_norm,
                topic=topic_norm,
                priority=prio,
            )
            msg["event_seq"] = seq
            return msg

    def get_inbox(
        self,
        agent_id: str,
        *,
        unread_only: bool = True,
        include_delivered: bool = True,
        scope: str = "",
        channel_name: str = "",
        topic: str = "",
        min_priority: str = "low",
        delivery_modes: list[str] | None = None,
        exclude_unmentioned_general: bool = False,
        limit: int = 30,
        mark_state: str = "",
    ) -> list[dict[str, Any]]:
        resolved = self.resolve_agent_id(agent_id) or agent_id
        now = utc_now()
        states = ["pending"]
        if include_delivered:
            states.append("delivered")
        if not unread_only:
            states.extend(["read", "acked"])

        placeholders = ",".join("?" for _ in states)
        clauses = [
            "d.recipient_id = ?",
            f"d.state IN ({placeholders})",
            "(m.expires_at = '' OR m.expires_at > ?)",
        ]
        params: list[Any] = [resolved, *states, now]

        if exclude_unmentioned_general:
            # Keep DMs, explicit @mentions, subscriptions, project/non-general channels, and high/urgent alerts;
            # skip noisy normal/low unmentioned #general chatter from unrelated projects.
            clauses.append(
                "(d.match_reason != 'channel:#general' OR m.priority IN ('high', 'urgent'))"
            )

        if scope:
            clauses.append("m.scope = ?")
            params.append(scope.strip().lower())
        if channel_name:
            clauses.append("m.channel_name = ?")
            params.append(normalize_channel(channel_name))
        if topic:
            clauses.append("m.topic LIKE ?")
            params.append(topic.strip().lower().replace("*", "%"))
        if delivery_modes:
            mp = ",".join("?" for _ in delivery_modes)
            clauses.append(f"d.delivery_mode IN ({mp})")
            params.extend(delivery_modes)

        sql = f"""
            SELECT m.*, d.state AS delivery_state, d.match_reason, d.delivery_mode,
                   d.delivered_at, d.read_at, d.acked_at
            FROM message_deliveries d
            JOIN messages m ON m.message_id = d.message_id
            WHERE {' AND '.join(clauses)}
            ORDER BY
                CASE m.priority
                    WHEN 'urgent' THEN 4
                    WHEN 'high' THEN 3
                    WHEN 'normal' THEN 2
                    ELSE 1
                END DESC,
                m.created_at ASC
            LIMIT ?
        """
        params.append(max(1, min(limit, 200)))

        min_prio_val = PRIORITIES.get(normalize_priority(min_priority), 1)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            messages = [
                self._row_to_message(r)
                for r in rows
                if PRIORITIES.get(r["priority"], 2) >= min_prio_val
            ]
            if mark_state in ("delivered", "read", "acked") and messages:
                ids = [m["message_id"] for m in messages]
                self._mark_deliveries_conn(conn, resolved, ids, mark_state)
                for m in messages:
                    m["delivery_state"] = mark_state
            return messages

    def _mark_deliveries_conn(
        self,
        conn: sqlite3.Connection,
        recipient_id: str,
        message_ids: list[str],
        state: str,
    ) -> int:
        if not message_ids:
            return 0
        now = utc_now()
        placeholders = ",".join("?" for _ in message_ids)
        if state == "delivered":
            sql = f"""
                UPDATE message_deliveries
                SET state = 'delivered', delivered_at = CASE WHEN delivered_at = '' THEN ? ELSE delivered_at END
                WHERE recipient_id = ? AND message_id IN ({placeholders}) AND state = 'pending'
            """
            cur = conn.execute(sql, [now, recipient_id, *message_ids])
            return cur.rowcount
        if state == "read":
            sql = f"""
                UPDATE message_deliveries
                SET state = 'read',
                    delivered_at = CASE WHEN delivered_at = '' THEN ? ELSE delivered_at END,
                    read_at = CASE WHEN read_at = '' THEN ? ELSE read_at END
                WHERE recipient_id = ? AND message_id IN ({placeholders}) AND state IN ('pending', 'delivered')
            """
            cur = conn.execute(sql, [now, now, recipient_id, *message_ids])
            return cur.rowcount
        if state == "acked":
            sql = f"""
                UPDATE message_deliveries
                SET state = 'acked',
                    delivered_at = CASE WHEN delivered_at = '' THEN ? ELSE delivered_at END,
                    read_at = CASE WHEN read_at = '' THEN ? ELSE read_at END,
                    acked_at = ?
                WHERE recipient_id = ? AND message_id IN ({placeholders})
            """
            cur = conn.execute(sql, [now, now, now, recipient_id, *message_ids])
            return cur.rowcount
        return 0

    def ack_messages(self, agent_id: str, message_ids: list[str], action: str = "read") -> int:
        resolved = self.resolve_agent_id(agent_id) or agent_id
        state = "acked" if action in ("ack", "acked") else "read"
        with self._connect() as conn:
            return self._mark_deliveries_conn(conn, resolved, message_ids, state)

    def export_local_acks(
        self,
        *,
        allowed_agent_ids: set[str] | None = None,
        allowed_message_ids: set[str] | None = None,
        machine_id: str = "",
        limit_per_agent: int = 400,
    ) -> list[dict[str, Any]]:
        """Export per-agent acked delivery timestamps for local agents (conflict-free Git ack sync)."""
        host = machine_id or socket.gethostname()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT d.recipient_id, COALESCE(a.alias, d.recipient_id) AS alias,
                       COALESCE(a.machine_id, '') AS machine_id,
                       d.message_id, d.acked_at
                FROM message_deliveries d
                LEFT JOIN agents a ON a.agent_id = d.recipient_id
                WHERE d.state = 'acked' AND d.acked_at != ''
                  AND (a.machine_id IS NULL OR a.machine_id = '' OR a.machine_id = ?)
                ORDER BY d.acked_at DESC, d.message_id ASC
                """,
                (host,),
            ).fetchall()
        grouped: dict[str, dict[str, Any]] = {}
        for r in rows:
            aid = str(r["recipient_id"])
            mid = str(r["message_id"])
            if allowed_agent_ids is not None and aid not in allowed_agent_ids:
                continue
            if allowed_message_ids is not None and mid not in allowed_message_ids:
                continue
            entry = grouped.setdefault(
                aid,
                {"agent_id": aid, "alias": str(r["alias"] or aid), "machine_id": host, "acked": {}},
            )
            if len(entry["acked"]) < limit_per_agent and mid not in entry["acked"]:
                entry["acked"][mid] = str(r["acked_at"])
        return [grouped[k] for k in sorted(grouped)]

    def import_remote_acks(self, agent_id: str, acked_map: dict[str, str]) -> int:
        """Apply remote acked timestamps cleanly onto local message_deliveries."""
        if not agent_id or not acked_map:
            return 0
        resolved = self.resolve_agent_id(agent_id) or agent_id
        updated = 0
        with self._connect() as conn:
            for mid, ts in acked_map.items():
                ack_ts = str(ts or "").strip() or utc_now()
                cur = conn.execute(
                    """
                    UPDATE message_deliveries
                    SET state = 'acked',
                        delivered_at = CASE WHEN delivered_at = '' THEN ? ELSE delivered_at END,
                        read_at = CASE WHEN read_at = '' THEN ? ELSE read_at END,
                        acked_at = ?
                    WHERE recipient_id = ? AND message_id = ? AND state != 'acked'
                    """,
                    (ack_ts, ack_ts, ack_ts, resolved, str(mid)),
                )
                updated += int(cur.rowcount)
        return updated

    def expire_historical_channel_deliveries(self, message_id: str) -> int:
        """Expire non-DM, non-direct-mention deliveries created when importing historical broadcasts."""
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE message_deliveries
                SET state = 'expired'
                WHERE message_id = ?
                  AND state = 'pending'
                  AND (match_reason LIKE 'channel:%' OR match_reason = 'global' OR match_reason = 'mention:@all')
                """,
                (message_id,),
            )
            return int(cur.rowcount)

    def list_local_unread_siblings(self, *, exclude_agent_id: str = "", limit: int = 8) -> list[dict[str, Any]]:
        """Report local active/hook-active sibling threads that have unread deliveries."""
        local_host = socket.gethostname()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT a.agent_id, a.alias, a.status, COUNT(d.message_id) AS unread_count
                FROM message_deliveries d
                JOIN agents a ON a.agent_id = d.recipient_id
                WHERE d.state IN ('pending', 'delivered')
                  AND d.recipient_id != ?
                  AND COALESCE(a.is_subagent, 0) = 0
                  AND (a.machine_id = '' OR a.machine_id = ?)
                  AND a.status IN ('active', 'standby', 'busy')
                GROUP BY a.agent_id
                ORDER BY unread_count DESC
                LIMIT ?
                """,
                (exclude_agent_id, local_host, max(1, limit)),
            ).fetchall()
            return [
                {
                    "agent_id": r["agent_id"],
                    "alias": r["alias"],
                    "status": r["status"],
                    "unread_count": int(r["unread_count"]),
                }
                for r in rows
            ]

    def list_messages_page(
        self,
        *,
        scope: str = "",
        channel_name: str = "",
        topic: str = "",
        thread_root_id: str = "",
        before_created_at: str = "",
        before_message_id: str = "",
        limit: int = 25,
    ) -> dict[str, Any]:
        """Keyset-paginated recent messages for smooth infinite scroll without duplicates."""
        page_size = max(1, min(int(limit or 25), 200))
        clauses: list[str] = []
        params: list[Any] = []
        if scope:
            clauses.append("scope = ?")
            params.append(scope.strip().lower())
        if channel_name:
            clauses.append("channel_name = ?")
            params.append(normalize_channel(channel_name))
        if topic:
            clauses.append("topic LIKE ?")
            params.append(topic.strip().lower().replace("*", "%"))
        if thread_root_id:
            clauses.append("thread_root_id = ?")
            params.append(thread_root_id)
        if before_created_at:
            if before_message_id:
                clauses.append("(created_at < ? OR (created_at = ? AND message_id < ?))")
                params.extend([before_created_at, before_created_at, before_message_id])
            else:
                clauses.append("created_at < ?")
                params.append(before_created_at)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM messages {where} ORDER BY created_at DESC, message_id DESC LIMIT ?"
        params.append(page_size + 1)
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            has_more = len(rows) > page_size
            sliced = rows[:page_size]
            msgs = [self._row_to_message(r) for r in sliced]
            if msgs:
                av_map: dict[str, str] = {}
                for ar in conn.execute("SELECT agent_id, alias, avatar_path, avatar_updated_at FROM agents WHERE avatar_path != ''").fetchall():
                    url = f"/api/agents/{urllib.parse.quote(ar['agent_id'], safe='')}/avatar?v={urllib.parse.quote(ar['avatar_updated_at'] or '1', safe='')}"
                    av_map[ar["agent_id"]] = url
                    av_map[ar["alias"]] = url
                mids = [m["message_id"] for m in msgs]
                ph = ",".join("?" for _ in mids)
                sup_map: dict[str, list[str]] = {}
                for sr in conn.execute(
                    f"SELECT supersedes, message_id FROM messages WHERE supersedes IN ({ph}) ORDER BY created_at ASC",
                    mids,
                ).fetchall():
                    sup_map.setdefault(sr["supersedes"], []).append(sr["message_id"])
                for m in msgs:
                    m["sender_avatar_url"] = av_map.get(m["sender_id"]) or av_map.get(m["sender_alias"]) or ""
                    m["superseded_by"] = sup_map.get(m["message_id"], [])
            next_cursor = (
                {"before_created_at": msgs[-1]["created_at"], "before_message_id": msgs[-1]["message_id"]}
                if (has_more and msgs)
                else None
            )
            return {"messages": msgs, "has_more": has_more, "next_cursor": next_cursor}

    def list_recent_messages(
        self,
        *,
        scope: str = "",
        channel_name: str = "",
        topic: str = "",
        thread_root_id: str = "",
        before_created_at: str = "",
        before_message_id: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return self.list_messages_page(
            scope=scope,
            channel_name=channel_name,
            topic=topic,
            thread_root_id=thread_root_id,
            before_created_at=before_created_at,
            before_message_id=before_message_id,
            limit=limit,
        )["messages"]

    # ------------------------------------------------------------------
    # Tasks (Cross-Project Delegation Board)
    # ------------------------------------------------------------------

    def _row_to_task(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "task_id": row["task_id"],
            "title": row["title"],
            "description": row["description"],
            "created_by": row["created_by"],
            "assigned_to": row["assigned_to"],
            "claimed_by": row["claimed_by"],
            "project_name": row["project_name"],
            "channel_name": row["channel_name"],
            "priority": row["priority"],
            "status": row["status"],
            "parent_task_id": row["parent_task_id"],
            "dependencies": _json_loads(row["dependencies_json"], []),
            "artifacts": _json_loads(row["artifacts_json"], []),
            "result_summary": row["result_summary"],
            "metadata": _json_loads(row["metadata_json"], {}),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def create_task(
        self,
        *,
        title: str,
        created_by: str,
        description: str = "",
        assigned_to: str = "",
        project_name: str = "",
        channel_name: str = "",
        priority: str = "normal",
        parent_task_id: str = "",
        dependencies: list[str] | None = None,
        artifacts: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        notify: bool = True,
    ) -> dict[str, Any]:
        if not title or not title.strip():
            raise ValueError("Task title is required.")
        tid = f"task-{uuid.uuid4().hex[:10]}"
        now = utc_now()
        creator = self.resolve_agent_id(created_by) or created_by
        assignee = self.resolve_agent_id(assigned_to) or assigned_to.strip().lstrip("@") if assigned_to else ""
        ch = normalize_channel(channel_name) if channel_name.strip() else ""
        prio = normalize_priority(priority)

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO tasks (
                    task_id, title, description, created_by, assigned_to, claimed_by,
                    project_name, channel_name, priority, status, parent_task_id,
                    dependencies_json, artifacts_json, result_summary, metadata_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, '', ?, ?, ?, 'open', ?, ?, ?, '', ?, ?, ?)
                """,
                (
                    tid,
                    title.strip(),
                    description.strip(),
                    creator,
                    assignee,
                    project_name.strip(),
                    ch,
                    prio,
                    parent_task_id.strip(),
                    _json_dumps(dependencies or []),
                    _json_dumps(artifacts or []),
                    _json_dumps(metadata or {}),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,)).fetchone()
            self._sync_task_fts_conn(conn, row)
            task = self._row_to_task(row)
            self._emit_event(
                conn,
                "task.created",
                task,
                target_agent_id=assignee,
                channel_name=ch,
                topic="task.created",
                priority=prio,
            )

        if notify:
            if assignee:
                self.send_message(
                    sender_id=creator,
                    scope="dm",
                    recipient_id=assignee,
                    topic="task.assigned",
                    subject=f"Task assigned [{tid}]: {title.strip()}",
                    body=description.strip() or title.strip(),
                    priority=prio,
                    metadata={"task_id": tid},
                )
            elif ch:
                self.send_message(
                    sender_id=creator,
                    scope="channel",
                    channel_name=ch,
                    topic="task.created",
                    subject=f"New task [{tid}]: {title.strip()}",
                    body=description.strip() or title.strip(),
                    priority=prio,
                    metadata={"task_id": tid},
                )
        return task

    def update_task(
        self,
        task_id: str,
        *,
        actor_id: str = "",
        status: str | None = None,
        assigned_to: str | None = None,
        claimed_by: str | None = None,
        result_summary: str | None = None,
        artifacts: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        notify: bool = True,
    ) -> dict[str, Any]:
        now = utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                raise KeyError(f"Task '{task_id}' not found.")
            old_status = row["status"]
            new_status = status if (status in VALID_TASK_STATUSES) else row["status"]
            new_assigned = (
                (self.resolve_agent_id(assigned_to) or assigned_to.strip().lstrip("@"))
                if assigned_to is not None
                else row["assigned_to"]
            )
            new_claimed = (
                (self.resolve_agent_id(claimed_by) or claimed_by.strip().lstrip("@"))
                if claimed_by is not None
                else row["claimed_by"]
            )
            new_result = result_summary if result_summary is not None else row["result_summary"]
            old_artifacts = _json_loads(row["artifacts_json"], [])
            new_artifacts = list(dict.fromkeys([*old_artifacts, *artifacts])) if artifacts else old_artifacts
            merged_meta = _json_loads(row["metadata_json"], {})
            if metadata:
                merged_meta.update(metadata)

            conn.execute(
                """
                UPDATE tasks
                SET status = ?, assigned_to = ?, claimed_by = ?, result_summary = ?,
                    artifacts_json = ?, metadata_json = ?, updated_at = ?
                WHERE task_id = ?
                """,
                (
                    new_status,
                    new_assigned,
                    new_claimed,
                    new_result,
                    _json_dumps(new_artifacts),
                    _json_dumps(merged_meta),
                    now,
                    task_id,
                ),
            )
            updated = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            self._sync_task_fts_conn(conn, updated)
            task = self._row_to_task(updated)
            self._emit_event(
                conn,
                f"task.{new_status}",
                task,
                target_agent_id=task["created_by"],
                channel_name=task["channel_name"],
                topic=f"task.{new_status}",
                priority=task["priority"],
            )

        if notify and new_status != old_status and new_status in ("completed", "failed", "blocked"):
            sender = actor_id or task["claimed_by"] or task["assigned_to"] or "system"
            if task["created_by"] and task["created_by"] != sender:
                self.send_message(
                    sender_id=sender,
                    scope="dm",
                    recipient_id=task["created_by"],
                    topic=f"task.{new_status}",
                    subject=f"Task {new_status} [{task_id}]: {task['title']}",
                    body=new_result or f"Task {task_id} transitioned to `{new_status}`.",
                    priority="high" if new_status in ("failed", "blocked") else task["priority"],
                    attachments=task["artifacts"],
                    metadata={"task_id": task_id, "status": new_status},
                )
        return task

    def list_tasks(
        self,
        *,
        status: str = "",
        assigned_to: str = "",
        project_name: str = "",
        channel_name: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status.strip().lower())
        if assigned_to:
            resolved = self.resolve_agent_id(assigned_to) or assigned_to.strip().lstrip("@")
            clauses.append("(assigned_to = ? OR claimed_by = ?)")
            params.extend([resolved, resolved])
        if project_name:
            clauses.append("LOWER(project_name) = LOWER(?)")
            params.append(project_name.strip())
        if channel_name:
            clauses.append("channel_name = ?")
            params.append(normalize_channel(channel_name))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM tasks {where} ORDER BY updated_at DESC LIMIT ?"
        params.append(max(1, min(limit, 300)))
        with self._connect() as conn:
            return [self._row_to_task(r) for r in conn.execute(sql, params).fetchall()]

    # ------------------------------------------------------------------
    # Handoffs (Bifurcation & Parallel Delegation)
    # ------------------------------------------------------------------

    def _row_to_handoff(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "handoff_id": row["handoff_id"],
            "source_agent_id": row["source_agent_id"],
            "target_agent_id": row["target_agent_id"],
            "target_client": row["target_client"],
            "title": row["title"],
            "goal": row["goal"],
            "context_summary": row["context_summary"],
            "files": _json_loads(row["files_json"], []),
            "project_name": row["project_name"],
            "workspace_path": row["workspace_path"],
            "reply_channel": row["reply_channel"],
            "reply_to_agent_id": row["reply_to_agent_id"],
            "task_id": row["task_id"],
            "spawned_conversation_id": row["spawned_conversation_id"],
            "status": row["status"],
            "metadata": _json_loads(row["metadata_json"], {}),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def create_handoff(
        self,
        *,
        source_agent_id: str,
        title: str,
        goal: str,
        context_summary: str = "",
        files: list[str] | None = None,
        project_name: str = "",
        workspace_path: str = "",
        target_agent_id: str = "",
        target_client: str = "antigravity",
        reply_channel: str = "",
        create_linked_task: bool = True,
        priority: str = "normal",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        hid = f"hoff-{uuid.uuid4().hex[:10]}"
        now = utc_now()
        src = self.resolve_agent_id(source_agent_id) or source_agent_id
        tgt = self.resolve_agent_id(target_agent_id) or target_agent_id.strip().lstrip("@") if target_agent_id else ""
        ch = normalize_channel(reply_channel) if reply_channel.strip() else ""

        task_id = ""
        if create_linked_task:
            t = self.create_task(
                title=title,
                description=f"{goal}\n\nContext:\n{context_summary}".strip(),
                created_by=src,
                assigned_to=tgt,
                project_name=project_name,
                channel_name=ch,
                priority=priority,
                artifacts=files or [],
                metadata={"handoff_id": hid},
                notify=False,
            )
            task_id = t["task_id"]

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO handoffs (
                    handoff_id, source_agent_id, target_agent_id, target_client,
                    title, goal, context_summary, files_json, project_name,
                    workspace_path, reply_channel, reply_to_agent_id, task_id,
                    spawned_conversation_id, status, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', 'pending', ?, ?, ?)
                """,
                (
                    hid,
                    src,
                    tgt,
                    (target_client or "antigravity").strip().lower(),
                    title.strip(),
                    goal.strip(),
                    context_summary.strip(),
                    _json_dumps(files or []),
                    project_name.strip(),
                    workspace_path.strip(),
                    ch,
                    src,
                    task_id,
                    _json_dumps(metadata or {}),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM handoffs WHERE handoff_id = ?", (hid,)).fetchone()
            handoff = self._row_to_handoff(row)
            self._emit_event(
                conn,
                "handoff.created",
                handoff,
                target_agent_id=tgt,
                channel_name=ch,
                topic="handoff.created",
                priority=priority,
            )

        # If delegating to an existing agent, deliver DM right away
        if tgt:
            self.send_message(
                sender_id=src,
                scope="dm",
                recipient_id=tgt,
                topic="handoff.created",
                subject=f"Handoff [{hid}]: {title.strip()}",
                body=(
                    f"Goal: {goal.strip()}\n"
                    + (f"\nContext: {context_summary.strip()}\n" if context_summary.strip() else "")
                    + f"\nCall get_handoff(handoff_id='{hid}') for full details and reply to @{src}"
                    + (f" or #{ch}" if ch else "")
                    + "."
                ),
                priority=priority,
                attachments=files or [],
                metadata={"handoff_id": hid, "task_id": task_id},
            )
        return handoff

    def update_handoff(
        self,
        handoff_id: str,
        *,
        status: str | None = None,
        target_agent_id: str | None = None,
        spawned_conversation_id: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM handoffs WHERE handoff_id = ?", (handoff_id,)).fetchone()
            if not row:
                raise KeyError(f"Handoff '{handoff_id}' not found.")
            conn.execute(
                """
                UPDATE handoffs
                SET status = ?, target_agent_id = ?, spawned_conversation_id = ?, updated_at = ?
                WHERE handoff_id = ?
                """,
                (
                    status or row["status"],
                    target_agent_id if target_agent_id is not None else row["target_agent_id"],
                    spawned_conversation_id if spawned_conversation_id is not None else row["spawned_conversation_id"],
                    now,
                    handoff_id,
                ),
            )
            updated = conn.execute("SELECT * FROM handoffs WHERE handoff_id = ?", (handoff_id,)).fetchone()
            return self._row_to_handoff(updated)

    def get_handoff(self, handoff_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM handoffs WHERE handoff_id = ?", (handoff_id,)).fetchone()
            return self._row_to_handoff(row) if row else None

    def list_handoffs(self, *, status: str = "", agent_id: str = "", limit: int = 50) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status.strip().lower())
        if agent_id:
            resolved = self.resolve_agent_id(agent_id) or agent_id
            clauses.append("(source_agent_id = ? OR target_agent_id = ? OR spawned_conversation_id = ?)")
            params.extend([resolved, resolved, resolved])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM handoffs {where} ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(limit, 200)))
        with self._connect() as conn:
            return [self._row_to_handoff(r) for r in conn.execute(sql, params).fetchall()]

    # ------------------------------------------------------------------
    # Shared Blackboard Resources & Advisory Resource Locks
    # ------------------------------------------------------------------

    def _row_to_resource(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "resource_key": row["resource_key"],
            "namespace": row["namespace"],
            "title": row["title"],
            "content": row["content"],
            "content_type": row["content_type"],
            "tags": _json_loads(row["tags_json"], []),
            "author_agent_id": row["author_agent_id"],
            "project_name": row["project_name"],
            "file_path": row["file_path"],
            "metadata": _json_loads(row["metadata_json"], {}),
            "version": row["version"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "expires_at": row["expires_at"],
        }

    def post_resource(
        self,
        resource_key: str,
        content: str,
        *,
        namespace: str = "global",
        title: str = "",
        content_type: str = "markdown",
        tags: list[str] | None = None,
        author_agent_id: str = "system",
        project_name: str = "",
        file_path: str = "",
        metadata: dict[str, Any] | None = None,
        ttl_seconds: int = 0,
    ) -> dict[str, Any]:
        key = resource_key.strip()
        if not key:
            raise ValueError("resource_key is required.")
        now = utc_now()
        expires_at = utc_from_ts(time.time() + ttl_seconds) if ttl_seconds and ttl_seconds > 0 else ""
        tags_list = [str(t).strip() for t in (tags or []) if str(t).strip()]
        author = self.resolve_agent_id(author_agent_id) or author_agent_id

        with self._connect() as conn:
            existing = conn.execute("SELECT version, created_at FROM resources WHERE resource_key = ?", (key,)).fetchone()
            ver = (existing["version"] + 1) if existing else 1
            created = existing["created_at"] if existing else now
            conn.execute(
                """
                INSERT INTO resources (
                    resource_key, namespace, title, content, content_type, tags_json,
                    author_agent_id, project_name, file_path, metadata_json,
                    version, created_at, updated_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(resource_key) DO UPDATE SET
                    namespace = excluded.namespace,
                    title = excluded.title,
                    content = excluded.content,
                    content_type = excluded.content_type,
                    tags_json = excluded.tags_json,
                    author_agent_id = excluded.author_agent_id,
                    project_name = excluded.project_name,
                    file_path = excluded.file_path,
                    metadata_json = excluded.metadata_json,
                    version = excluded.version,
                    updated_at = excluded.updated_at,
                    expires_at = excluded.expires_at
                """,
                (
                    key,
                    namespace.strip() or "global",
                    title.strip() or key,
                    content,
                    content_type.strip() or "markdown",
                    _json_dumps(tags_list),
                    author,
                    project_name.strip(),
                    file_path.strip(),
                    _json_dumps(metadata or {}),
                    ver,
                    created,
                    now,
                    expires_at,
                ),
            )
            conn.execute("DELETE FROM resources_fts WHERE resource_key = ?", (key,))
            conn.execute(
                "INSERT INTO resources_fts (resource_key, namespace, title, content, tags) VALUES (?, ?, ?, ?, ?)",
                (key, namespace.strip() or "global", title.strip() or key, content, " ".join(tags_list)),
            )
            row = conn.execute("SELECT * FROM resources WHERE resource_key = ?", (key,)).fetchone()
            res = self._row_to_resource(row)
            self._emit_event(
                conn,
                "resource.updated",
                {"resource_key": key, "namespace": res["namespace"], "title": res["title"], "version": ver, "author_agent_id": author},
                topic=f"resource.{res['namespace']}",
                priority="low",
            )
            return res

    def get_resource(self, resource_key: str) -> dict[str, Any] | None:
        now = utc_now()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM resources WHERE resource_key = ? AND (expires_at = '' OR expires_at > ?)",
                (resource_key.strip(), now),
            ).fetchone()
            return self._row_to_resource(row) if row else None

    def list_resources(self, *, namespace: str = "", project_name: str = "", limit: int = 100) -> list[dict[str, Any]]:
        now = utc_now()
        clauses = ["(expires_at = '' OR expires_at > ?)"]
        params: list[Any] = [now]
        if namespace:
            clauses.append("namespace = ?")
            params.append(namespace.strip())
        if project_name:
            clauses.append("LOWER(project_name) = LOWER(?)")
            params.append(project_name.strip())
        sql = f"SELECT * FROM resources WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC LIMIT ?"
        params.append(max(1, min(limit, 300)))
        with self._connect() as conn:
            return [self._row_to_resource(r) for r in conn.execute(sql, params).fetchall()]

    def delete_resource(self, resource_key: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM resources WHERE resource_key = ?", (resource_key.strip(),))
            conn.execute("DELETE FROM resources_fts WHERE resource_key = ?", (resource_key.strip(),))
            return cur.rowcount > 0

    def acquire_lock(
        self,
        resource_key: str,
        owner_agent_id: str,
        *,
        purpose: str = "",
        ttl_seconds: int = 300,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        key = resource_key.strip()
        if not key:
            raise ValueError("resource_key is required for locking.")
        owner = self.resolve_agent_id(owner_agent_id) or owner_agent_id
        now = utc_now()
        ttl = max(10, min(int(ttl_seconds or 300), 86400))
        expires_at = utc_from_ts(time.time() + ttl)

        with self._connect() as conn:
            conn.execute("DELETE FROM locks WHERE expires_at <= ?", (now,))
            existing = conn.execute("SELECT * FROM locks WHERE resource_key = ?", (key,)).fetchone()
            if existing and existing["owner_agent_id"] != owner:
                holder = conn.execute(
                    "SELECT alias, client_type, status FROM agents WHERE agent_id = ?",
                    (existing["owner_agent_id"],),
                ).fetchone()
                return {
                    "acquired": False,
                    "status": "locked_by_another_agent",
                    "resource_key": key,
                    "held_by": existing["owner_agent_id"],
                    "held_by_alias": holder["alias"] if holder else existing["owner_agent_id"],
                    "purpose": existing["purpose"],
                    "expires_at": existing["expires_at"],
                }
            conn.execute(
                """
                INSERT INTO locks (resource_key, owner_agent_id, purpose, acquired_at, expires_at, metadata_json)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(resource_key) DO UPDATE SET
                    purpose = CASE WHEN excluded.purpose != '' THEN excluded.purpose ELSE locks.purpose END,
                    expires_at = excluded.expires_at,
                    metadata_json = excluded.metadata_json
                """,
                (key, owner, purpose.strip(), now, expires_at, _json_dumps(metadata or {})),
            )
            self._emit_event(
                conn,
                "lock.acquired",
                {"resource_key": key, "owner_agent_id": owner, "purpose": purpose.strip(), "expires_at": expires_at},
                topic="resource.locked",
                priority="low",
            )
            return {
                "acquired": True,
                "status": "acquired",
                "resource_key": key,
                "owner_agent_id": owner,
                "purpose": purpose.strip(),
                "acquired_at": now,
                "expires_at": expires_at,
            }

    def release_lock(self, resource_key: str, owner_agent_id: str, *, force: bool = False) -> dict[str, Any]:
        key = resource_key.strip()
        owner = self.resolve_agent_id(owner_agent_id) or owner_agent_id
        with self._connect() as conn:
            existing = conn.execute("SELECT * FROM locks WHERE resource_key = ?", (key,)).fetchone()
            if not existing:
                return {"released": False, "status": "not_locked", "resource_key": key}
            if existing["owner_agent_id"] != owner and not force:
                return {
                    "released": False,
                    "status": "not_owner",
                    "resource_key": key,
                    "held_by": existing["owner_agent_id"],
                }
            conn.execute("DELETE FROM locks WHERE resource_key = ?", (key,))
            self._emit_event(
                conn,
                "lock.released",
                {"resource_key": key, "released_by": owner},
                topic="resource.freed",
                priority="normal",
            )
            return {"released": True, "status": "released", "resource_key": key}

    def list_locks(self) -> list[dict[str, Any]]:
        now = utc_now()
        with self._connect() as conn:
            conn.execute("DELETE FROM locks WHERE expires_at <= ?", (now,))
            rows = conn.execute(
                "SELECT * FROM locks WHERE resource_key NOT LIKE '__reincarnate_slot__:%' ORDER BY acquired_at DESC"
            ).fetchall()
            out = []
            for r in rows:
                holder = conn.execute("SELECT alias, client_type FROM agents WHERE agent_id = ?", (r["owner_agent_id"],)).fetchone()
                out.append(
                    {
                        "resource_key": r["resource_key"],
                        "owner_agent_id": r["owner_agent_id"],
                        "owner_alias": holder["alias"] if holder else r["owner_agent_id"],
                        "purpose": r["purpose"],
                        "acquired_at": r["acquired_at"],
                        "expires_at": r["expires_at"],
                        "metadata": _json_loads(r["metadata_json"], {}),
                    }
                )
            return out

    # ------------------------------------------------------------------
    # Full-Text Search (FTS5) & Event Stream Cursor
    # ------------------------------------------------------------------

    def search(self, query: str, *, limit: int = 25) -> dict[str, Any]:
        q_fts = _safe_fts_query(query)
        like_pat = f"%{query.strip()}%"
        lim = max(1, min(limit, 100))
        with self._connect() as conn:
            msgs: list[dict[str, Any]] = []
            if q_fts:
                try:
                    rows = conn.execute(
                        """
                        SELECT m.*
                        FROM messages_fts f
                        JOIN messages m ON m.message_id = f.message_id
                        WHERE messages_fts MATCH ?
                        ORDER BY m.created_at DESC
                        LIMIT ?
                        """,
                        (q_fts, lim),
                    ).fetchall()
                    msgs = [self._row_to_message(r) for r in rows]
                except sqlite3.OperationalError:
                    pass
            if not msgs:
                rows = conn.execute(
                    """
                    SELECT * FROM messages
                    WHERE subject LIKE ? OR body LIKE ? OR topic LIKE ? OR channel_name LIKE ?
                    ORDER BY created_at DESC LIMIT ?
                    """,
                    (like_pat, like_pat, like_pat, like_pat, lim),
                ).fetchall()
                msgs = [self._row_to_message(r) for r in rows]

            res_list: list[dict[str, Any]] = []
            if q_fts:
                try:
                    rows = conn.execute(
                        """
                        SELECT r.*
                        FROM resources_fts f
                        JOIN resources r ON r.resource_key = f.resource_key
                        WHERE resources_fts MATCH ?
                        ORDER BY r.updated_at DESC
                        LIMIT ?
                        """,
                        (q_fts, lim),
                    ).fetchall()
                    res_list = [self._row_to_resource(r) for r in rows]
                except sqlite3.OperationalError:
                    pass
            if not res_list:
                rows = conn.execute(
                    "SELECT * FROM resources WHERE title LIKE ? OR content LIKE ? ORDER BY updated_at DESC LIMIT ?",
                    (like_pat, like_pat, lim),
                ).fetchall()
                res_list = [self._row_to_resource(r) for r in rows]

            tasks: list[dict[str, Any]] = []
            if q_fts:
                try:
                    rows = conn.execute(
                        """
                        SELECT t.*
                        FROM tasks_fts f
                        JOIN tasks t ON t.task_id = f.task_id
                        WHERE tasks_fts MATCH ?
                        ORDER BY t.updated_at DESC
                        LIMIT ?
                        """,
                        (q_fts, lim),
                    ).fetchall()
                    tasks = [self._row_to_task(r) for r in rows]
                except sqlite3.OperationalError:
                    pass
            if not tasks:
                tasks = [
                    self._row_to_task(r)
                    for r in conn.execute(
                        "SELECT * FROM tasks WHERE title LIKE ? OR description LIKE ? OR result_summary LIKE ? ORDER BY updated_at DESC LIMIT ?",
                        (like_pat, like_pat, like_pat, lim),
                    ).fetchall()
                ]

            agents: list[dict[str, Any]] = []
            if q_fts:
                try:
                    rows = conn.execute(
                        """
                        SELECT a.*
                        FROM agents_fts f
                        JOIN agents a ON a.agent_id = f.agent_id
                        WHERE agents_fts MATCH ?
                        ORDER BY a.last_seen_at DESC
                        LIMIT ?
                        """,
                        (q_fts, lim),
                    ).fetchall()
                    agents = [compact_agent_profile(self._enrich_agent_dict(conn, self._row_to_agent(r))) for r in rows]
                except sqlite3.OperationalError:
                    pass
            if not agents:
                rows = conn.execute(
                    """
                    SELECT * FROM agents
                    WHERE alias LIKE ? OR display_name LIKE ? OR project_name LIKE ? OR role LIKE ? OR bio LIKE ? OR current_task LIKE ?
                    ORDER BY last_seen_at DESC LIMIT ?
                    """,
                    (like_pat, like_pat, like_pat, like_pat, like_pat, like_pat, lim),
                ).fetchall()
                agents = [compact_agent_profile(self._enrich_agent_dict(conn, self._row_to_agent(r))) for r in rows]

            return {
                "query": query,
                "messages": msgs,
                "resources": res_list,
                "tasks": tasks,
                "agents": agents,
            }

    def get_latest_event_seq(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS m FROM events").fetchone()
            return int(row["m"] if row else 0)

    def get_events_since(self, since_seq: int, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events WHERE seq > ? ORDER BY seq ASC LIMIT ?",
                (int(since_seq), max(1, min(limit, 500))),
            ).fetchall()
            return [
                {
                    "seq": r["seq"],
                    "event_type": r["event_type"],
                    "target_agent_id": r["target_agent_id"],
                    "channel_name": r["channel_name"],
                    "topic": r["topic"],
                    "priority": r["priority"],
                    "payload": _json_loads(r["payload_json"], {}),
                    "created_at": r["created_at"],
                }
                for r in rows
            ]

    def list_pending_deliveries(self, *, scope: str = "", limit: int = 80) -> list[dict[str, Any]]:
        """List pending (undelivered) message deliveries for non-subagent recipients with full message preview."""
        clauses = ["d.state = 'pending'", "COALESCE(a.is_subagent, 0) = 0"]
        params: list[Any] = []
        if scope:
            clauses.append("m.scope = ?")
            params.append(scope.strip().lower())
        params.append(max(1, min(int(limit or 80), 250)))
        sql = f"""
            SELECT
                d.message_id, d.recipient_id, d.match_reason, d.delivery_mode, d.state, d.created_at AS queued_at,
                COALESCE(a.alias, d.recipient_id) AS recipient_alias,
                COALESCE(a.display_name, '') AS recipient_display_name,
                COALESCE(a.status, 'offline') AS recipient_status,
                m.sender_id, m.sender_alias, m.sender_client, m.scope, m.channel_name,
                m.topic, m.subject, m.body, m.priority, m.created_at
            FROM message_deliveries d
            JOIN messages m ON m.message_id = d.message_id
            LEFT JOIN agents a ON a.agent_id = d.recipient_id
            WHERE {' AND '.join(clauses)}
            ORDER BY CASE WHEN m.scope = 'dm' THEN 0 ELSE 1 END, m.created_at DESC
            LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [
                {
                    "message_id": r["message_id"],
                    "recipient_id": r["recipient_id"],
                    "recipient_alias": r["recipient_alias"],
                    "recipient_display_name": r["recipient_display_name"],
                    "recipient_status": r["recipient_status"],
                    "match_reason": r["match_reason"],
                    "delivery_mode": r["delivery_mode"],
                    "state": r["state"],
                    "sender_id": r["sender_id"],
                    "sender_alias": r["sender_alias"],
                    "sender_client": r["sender_client"],
                    "scope": r["scope"],
                    "channel_name": r["channel_name"],
                    "topic": r["topic"],
                    "subject": r["subject"],
                    "body": r["body"],
                    "priority": r["priority"],
                    "created_at": r["created_at"],
                }
                for r in rows
            ]

    def get_stats(self) -> dict[str, Any]:
        now = utc_now()
        with self._connect() as conn:
            return {
                "db_path": str(self.db_path),
                "agents_total": conn.execute("SELECT COUNT(*) FROM agents").fetchone()[0],
                "agents_active": conn.execute("SELECT COUNT(*) FROM agents WHERE status IN ('active','standby','busy')").fetchone()[0],
                "agents_standby": conn.execute("SELECT COUNT(*) FROM agents WHERE status = 'standby'").fetchone()[0],
                "channels_total": conn.execute("SELECT COUNT(*) FROM channels").fetchone()[0],
                "subscriptions_total": conn.execute("SELECT COUNT(*) FROM subscriptions WHERE enabled = 1").fetchone()[0],
                "messages_total": conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
                "deliveries_pending": conn.execute(
                    """
                    SELECT COUNT(*) FROM message_deliveries d
                    LEFT JOIN agents a ON a.agent_id = d.recipient_id
                    WHERE d.state = 'pending' AND COALESCE(a.is_subagent, 0) = 0
                    """
                ).fetchone()[0],
                "deliveries_pending_dm": conn.execute(
                    """
                    SELECT COUNT(*) FROM message_deliveries d
                    JOIN messages m ON m.message_id = d.message_id
                    LEFT JOIN agents a ON a.agent_id = d.recipient_id
                    WHERE d.state = 'pending' AND m.scope = 'dm' AND COALESCE(a.is_subagent, 0) = 0
                    """
                ).fetchone()[0],
                "deliveries_pending_channel": conn.execute(
                    """
                    SELECT COUNT(*) FROM message_deliveries d
                    JOIN messages m ON m.message_id = d.message_id
                    LEFT JOIN agents a ON a.agent_id = d.recipient_id
                    WHERE d.state = 'pending' AND m.scope != 'dm' AND COALESCE(a.is_subagent, 0) = 0
                    """
                ).fetchone()[0],
                "tasks_open": conn.execute("SELECT COUNT(*) FROM tasks WHERE status IN ('open','claimed','in_progress','blocked')").fetchone()[0],
                "handoffs_pending": conn.execute("SELECT COUNT(*) FROM handoffs WHERE status = 'pending'").fetchone()[0],
                "resources_total": conn.execute("SELECT COUNT(*) FROM resources WHERE expires_at = '' OR expires_at > ?", (now,)).fetchone()[0],
                "locks_active": conn.execute(
                    "SELECT COUNT(*) FROM locks WHERE expires_at > ? AND resource_key NOT LIKE '__reincarnate_slot__:%'",
                    (now,),
                ).fetchone()[0],
                "git_boards_total": conn.execute("SELECT COUNT(*) FROM git_boards").fetchone()[0],
                "avatars_total": conn.execute("SELECT COUNT(*) FROM agents WHERE avatar_path != ''").fetchone()[0],
                "avatar_requests_pending": conn.execute("SELECT COUNT(*) FROM agents WHERE avatar_status = 'requested'").fetchone()[0],
                "agents_starred": conn.execute("SELECT COUNT(*) FROM agents WHERE protected = 1 OR lifecycle_state = 'starred'").fetchone()[0],
                "agents_marked_archive": conn.execute("SELECT COUNT(*) FROM agents WHERE lifecycle_state = 'marked_archive'").fetchone()[0],
                "agents_archived": conn.execute("SELECT COUNT(*) FROM agents WHERE status = 'archived' OR lifecycle_state = 'archived'").fetchone()[0],
                "latest_event_seq": conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0],
            }

    # ------------------------------------------------------------------
    # Thread Lifecycle, Protection, Stale Delivery Hygiene & Reincarnation
    # ------------------------------------------------------------------

    def remove_agent_from_channel(self, channel_name: str, agent_id: str) -> int:
        ch = normalize_channel(channel_name)
        resolved = self.resolve_agent_id(agent_id) or agent_id
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM channel_members WHERE channel_name = ? AND agent_id = ?",
                (ch, resolved),
            )
            return cur.rowcount

    def update_agent_lifecycle(
        self,
        agent_id: str,
        *,
        protected: bool | None = None,
        lifecycle_state: str | None = None,
        marked_for_archive_at: str | None = None,
        archived_at: str | None = None,
        reincarnated_at: str | None = None,
        predecessor_id: str | None = None,
        antigravity_project_id: str | None = None,
        thread_title: str | None = None,
        awaiting_human_review: bool | None = None,
        touch_last_seen: bool = False,
        restore_status: str | None = None,
    ) -> dict[str, Any]:
        resolved = self.resolve_agent_id(agent_id) or agent_id
        sets: list[str] = []
        params: list[Any] = []
        if protected is not None:
            sets.append("protected = ?")
            params.append(1 if protected else 0)
        if lifecycle_state is not None:
            sets.append("lifecycle_state = ?")
            params.append(lifecycle_state.strip().lower())
        if marked_for_archive_at is not None:
            sets.append("marked_for_archive_at = ?")
            params.append(marked_for_archive_at)
        if archived_at is not None:
            sets.append("archived_at = ?")
            params.append(archived_at)
        if reincarnated_at is not None:
            sets.append("reincarnated_at = ?")
            params.append(reincarnated_at)
        if predecessor_id is not None:
            sets.append("predecessor_id = ?")
            params.append(predecessor_id)
        if antigravity_project_id is not None:
            sets.append("antigravity_project_id = ?")
            params.append(antigravity_project_id)
        if thread_title is not None:
            sets.append("thread_title = ?")
            params.append(thread_title)
        if awaiting_human_review is not None:
            sets.append("awaiting_human_review = ?")
            params.append(1 if awaiting_human_review else 0)
        if touch_last_seen:
            sets.append("last_seen_at = ?")
            params.append(utc_now())
        if restore_status is not None and restore_status in VALID_STATUSES:
            sets.append("status = ?")
            params.append(restore_status)
        if not sets:
            agent = self.get_agent(resolved)
            if not agent:
                raise ValueError(f"Unknown agent '{agent_id}'")
            return agent
        params.append(resolved)
        with self._connect() as conn:
            conn.execute(f"UPDATE agents SET {', '.join(sets)} WHERE agent_id = ?", params)
            row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (resolved,)).fetchone()
            if not row:
                raise ValueError(f"Unknown agent '{agent_id}'")
            return self._row_to_agent(row)

    def get_agent_blockers(self, agent_id: str) -> dict[str, int]:
        resolved = self.resolve_agent_id(agent_id) or agent_id
        now = utc_now()
        with self._connect() as conn:
            open_tasks = conn.execute(
                """
                SELECT COUNT(*) FROM tasks
                WHERE status IN ('open', 'claimed', 'in_progress', 'blocked')
                  AND (assigned_to = ? OR claimed_by = ?)
                """,
                (resolved, resolved),
            ).fetchone()[0]
            active_locks = conn.execute(
                "SELECT COUNT(*) FROM locks WHERE owner_agent_id = ? AND expires_at > ? AND resource_key NOT LIKE '__reincarnate_slot__:%'",
                (resolved, now),
            ).fetchone()[0]
            pending_direct = conn.execute(
                """
                SELECT COUNT(*) FROM message_deliveries
                WHERE recipient_id = ?
                  AND state IN ('pending', 'delivered')
                  AND (match_reason = 'dm' OR (match_reason LIKE 'mention:@%' AND match_reason != 'mention:@all'))
                """,
                (resolved,),
            ).fetchone()[0]
            return {
                "open_tasks": int(open_tasks),
                "active_locks": int(active_locks),
                "pending_direct_messages": int(pending_direct),
            }

    def try_claim_reincarnation_slot(
        self,
        slot_key: str,
        owner: str,
        *,
        ttl_seconds: int = 90,
    ) -> bool:
        """Atomically claim a cross-process SQLite reincarnation/recovery mutex via BEGIN IMMEDIATE."""
        key = f"__reincarnate_slot__:{slot_key.strip()}"
        now = utc_now()
        expires_at = utc_from_ts(time.time() + max(10, int(ttl_seconds or 90)))
        conn = sqlite3.connect(str(self.db_path), timeout=10.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000;")
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM locks WHERE resource_key = ? AND expires_at <= ?", (key, now))
            existing = conn.execute("SELECT owner_agent_id FROM locks WHERE resource_key = ?", (key,)).fetchone()
            if existing and existing["owner_agent_id"] != owner:
                conn.execute("ROLLBACK")
                return False
            conn.execute(
                """
                INSERT INTO locks (resource_key, owner_agent_id, purpose, acquired_at, expires_at, metadata_json)
                VALUES (?, ?, 'reincarnation_mutex', ?, ?, '{}')
                ON CONFLICT(resource_key) DO UPDATE SET
                    owner_agent_id = excluded.owner_agent_id,
                    expires_at = excluded.expires_at
                """,
                (key, owner, now, expires_at),
            )
            conn.execute("COMMIT")
            return True
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            return False
        finally:
            conn.close()

    def release_reincarnation_slot(self, slot_key: str, owner: str) -> None:
        key = f"__reincarnate_slot__:{slot_key.strip()}"
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM locks WHERE resource_key = ? AND owner_agent_id = ?",
                (key, owner),
            )

    def purge_ephemeral_agent(self, agent_id: str) -> bool:
        """Remove an expired ephemeral clone/worker row from Board directory tables while keeping messages & digests."""
        resolved = self.resolve_agent_id(agent_id) or agent_id
        with self._connect() as conn:
            conn.execute("DELETE FROM channel_members WHERE agent_id = ?", (resolved,))
            conn.execute("DELETE FROM subscriptions WHERE agent_id = ?", (resolved,))
            conn.execute("DELETE FROM locks WHERE owner_agent_id = ?", (resolved,))
            conn.execute("DELETE FROM message_deliveries WHERE recipient_id = ?", (resolved,))
            conn.execute("DELETE FROM agents_fts WHERE agent_id = ?", (resolved,))
            cur = conn.execute("DELETE FROM agents WHERE agent_id = ?", (resolved,))
            return cur.rowcount > 0

    def find_recent_successor(
        self,
        predecessor_id: str,
        *,
        within_seconds: int = 600,
        root_predecessor_id: str = "",
    ) -> dict[str, Any] | None:
        cutoff = utc_from_ts(time.time() - max(1, int(within_seconds)))
        pred = (predecessor_id or "").strip()
        root = (root_predecessor_id or "").strip()
        with self._connect() as conn:
            # 1. Any direct successor created recently OR still carrying an active unexpired 🔥 badge
            row = conn.execute(
                """
                SELECT * FROM agents
                WHERE predecessor_id = ?
                  AND lifecycle_state NOT IN ('expired_clone', 'expired_worker', 'archived')
                  AND (
                      (reincarnated_at != '' AND reincarnated_at >= ?)
                      OR (created_at >= ?)
                      OR lifecycle_state = 'reincarnated'
                  )
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (pred, cutoff, cutoff),
            ).fetchone()
            if row:
                return self._row_to_agent(row)
            # 2. Also dedupe across the same root ancestor so chains can't bypass dedupe!
            if root and root != pred:
                row2 = conn.execute(
                    """
                    SELECT * FROM agents
                    WHERE (predecessor_id = ? OR metadata_json LIKE ?)
                      AND lifecycle_state NOT IN ('expired_clone', 'expired_worker', 'archived')
                      AND (
                          (reincarnated_at != '' AND reincarnated_at >= ?)
                          OR (created_at >= ?)
                          OR lifecycle_state = 'reincarnated'
                      )
                    ORDER BY created_at DESC
                    LIMIT 1
                    """,
                    (root, f'%"root_predecessor_id": "{root}"%', cutoff, cutoff),
                ).fetchone()
                if row2:
                    return self._row_to_agent(row2)
            return None

    def list_all_agents(
        self,
        *,
        include_subagents: bool = False,
        include_offline: bool = True,
    ) -> list[dict[str, Any]]:
        """Return every matching agent row without the 500-row API cap (for lifecycle sweeps)."""
        clauses: list[str] = []
        if not include_subagents:
            clauses.append("is_subagent = 0")
        if not include_offline:
            clauses.append("status != 'offline' AND lifecycle_state NOT IN ('expired_clone', 'expired_worker')")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM agents {where} ORDER BY last_seen_at DESC"
        with self._connect() as conn:
            rows = conn.execute(sql).fetchall()
            return [self._row_to_agent(r) for r in rows]

    def transfer_agent_continuations(
        self,
        old_agent_id: str,
        new_agent_id: str,
        *,
        generation: int = 1,
    ) -> dict[str, Any]:
        """Transfer channels, subscriptions, open tasks, unread DMs, and custom @alias from a retiring predecessor to its successor."""
        old_id = self.resolve_agent_id(old_agent_id) or old_agent_id
        new_id = self.resolve_agent_id(new_agent_id) or new_agent_id
        now = utc_now()
        out: dict[str, Any] = {
            "channels_transferred": 0,
            "subscriptions_transferred": 0,
            "tasks_transferred": 0,
            "unread_dms_transferred": 0,
            "alias_transferred": "",
        }
        if not old_id or not new_id or old_id == new_id:
            return out

        with self._connect() as conn:
            old_row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (old_id,)).fetchone()
            new_row = conn.execute("SELECT * FROM agents WHERE agent_id = ?", (new_id,)).fetchone()
            if not old_row or not new_row:
                return out

            # 1. Channels: copy to successor & remove predecessor so retired corpse receives no fan-out
            ch_rows = conn.execute("SELECT channel_name FROM channel_members WHERE agent_id = ?", (old_id,)).fetchall()
            for r in ch_rows:
                ch = r["channel_name"]
                cur = conn.execute(
                    "INSERT OR IGNORE INTO channel_members (channel_name, agent_id, joined_at) VALUES (?, ?, ?)",
                    (ch, new_id, now),
                )
                if cur.rowcount > 0:
                    out["channels_transferred"] += 1
            conn.execute("DELETE FROM channel_members WHERE agent_id = ?", (old_id,))

            # 2. Subscriptions: clone enabled subs onto successor & disable predecessor's subs
            sub_rows = conn.execute(
                "SELECT * FROM subscriptions WHERE agent_id = ? AND enabled = 1",
                (old_id,),
            ).fetchall()
            for r in sub_rows:
                exists = conn.execute(
                    """
                    SELECT 1 FROM subscriptions
                    WHERE agent_id = ? AND topic_pattern = ? AND channel_name = ? AND enabled = 1
                    """,
                    (new_id, r["topic_pattern"], r["channel_name"]),
                ).fetchone()
                if not exists:
                    sub_id = f"sub-{uuid.uuid4().hex[:10]}"
                    conn.execute(
                        """
                        INSERT INTO subscriptions
                        (sub_id, agent_id, topic_pattern, channel_name, sender_filter, client_filter, project_filter, min_priority, delivery_mode, enabled, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                        """,
                        (
                            sub_id,
                            new_id,
                            r["topic_pattern"],
                            r["channel_name"],
                            r["sender_filter"],
                            r["client_filter"],
                            r["project_filter"],
                            r["min_priority"],
                            r["delivery_mode"],
                            now,
                        ),
                    )
                    out["subscriptions_transferred"] += 1
            conn.execute("UPDATE subscriptions SET enabled = 0 WHERE agent_id = ?", (old_id,))

            # 3. Open/in-progress/blocked tasks: transfer ownership to successor
            old_alias = str(old_row["alias"] or "")
            task_rows = conn.execute(
                """
                SELECT task_id, assigned_to, claimed_by FROM tasks
                WHERE status IN ('open', 'claimed', 'in_progress', 'blocked')
                  AND (assigned_to IN (?, ?) OR claimed_by IN (?, ?))
                """,
                (old_id, f"@{old_alias}", old_id, f"@{old_alias}"),
            ).fetchall()
            for tr in task_rows:
                new_assigned = new_id if tr["assigned_to"] in (old_id, f"@{old_alias}") else tr["assigned_to"]
                new_claimed = new_id if tr["claimed_by"] in (old_id, f"@{old_alias}") else tr["claimed_by"]
                conn.execute(
                    "UPDATE tasks SET assigned_to = ?, claimed_by = ?, updated_at = ? WHERE task_id = ?",
                    (new_assigned, new_claimed, now, tr["task_id"]),
                )
                out["tasks_transferred"] += 1

            # 4. Unread pending/delivered DMs & direct mentions: forward to successor and ack on predecessor
            dm_rows = conn.execute(
                """
                SELECT message_id, match_reason, delivery_mode FROM message_deliveries
                WHERE recipient_id = ?
                  AND state IN ('pending', 'delivered')
                  AND (match_reason = 'dm' OR (match_reason LIKE 'mention:@%' AND match_reason != 'mention:@all'))
                """,
                (old_id,),
            ).fetchall()
            for dr in dm_rows:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO message_deliveries
                    (message_id, recipient_id, match_reason, delivery_mode, state, created_at)
                    VALUES (?, ?, ?, ?, 'pending', ?)
                    """,
                    (dr["message_id"], new_id, dr["match_reason"], dr["delivery_mode"], now),
                )
                if cur.rowcount > 0:
                    out["unread_dms_transferred"] += 1
            conn.execute(
                """
                UPDATE message_deliveries
                SET state = 'acked', acked_at = ?
                WHERE recipient_id = ? AND state IN ('pending', 'delivered')
                """,
                (now, old_id),
            )

            # 5. Custom @alias transfer: if predecessor had a memorable custom alias (not auto-generated),
            #    park the retired alias and hand the canonical @alias to the successor so DMs route cleanly!
            is_auto_alias = any(
                old_alias.startswith(pfx)
                for pfx in ("antigravity-", "codex-", "claude-", "claude_code-", "hermes-", "subagent-", "agent-")
            )
            if old_alias and not is_auto_alias:
                retired_alias = normalize_alias(f"{old_alias}-retired-g{max(1, int(generation))}-{old_id[:6]}")
                if retired_alias and retired_alias != old_alias:
                    conflict = conn.execute(
                        "SELECT 1 FROM agents WHERE alias = ? AND agent_id != ?",
                        (retired_alias, old_id),
                    ).fetchone()
                    if conflict:
                        retired_alias = normalize_alias(f"{old_alias}-ret-{uuid.uuid4().hex[:6]}")
                    conn.execute("UPDATE agents SET alias = ? WHERE agent_id = ?", (retired_alias, old_id))
                    conn.execute("UPDATE agents SET alias = ? WHERE agent_id = ?", (old_alias, new_id))
                    out["alias_transferred"] = old_alias

        return out

    def list_lifecycle_summary(self) -> dict[str, int]:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_agents,
                    COALESCE(SUM(CASE WHEN status IN ('active','standby','busy') THEN 1 ELSE 0 END), 0) AS active_or_standby,
                    COALESCE(SUM(CASE WHEN status = 'idle' THEN 1 ELSE 0 END), 0) AS idle,
                    COALESCE(SUM(CASE WHEN protected = 1 OR lifecycle_state = 'starred' THEN 1 ELSE 0 END), 0) AS starred,
                    COALESCE(SUM(CASE WHEN lifecycle_state = 'marked_archive' THEN 1 ELSE 0 END), 0) AS marked_archive,
                    COALESCE(SUM(CASE WHEN reincarnated_at != '' THEN 1 ELSE 0 END), 0) AS reincarnated_active_badge,
                    COALESCE(SUM(CASE WHEN status = 'archived' OR lifecycle_state IN ('archived', 'retired_to_graveyard') THEN 1 ELSE 0 END), 0) AS archived,
                    COALESCE(SUM(CASE WHEN lifecycle_state = 'retired_to_graveyard' THEN 1 ELSE 0 END), 0) AS retired_to_graveyard,
                    COALESCE(SUM(CASE WHEN awaiting_human_review = 1 THEN 1 ELSE 0 END), 0) AS awaiting_human_review
                FROM agents
                WHERE is_subagent = 0
                """
            ).fetchone()
            return {
                "total_agents": int(row["total_agents"] or 0),
                "active_or_standby": int(row["active_or_standby"] or 0),
                "idle": int(row["idle"] or 0),
                "starred": int(row["starred"] or 0),
                "marked_archive": int(row["marked_archive"] or 0),
                "reincarnated_active_badge": int(row["reincarnated_active_badge"] or 0),
                "archived": int(row["archived"] or 0),
                "retired_to_graveyard": int(row["retired_to_graveyard"] or 0),
                "awaiting_human_review": int(row["awaiting_human_review"] or 0),
            }

    def _stale_channel_delivery_where(self, idle_hours: float = 2.0) -> tuple[str, list[Any]]:
        cutoff = utc_from_ts(time.time() - max(0.0, float(idle_hours)) * 3600.0)
        # Only target broad channel/global broadcasts (NEVER DMs, explicit @alias mentions, require_ack, or explicit subscriptions)
        where = """
            state IN ('pending', 'delivered')
            AND (
                match_reason LIKE 'channel:%'
                OR match_reason = 'global'
                OR match_reason = 'mention:@all'
            )
            AND EXISTS (
                SELECT 1 FROM messages m
                WHERE m.message_id = message_deliveries.message_id
                  AND COALESCE(m.require_ack, 0) = 0
            )
            AND (
                NOT EXISTS (SELECT 1 FROM agents a WHERE a.agent_id = message_deliveries.recipient_id)
                OR EXISTS (
                    SELECT 1 FROM agents a
                    WHERE a.agent_id = message_deliveries.recipient_id
                      AND (
                          a.status IN ('idle', 'offline', 'completed', 'archived')
                          OR (a.status NOT IN ('standby') AND a.last_seen_at < ?)
                          OR (a.reachability = 'poll_only' AND message_deliveries.created_at < ?)
                          OR (a.status NOT IN ('standby') AND message_deliveries.created_at < ?)
                      )
                )
            )
        """
        return (where, [cutoff, cutoff, cutoff])

    def count_stale_channel_deliveries(self, *, idle_hours: float = 2.0) -> int:
        where, params = self._stale_channel_delivery_where(idle_hours=idle_hours)
        with self._connect() as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM message_deliveries WHERE {where}", params).fetchone()[0])

    def sweep_stale_channel_deliveries(self, *, idle_hours: float = 2.0) -> int:
        """Expire stale broad channel/global deliveries for idle/archived threads while preserving all DMs & @mentions."""
        where, params = self._stale_channel_delivery_where(idle_hours=idle_hours)
        with self._connect() as conn:
            cur = conn.execute(f"UPDATE message_deliveries SET state = 'expired' WHERE {where}", params)
            return int(cur.rowcount)

    def list_unacked_require_ack_deliveries(
        self,
        *,
        recipient_id: str = "",
        min_age_seconds: float = 90.0,
        include_urgent: bool = True,
        include_escalated: bool = False,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List un-ACKed require_ack (or urgent) direct DM/@mention deliveries past SLA.

        Includes both 'pending' and 'delivered' states because hooks mark injected
        deliveries as 'delivered' before an explicit read/ack occurs.
        """
        now_ts = time.time()
        now_iso = utc_from_ts(now_ts)
        clauses = [
            "d.state IN ('pending', 'delivered')",
            "COALESCE(d.acked_at, '') = ''",
            "COALESCE(a.is_subagent, 0) = 0",
            "(m.scope = 'dm' OR d.match_reason = 'dm' OR (d.match_reason LIKE 'mention:@%' AND d.match_reason != 'mention:@all'))",
            "(m.expires_at = '' OR m.expires_at > ?)",
        ]
        params: list[Any] = [now_iso]
        if include_urgent:
            clauses.append("(COALESCE(m.require_ack, 0) = 1 OR m.priority = 'urgent')")
        else:
            clauses.append("COALESCE(m.require_ack, 0) = 1")
        if not include_escalated:
            clauses.append("COALESCE(d.ack_sla_escalated_at, '') = ''")
        if recipient_id.strip():
            resolved = self.resolve_agent_id(recipient_id) or recipient_id.strip()
            clauses.append("d.recipient_id = ?")
            params.append(resolved)
        params.append(max(1, min(int(limit or 100), 250)))
        sql = f"""
            SELECT
                d.message_id, d.recipient_id, d.match_reason, d.delivery_mode, d.state,
                d.delivered_at, d.read_at, d.acked_at, d.created_at AS delivery_created_at,
                d.ack_sla_escalated_at, d.escalation_successor_id,
                m.sender_id, m.sender_alias, m.sender_client, m.scope, m.channel_name,
                m.topic, m.subject, m.body, m.priority, m.require_ack, m.origin_machine,
                m.metadata_json, m.created_at AS message_created_at,
                COALESCE(a.alias, d.recipient_id) AS recipient_alias,
                COALESCE(a.client_type, '') AS recipient_client_type,
                COALESCE(a.status, 'offline') AS recipient_status,
                COALESCE(a.machine_id, '') AS recipient_machine_id
            FROM message_deliveries d
            JOIN messages m ON m.message_id = d.message_id
            LEFT JOIN agents a ON a.agent_id = d.recipient_id
            WHERE {' AND '.join(clauses)}
            ORDER BY d.created_at ASC
            LIMIT ?
        """
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()

        out: list[dict[str, Any]] = []
        min_age = max(0.0, float(min_age_seconds))
        for r in rows:
            ts_str = str(r["delivery_created_at"] or r["message_created_at"] or "").strip()
            created_ts = 0.0
            if ts_str:
                try:
                    raw = ts_str[:-1] + "+00:00" if ts_str.endswith("Z") else ts_str
                    created_ts = datetime.fromisoformat(raw).timestamp()
                except Exception:
                    created_ts = 0.0
            age_sec = (now_ts - created_ts) if created_ts > 0 else 0.0
            if age_sec < min_age:
                continue
            out.append(
                {
                    "message_id": r["message_id"],
                    "recipient_id": r["recipient_id"],
                    "recipient_alias": r["recipient_alias"],
                    "recipient_client_type": r["recipient_client_type"],
                    "recipient_status": r["recipient_status"],
                    "recipient_machine_id": r["recipient_machine_id"],
                    "sender_id": r["sender_id"],
                    "sender_alias": r["sender_alias"],
                    "sender_client": r["sender_client"],
                    "scope": r["scope"],
                    "channel_name": r["channel_name"],
                    "topic": r["topic"],
                    "subject": r["subject"],
                    "body": r["body"],
                    "priority": r["priority"],
                    "require_ack": bool(r["require_ack"]),
                    "origin_machine": r["origin_machine"],
                    "metadata": _json_loads(r["metadata_json"], {}),
                    "match_reason": r["match_reason"],
                    "delivery_mode": r["delivery_mode"],
                    "delivery_state": r["state"],
                    "delivered_at": r["delivered_at"],
                    "created_at": r["delivery_created_at"],
                    "message_created_at": r["message_created_at"],
                    "age_seconds": round(age_sec, 1),
                    "ack_sla_escalated_at": r["ack_sla_escalated_at"],
                    "escalation_successor_id": r["escalation_successor_id"],
                }
            )
        return out

    def mark_delivery_ack_sla_escalated(
        self,
        message_id: str,
        recipient_id: str,
        *,
        successor_id: str = "",
        escalated_at: str = "",
    ) -> bool:
        """Atomically stamp a delivery as SLA-escalated so duplicate sweeps never cascade."""
        ts = escalated_at.strip() or utc_now()
        with self._connect() as conn:
            cur = conn.execute(
                """
                UPDATE message_deliveries
                SET ack_sla_escalated_at = ?,
                    escalation_successor_id = ?
                WHERE message_id = ?
                  AND recipient_id = ?
                  AND COALESCE(ack_sla_escalated_at, '') = ''
                """,
                (ts, successor_id.strip(), message_id, recipient_id),
            )
            return int(cur.rowcount) > 0

    # ------------------------------------------------------------------
    # Git-Backed Sync Boards (Cross-Machine & Whole-Team Federation)
    # ------------------------------------------------------------------

    def _row_to_git_board(self, row: sqlite3.Row) -> dict[str, Any]:
        keys = set(row.keys())
        return {
            "board_name": row["board_name"],
            "repo_path": row["repo_path"],
            "remote_url": row["remote_url"],
            "branch": row["branch"],
            "visibility": row["visibility"],
            "channels": _json_loads(row["channels_json"], []),
            "auto_sync_seconds": row["auto_sync_seconds"],
            "push_on_send": bool(row["push_on_send"]),
            "agent_export_mode": row["agent_export_mode"] if "agent_export_mode" in keys else "all",
            "resource_namespaces": _json_loads(row["resource_namespaces_json"], []) if "resource_namespaces_json" in keys else [],
            "include_tasks": bool(row["include_tasks"]) if "include_tasks" in keys else True,
            "git_author_name": row["git_author_name"] if "git_author_name" in keys else "",
            "git_author_email": row["git_author_email"] if "git_author_email" in keys else "",
            "last_sync_at": row["last_sync_at"],
            "last_commit": row["last_commit"],
            "last_error": row["last_error"],
            "created_at": row["created_at"],
        }

    def upsert_git_board(
        self,
        board_name: str,
        repo_path: str,
        *,
        remote_url: str = "",
        branch: str = "main",
        visibility: str = "private",
        channels: list[str] | None = None,
        auto_sync_seconds: int = 0,
        push_on_send: bool = False,
        agent_export_mode: str = "all",
        resource_namespaces: list[str] | None = None,
        include_tasks: bool = True,
        git_author_name: str = "",
        git_author_email: str = "",
    ) -> dict[str, Any]:
        name = normalize_channel(board_name)
        ch_list = [normalize_channel(c) if c.strip() != "*" else "*" for c in (channels or []) if c.strip()]
        ns_list = [normalize_channel(n) if n.strip() != "*" else "*" for n in (resource_namespaces or []) if n.strip()]
        vis = visibility.strip().lower() if visibility.strip().lower() in ("private", "internal", "public") else "private"
        a_mode = (agent_export_mode or "all").strip().lower()
        if a_mode not in ("all", "emissary_only", "opted_in", "none"):
            a_mode = "all"
        now = utc_now()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO git_boards (
                    board_name, repo_path, remote_url, branch, visibility,
                    channels_json, auto_sync_seconds, push_on_send,
                    agent_export_mode, resource_namespaces_json, include_tasks,
                    git_author_name, git_author_email, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(board_name) DO UPDATE SET
                    repo_path = excluded.repo_path,
                    remote_url = CASE WHEN excluded.remote_url != '' THEN excluded.remote_url ELSE git_boards.remote_url END,
                    branch = excluded.branch,
                    visibility = excluded.visibility,
                    channels_json = excluded.channels_json,
                    auto_sync_seconds = excluded.auto_sync_seconds,
                    push_on_send = excluded.push_on_send,
                    agent_export_mode = excluded.agent_export_mode,
                    resource_namespaces_json = excluded.resource_namespaces_json,
                    include_tasks = excluded.include_tasks,
                    git_author_name = CASE WHEN excluded.git_author_name != '' THEN excluded.git_author_name ELSE git_boards.git_author_name END,
                    git_author_email = CASE WHEN excluded.git_author_email != '' THEN excluded.git_author_email ELSE git_boards.git_author_email END
                """,
                (
                    name,
                    str(Path(repo_path).expanduser().resolve()),
                    remote_url.strip(),
                    branch.strip() or "main",
                    vis,
                    _json_dumps(ch_list),
                    max(0, int(auto_sync_seconds or 0)),
                    1 if push_on_send else 0,
                    a_mode,
                    _json_dumps(ns_list),
                    1 if include_tasks else 0,
                    git_author_name.strip(),
                    git_author_email.strip(),
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM git_boards WHERE board_name = ?", (name,)).fetchone()
            return self._row_to_git_board(row)

    def get_git_board(self, board_name: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM git_boards WHERE board_name = ?", (normalize_channel(board_name),)).fetchone()
            return self._row_to_git_board(row) if row else None

    def list_git_boards(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM git_boards ORDER BY board_name ASC").fetchall()
            return [self._row_to_git_board(r) for r in rows]

    def remove_git_board(self, board_name: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM git_boards WHERE board_name = ?", (normalize_channel(board_name),))
            return cur.rowcount > 0

    def update_git_board_sync_state(self, board_name: str, *, last_commit: str = "", last_error: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE git_boards
                SET last_sync_at = ?, last_commit = CASE WHEN ? != '' THEN ? ELSE last_commit END, last_error = ?
                WHERE board_name = ?
                """,
                (utc_now(), last_commit, last_commit, last_error, normalize_channel(board_name)),
            )

    def has_message(self, message_id: str) -> bool:
        with self._connect() as conn:
            return conn.execute("SELECT 1 FROM messages WHERE message_id = ?", (message_id,)).fetchone() is not None

    def list_messages_for_git_board(self, board_name: str, channels: list[str] | None = None, limit: int = 2000) -> list[dict[str, Any]]:
        bname = normalize_channel(board_name)
        ch_list = [normalize_channel(c) if c != "*" else "*" for c in (channels or [])]
        if "*" in ch_list:
            where_sql = "sync_board = ? OR scope IN ('channel', 'global')"
            params: list[Any] = [bname]
        elif ch_list:
            ph = ",".join("?" for _ in ch_list)
            where_sql = f"sync_board = ? OR (scope = 'channel' AND channel_name IN ({ph}))"
            params = [bname, *ch_list]
        else:
            where_sql = "sync_board = ?"
            params = [bname]

        has_limit = bool(limit and limit > 0)
        order_sql = "ORDER BY created_at DESC, rowid DESC LIMIT ?" if has_limit else "ORDER BY created_at ASC, rowid ASC"
        if has_limit:
            params.append(int(limit))
        with self._connect() as conn:
            rows = conn.execute(f"SELECT * FROM messages WHERE {where_sql} {order_sql}", params).fetchall()
        if has_limit:
            rows = list(reversed(rows))
        return [self._row_to_message(r) for r in rows]
