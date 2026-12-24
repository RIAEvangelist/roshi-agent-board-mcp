"""Zero-bloat Git-backed ledger sync for Roshi's Agent Board MCP.

Provides cryptographic auditability, traceability, cross-machine communication,
and whole-team multi-AI collaboration using any private (or public) Git repo:
- Immutable one-file-per-message JSON (`board/messages/<YYYY-MM-DD>/<message_id>.json`)
  so parallel machines and teammates NEVER collide on shared files.
- Strict secret guard blocks committing tokens, API keys, private keys, or cookies.
- Plain `git pull` + non-force `git push` only (never force-pushes, resets, or discards work).
- Pulling new remote messages imports them straight into local SQLite WAL + FTS5,
  firing live SSE events that wake sleeping Antigravity standby listeners and inject via hooks!
"""

from __future__ import annotations

import json
import re
import socket
import subprocess
import time
from pathlib import Path
from typing import Any

from .config import ConfigStore, get_state_dir
from .spellwire_sync import (
    export_spellwire_repo,
    import_spellwire_repo,
    is_spellwire_repo,
)
from .store import BoardStore, normalize_channel, utc_from_ts, utc_now

SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("github_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{30,}\b")),
    ("openai_or_stripe_key", re.compile(r"\b(?:sk|rk)-(?:live|test|proj)?-?[A-Za-z0-9]{20,}\b")),
    ("google_cookie", re.compile(r"\b(?:__Secure-[13]PAPISID|SAPISID|SAPISIDHASH)\s*[=:]\s*\S+")),
]


def scan_for_secrets(text: str) -> list[str]:
    """Return list of matched secret pattern names if suspected secrets appear."""
    hits: list[str] = []
    for name, pat in SECRET_PATTERNS:
        if pat.search(text):
            hits.append(name)
    return hits


def _safe_slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value.strip()).strip("_")[:96] or "item"


def _run_git(repo_path: Path, args: list[str], *, check: bool = False, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=check,
    )


def _has_origin(repo_path: Path) -> bool:
    p = _run_git(repo_path, ["remote", "get-url", "origin"])
    return p.returncode == 0 and bool(p.stdout.strip())


def _head_commit(repo_path: Path) -> str:
    p = _run_git(repo_path, ["rev-parse", "HEAD"])
    return p.stdout.strip() if p.returncode == 0 else ""


def _ensure_git_identity(repo_path: Path, *, author_name: str = "", author_email: str = "") -> None:
    if author_name.strip():
        _run_git(repo_path, ["config", "user.name", author_name.strip()])
    else:
        name = _run_git(repo_path, ["config", "user.name"])
        if name.returncode != 0 or not name.stdout.strip():
            _run_git(repo_path, ["config", "user.name", f"Roshi Agent Board ({socket.gethostname()})"])
    if author_email.strip():
        _run_git(repo_path, ["config", "user.email", author_email.strip()])
    else:
        email = _run_git(repo_path, ["config", "user.email"])
        if email.returncode != 0 or not email.stdout.strip():
            _run_git(repo_path, ["config", "user.email", "agent-board@local.invalid"])


def _ensure_board_skeleton(repo_path: Path, board_name: str, visibility: str) -> None:
    board_dir = repo_path / "board"
    for sub in ("agents", "acks", "channels", "messages", "tasks", "handoffs", "resources"):
        (board_dir / sub).mkdir(parents=True, exist_ok=True)
    meta_file = board_dir / "board.json"
    if not meta_file.exists():
        meta_file.write_text(
            json.dumps(
                {
                    "schema": "roshi-agent-board/v1",
                    "board_name": board_name,
                    "visibility": visibility,
                    "created_at": utc_now(),
                    "notes": "Append-only immutable message files under board/messages/<YYYY-MM-DD>/<message_id>.json. Never commit secrets.",
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )


def add_git_board(
    store: BoardStore,
    *,
    board_name: str,
    repo_path: str = "",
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
    init_if_missing: bool = True,
) -> dict[str, Any]:
    """Register (and optionally clone or initialize) a Git repository as an Agent Board sync target."""
    name = normalize_channel(board_name)
    default_dir = get_state_dir() / "git-boards" / name
    target = Path(repo_path).expanduser().resolve() if repo_path.strip() else default_dir.resolve()
    br = branch.strip() or "main"

    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        if remote_url.strip():
            proc = subprocess.run(
                ["git", "clone", remote_url.strip(), str(target)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"git clone failed: {proc.stderr.strip() or proc.stdout.strip()}")
            # Ensure target branch exists even on an empty remote repo
            chk = _run_git(target, ["rev-parse", "--verify", "HEAD"])
            if chk.returncode != 0:
                _run_git(target, ["checkout", "-B", br])
            else:
                _run_git(target, ["checkout", br])
        elif init_if_missing:
            target.mkdir(parents=True, exist_ok=True)
            _run_git(target, ["init", "-b", br], check=True)
        else:
            raise FileNotFoundError(f"Repository path does not exist: {target}")
    elif not (target / ".git").exists():
        if init_if_missing:
            _run_git(target, ["init", "-b", br], check=True)
            if remote_url.strip():
                _run_git(target, ["remote", "add", "origin", remote_url.strip()])
        else:
            raise ValueError(f"Path is not a Git repository: {target}")

    detected_remote = remote_url.strip()
    if not detected_remote:
        r = _run_git(target, ["remote", "get-url", "origin"])
        if r.returncode == 0:
            detected_remote = r.stdout.strip()

    board = store.upsert_git_board(
        name,
        str(target),
        remote_url=detected_remote,
        branch=br,
        visibility=visibility,
        channels=channels if channels is not None else ["general"],
        auto_sync_seconds=auto_sync_seconds,
        push_on_send=push_on_send,
        agent_export_mode=agent_export_mode,
        resource_namespaces=resource_namespaces,
        include_tasks=include_tasks,
        git_author_name=git_author_name,
        git_author_email=git_author_email,
    )
    if git_author_name.strip() or git_author_email.strip():
        _ensure_git_identity(target, author_name=git_author_name, author_email=git_author_email)
    return {"status": "connected", "board": board}


def _import_from_repo(store: BoardStore, repo_path: Path, board_name: str) -> dict[str, Any]:
    if is_spellwire_repo(repo_path):
        return import_spellwire_repo(store, repo_path, board_name)
    board_dir = repo_path / "board"
    counts = {"agents": 0, "acks": 0, "channels": 0, "messages": 0, "tasks": 0, "handoffs": 0, "resources": 0}
    if not board_dir.exists():
        return counts

    # 1. Channels
    ch_dir = board_dir / "channels"
    if ch_dir.exists():
        for f in sorted(ch_dir.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                ch_name = data.get("name") or f.stem
                if not store.get_channel(ch_name):
                    store.create_channel(
                        ch_name,
                        description=str(data.get("description") or ""),
                        project_name=str(data.get("project_name") or ""),
                        created_by=str(data.get("created_by") or "git-sync"),
                        join_creator=False,
                    )
                    counts["channels"] += 1
            except Exception:
                continue

    # 2. Agents (preserve remote machine/human provenance without clobbering active local agents)
    ag_dir = board_dir / "agents"
    local_host = socket.gethostname()
    if ag_dir.exists():
        for f in sorted(ag_dir.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                aid = str(data.get("agent_id") or "").strip()
                if not aid:
                    continue
                existing = store.get_agent(aid)
                if existing and existing.get("machine_id") == local_host:
                    continue
                is_remote_marked = bool(existing and isinstance(existing.get("metadata"), dict) and existing["metadata"].get("git_sync_remote"))
                if not existing or not is_remote_marked or str(data.get("last_seen_at") or "") > str(existing.get("last_seen_at") or ""):
                    merged_meta = dict(data.get("metadata") or {}) if isinstance(data.get("metadata"), dict) else {}
                    merged_meta["git_sync_remote"] = True
                    store.register_agent(
                        aid,
                        alias=str(data.get("alias") or ""),
                        display_name=str(data.get("display_name") or ""),
                        client_type=str(data.get("client_type") or "remote"),
                        role=str(data.get("role") or ""),
                        summary=str(data.get("summary") or ""),
                        project_name=str(data.get("project_name") or ""),
                        model_name=str(data.get("model_name") or ""),
                        capabilities=data.get("capabilities"),
                        status=str(data.get("status") or "idle"),
                        reachability="poll_only",
                        human_partner=str(data.get("human_partner") or ""),
                        machine_id=str(data.get("machine_id") or "remote"),
                        metadata=merged_meta,
                        auto_join_general=True,
                        announce=False,
                    )
                    counts["agents"] += 1
            except Exception:
                continue

    # 3. Immutable Messages — idempotent by message_id, triggers deliveries + SSE + standby wakeup!
    msg_dir = board_dir / "messages"
    stale_cutoff = utc_from_ts(time.time() - 7200.0)
    if msg_dir.exists():
        for f in sorted(msg_dir.rglob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                mid = str(data.get("message_id") or f.stem).strip()
                if not mid or store.has_message(mid):
                    continue
                msg_scope = str(data.get("scope") or "channel")
                msg_created = str(data.get("created_at") or "")
                msg_req_ack = bool(data.get("require_ack", False))
                store.send_message(
                    sender_id=str(data.get("sender_id") or data.get("sender_alias") or "remote"),
                    body=str(data.get("body") or ""),
                    scope=msg_scope,
                    recipient_id=str(data.get("recipient_id") or ""),
                    channel_name=str(data.get("channel_name") or ""),
                    topic=str(data.get("topic") or ""),
                    subject=str(data.get("subject") or ""),
                    priority=str(data.get("priority") or "normal"),
                    reply_to=str(data.get("reply_to") or ""),
                    attachments=data.get("attachments"),
                    metadata={**(data.get("metadata") or {}), "imported_from_git_board": board_name},
                    require_ack=msg_req_ack,
                    wake_policy=str(data.get("wake_policy") or "wake_standby"),
                    sync_board=board_name,
                    human_partner=str(data.get("human_partner") or ""),
                    origin_machine=str(data.get("origin_machine") or "remote"),
                    message_id_override=mid,
                    created_at_override=msg_created,
                )
                if msg_scope != "dm" and not msg_req_ack and msg_created and msg_created < stale_cutoff:
                    store.expire_historical_channel_deliveries(mid)
                counts["messages"] += 1
            except Exception:
                continue

    # 3b. Cross-Machine Acknowledgements — sync acked state across hosts without conflicts
    ack_dir = board_dir / "acks"
    if ack_dir.exists():
        for f in sorted(ack_dir.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                aid = str(data.get("agent_id") or "").strip()
                acked_map = data.get("acked")
                if aid and isinstance(acked_map, dict) and acked_map:
                    counts["acks"] += store.import_remote_acks(aid, acked_map)
            except Exception:
                continue

    # 4. Tasks
    t_dir = board_dir / "tasks"
    if t_dir.exists():
        existing_tasks = {t["task_id"]: t for t in store.list_tasks(limit=300)}
        for f in sorted(t_dir.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                tid = str(data.get("task_id") or "").strip()
                if not tid:
                    continue
                cur = existing_tasks.get(tid)
                if cur is None:
                    # Insert directly preserving task_id
                    with store._connect() as conn:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO tasks (
                                task_id, title, description, created_by, assigned_to, claimed_by,
                                project_name, channel_name, priority, status, parent_task_id,
                                dependencies_json, artifacts_json, result_summary, metadata_json,
                                created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                tid,
                                str(data.get("title") or tid),
                                str(data.get("description") or ""),
                                str(data.get("created_by") or "remote"),
                                str(data.get("assigned_to") or ""),
                                str(data.get("claimed_by") or ""),
                                str(data.get("project_name") or ""),
                                str(data.get("channel_name") or ""),
                                str(data.get("priority") or "normal"),
                                str(data.get("status") or "open"),
                                str(data.get("parent_task_id") or ""),
                                json.dumps(data.get("dependencies") or []),
                                json.dumps(data.get("artifacts") or []),
                                str(data.get("result_summary") or ""),
                                json.dumps(data.get("metadata") or {}),
                                str(data.get("created_at") or utc_now()),
                                str(data.get("updated_at") or utc_now()),
                            ),
                        )
                    counts["tasks"] += 1
                elif str(data.get("updated_at") or "") > str(cur.get("updated_at") or ""):
                    store.update_task(
                        tid,
                        status=str(data.get("status") or cur["status"]),
                        assigned_to=str(data.get("assigned_to") or ""),
                        claimed_by=str(data.get("claimed_by") or ""),
                        result_summary=str(data.get("result_summary") or ""),
                        notify=False,
                    )
                    counts["tasks"] += 1
            except Exception:
                continue

    # 5. Resources
    r_dir = board_dir / "resources"
    if r_dir.exists():
        for f in sorted(r_dir.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                rk = str(data.get("resource_key") or "").strip()
                if not rk:
                    continue
                cur = store.get_resource(rk)
                if cur is None or str(data.get("updated_at") or "") > str(cur.get("updated_at") or ""):
                    store.post_resource(
                        rk,
                        str(data.get("content") or ""),
                        namespace=str(data.get("namespace") or "global"),
                        title=str(data.get("title") or rk),
                        content_type=str(data.get("content_type") or "markdown"),
                        tags=data.get("tags") or [],
                        author_agent_id=str(data.get("author_agent_id") or "remote"),
                        project_name=str(data.get("project_name") or ""),
                        metadata=data.get("metadata") or {},
                    )
                    counts["resources"] += 1
            except Exception:
                continue

    return counts


def _export_to_repo(
    store: BoardStore,
    repo_path: Path,
    board: dict[str, Any],
    *,
    config_store: ConfigStore | None = None,
) -> dict[str, Any]:
    cs = config_store or ConfigStore(path=store.db_path.parent / "config.json")
    if is_spellwire_repo(repo_path):
        cfg = cs.load()
        return export_spellwire_repo(
            store,
            repo_path,
            board,
            scan_secrets_fn=scan_for_secrets,
            emissary_name=cfg.emissary_name or "Kit",
            human_partner=cfg.emissary_human_partner or "Roshi",
        )
    board_name = board["board_name"]
    channels = board.get("channels") or []
    _ensure_board_skeleton(repo_path, board_name, board.get("visibility") or "private")
    board_dir = repo_path / "board"

    exported = {"agents": 0, "acks": 0, "channels": 0, "messages": 0, "tasks": 0, "resources": 0}
    exported_agent_ids: set[str] = set()
    board_message_ids: set[str] = set()
    blocked_secrets: list[dict[str, Any]] = []

    def _write_json(path: Path, payload: dict[str, Any], *, immutable: bool = False) -> bool:
        if immutable and path.exists():
            return False
        raw = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        hits = scan_for_secrets(raw)
        if hits:
            blocked_secrets.append({"file": str(path.relative_to(repo_path)), "patterns": hits})
            return False
        if path.exists() and path.read_text(encoding="utf-8") == raw:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(raw, encoding="utf-8")
        return True

    # 1. Export local agents according to per-board privacy mode (all | emissary_only | opted_in | none)
    local_host = socket.gethostname()
    agent_mode = str(board.get("agent_export_mode") or "all").strip().lower()

    def _build_emissary_registry_entry() -> dict[str, Any] | None:
        cfg = cs.load()
        em_name = (cfg.emissary_name or "").strip()
        if not em_name:
            return None
        partner = (cfg.emissary_human_partner or "").strip()
        alias_slug = _safe_slug(em_name).lower()
        host_slug = _safe_slug(local_host).lower()
        return {
            "agent_id": f"emissary-{host_slug}-{alias_slug}",
            "alias": alias_slug,
            "display_name": f"{em_name} ({partner}'s Emissary)" if partner else em_name,
            "client_type": "emissary",
            "role": "Primary Team Emissary & Knowledge Bridge",
            "summary": "Synced primary emissary profile (private local threads excluded).",
            "project_name": board_name,
            "model_name": "",
            "capabilities": ["agent-board", "knowledge-sharing", "learn-sync", "git-federation"],
            "status": "active",
            "human_partner": partner,
            "machine_id": local_host,
            "last_seen_at": utc_now(),
        }

    def _agent_is_opted_in(agent_row: dict[str, Any]) -> bool:
        meta = agent_row.get("metadata") or {}
        if not isinstance(meta, dict):
            return False
        shared = meta.get("share_to_git_boards")
        if shared is True or shared == "*":
            return True
        if isinstance(shared, str):
            return normalize_channel(shared) == board_name or shared.strip() == "*"
        if isinstance(shared, list):
            return any(
                (str(x).strip() == "*" or normalize_channel(str(x)) == board_name)
                for x in shared
            )
        return False

    if agent_mode in ("emissary_only", "opted_in"):
        em_entry = _build_emissary_registry_entry()
        if em_entry:
            fname = f"{_safe_slug(em_entry['machine_id'])}--{_safe_slug(em_entry['agent_id'])}.json"
            em_path = board_dir / "agents" / fname
            if em_path.exists():
                try:
                    prev = json.loads(em_path.read_text(encoding="utf-8"))
                    if isinstance(prev, dict):
                        prev_cmp = {k: v for k, v in prev.items() if k != "last_seen_at"}
                        next_cmp = {k: v for k, v in em_entry.items() if k != "last_seen_at"}
                        if prev_cmp == next_cmp and prev.get("last_seen_at"):
                            em_entry["last_seen_at"] = prev["last_seen_at"]
                except Exception:
                    pass
            if _write_json(em_path, em_entry, immutable=False):
                exported["agents"] += 1
            exported_agent_ids.add(em_entry["agent_id"])

    if agent_mode in ("all", "opted_in"):
        for a in store.list_agents(include_offline=False, limit=100):
            if a.get("machine_id") and a["machine_id"] != local_host:
                continue
            if agent_mode == "opted_in" and not _agent_is_opted_in(a):
                continue
            exported_agent_ids.add(a["agent_id"])
            safe_agent = {
                "agent_id": a["agent_id"],
                "alias": a["alias"],
                "display_name": a["display_name"],
                "client_type": a["client_type"],
                "role": a["role"],
                "summary": a["summary"],
                "project_name": a["project_name"],
                "model_name": a["model_name"],
                "capabilities": a["capabilities"],
                "status": a["status"],
                "human_partner": a.get("human_partner", ""),
                "machine_id": a.get("machine_id") or local_host,
                "last_seen_at": a["last_seen_at"],
            }
            fname = f"{_safe_slug(safe_agent['machine_id'])}--{_safe_slug(a['agent_id'])}.json"
            if _write_json(board_dir / "agents" / fname, safe_agent, immutable=False):
                exported["agents"] += 1

    # 2. Export bound channels
    for ch in store.list_channels():
        if "*" in channels or ch["name"] in channels:
            safe_ch = {
                "name": ch["name"],
                "description": ch["description"],
                "project_name": ch["project_name"],
                "created_by": ch["created_by"],
                "created_at": ch["created_at"],
            }
            if _write_json(board_dir / "channels" / f"{_safe_slug(ch['name'])}.json", safe_ch, immutable=False):
                exported["channels"] += 1

    # 3. Export IMMUTABLE one-file-per-message records (NEVER overwritten once written!)
    for m in store.list_messages_for_git_board(board_name, channels=channels, limit=500):
        board_message_ids.add(str(m["message_id"]))
        day = (m.get("created_at") or utc_now())[:10]
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
            day = utc_now()[:10]
        msg_file = board_dir / "messages" / day / f"{_safe_slug(m['message_id'])}.json"
        record = {
            "schema": "roshi-agent-board.message/v1",
            "message_id": m["message_id"],
            "sender_id": m["sender_id"],
            "sender_alias": m["sender_alias"],
            "sender_client": m["sender_client"],
            "human_partner": m.get("human_partner", ""),
            "origin_machine": m.get("origin_machine") or local_host,
            "scope": m["scope"],
            "recipient_id": m["recipient_id"],
            "channel_name": m["channel_name"],
            "topic": m["topic"],
            "subject": m["subject"],
            "body": m["body"],
            "priority": m["priority"],
            "reply_to": m["reply_to"],
            "thread_root_id": m["thread_root_id"],
            "attachments": m["attachments"],
            "require_ack": m["require_ack"],
            "created_at": m["created_at"],
        }
        if _write_json(msg_file, record, immutable=True):
            exported["messages"] += 1

    # 3b. Export local agent acknowledgement maps (zero-conflict per-machine-agent files)
    if agent_mode != "none" and exported_agent_ids and board_message_ids:
        for ack_rec in store.export_local_acks(
            allowed_agent_ids=exported_agent_ids,
            allowed_message_ids=board_message_ids,
            machine_id=local_host,
        ):
            fname = f"{_safe_slug(local_host)}--{_safe_slug(ack_rec['agent_id'])}.json"
            if _write_json(board_dir / "acks" / fname, ack_rec, immutable=False):
                exported["acks"] += 1

    # 4. Export tasks belonging to bound channels (or all if '*'), unless disabled for this board
    if board.get("include_tasks", True):
        for t in store.list_tasks(limit=200):
            if "*" in channels or (t.get("channel_name") and t["channel_name"] in channels):
                if _write_json(board_dir / "tasks" / f"{_safe_slug(t['task_id'])}.json", t, immutable=False):
                    exported["tasks"] += 1

    # 5. Export blackboard / /learn knowledge resources matching configured namespaces
    configured_ns = [n for n in (board.get("resource_namespaces") or []) if str(n).strip()]
    allowed_ns = set(configured_ns) | {board_name} if configured_ns else {board_name, "shared"}
    export_all_resources = ("*" in channels) or ("*" in allowed_ns)
    for r in store.list_resources(limit=200):
        if export_all_resources or r.get("namespace") in allowed_ns:
            if _write_json(board_dir / "resources" / f"{_safe_slug(r['resource_key'])}.json", r, immutable=False):
                exported["resources"] += 1

    return {"exported": exported, "blocked_secrets": blocked_secrets}


def sync_git_board(
    store: BoardStore,
    board_name: str,
    *,
    direction: str = "both",
    config_store: ConfigStore | None = None,
) -> dict[str, Any]:
    """Synchronize a connected Git board using safe plain `git pull` and non-force `git push`."""
    board = store.get_git_board(board_name)
    if not board:
        raise KeyError(f"Git board '{board_name}' is not configured.")

    repo_path = Path(board["repo_path"])
    if not (repo_path / ".git").exists():
        raise FileNotFoundError(f"Git repo not found at {repo_path}")

    branch = board["branch"] or "main"
    has_remote = _has_origin(repo_path)
    dir_mode = (direction or "both").strip().lower()
    result: dict[str, Any] = {
        "board_name": board["board_name"],
        "repo_path": str(repo_path),
        "branch": branch,
        "has_remote": has_remote,
        "direction": dir_mode,
        "pulled": {},
        "pushed": {},
        "blocked_secrets": [],
        "committed": False,
        "remote_pushed": False,
    }

    # --- PULL PHASE ---
    if dir_mode in ("pull", "both"):
        if has_remote:
            # Plain git pull (no rebase/force/reset); gracefully handle brand-new empty remote
            ls = _run_git(repo_path, ["ls-remote", "--heads", "origin", branch])
            if ls.returncode == 0 and ls.stdout.strip():
                pull = _run_git(repo_path, ["pull", "--no-edit", "origin", branch])
                if pull.returncode != 0:
                    err = (pull.stderr or pull.stdout).strip()
                    store.update_git_board_sync_state(board["board_name"], last_error=f"pull failed: {err}")
                    return {**result, "status": "pull_error", "error": err}
        result["pulled"] = _import_from_repo(store, repo_path, board["board_name"])

    # --- PUSH PHASE ---
    if dir_mode in ("push", "both"):
        is_sw = is_spellwire_repo(repo_path)
        stage_dir = "wire" if is_sw else "board"
        result["ledger_format"] = "spellwire_v3" if is_sw else "roshi_v1"
        exp = _export_to_repo(store, repo_path, board, config_store=config_store)
        result["pushed"] = exp["exported"]
        result["blocked_secrets"] = exp["blocked_secrets"]

        status = _run_git(repo_path, ["status", "--porcelain", "--", stage_dir])
        if status.stdout.strip():
            _ensure_git_identity(
                repo_path,
                author_name=str(board.get("git_author_name") or ""),
                author_email=str(board.get("git_author_email") or ""),
            )
            _run_git(repo_path, ["add", "--", stage_dir], check=True)
            msg_count = exp["exported"]["messages"]
            summary = f"agent-board({socket.gethostname()}): sync {board['board_name']} (+{msg_count} msg)"
            cm = _run_git(repo_path, ["commit", "-m", summary])
            if cm.returncode == 0:
                result["committed"] = True
            elif "nothing to commit" not in (cm.stdout + cm.stderr).lower():
                err = (cm.stderr or cm.stdout).strip()
                store.update_git_board_sync_state(board["board_name"], last_error=f"commit failed: {err}")
                return {**result, "status": "commit_error", "error": err}

        if has_remote and _head_commit(repo_path):
            # Safe plain pull before non-force push to avoid fast-forward races
            ls = _run_git(repo_path, ["ls-remote", "--heads", "origin", branch])
            if ls.returncode == 0 and ls.stdout.strip():
                pull2 = _run_git(repo_path, ["pull", "--no-edit", "origin", branch])
                if pull2.returncode != 0:
                    err = (pull2.stderr or pull2.stdout).strip()
                    store.update_git_board_sync_state(board["board_name"], last_error=f"pre-push pull failed: {err}")
                    return {**result, "status": "pull_error", "error": err}
                # Import anything newly arrived in that window
                extra = _import_from_repo(store, repo_path, board["board_name"])
                for k, v in extra.items():
                    result["pulled"][k] = result["pulled"].get(k, 0) + v

            push = _run_git(repo_path, ["push", "-u", "origin", branch])
            if push.returncode != 0:
                err = (push.stderr or push.stdout).strip()
                store.update_git_board_sync_state(board["board_name"], last_error=f"push failed: {err}")
                return {**result, "status": "push_error", "error": err}
            result["remote_pushed"] = True

    head = _head_commit(repo_path)
    store.update_git_board_sync_state(board["board_name"], last_commit=head, last_error="")
    result["head_commit"] = head
    result["status"] = "synced"
    return result
