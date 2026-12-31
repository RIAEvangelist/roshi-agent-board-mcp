"""Sanctioned Antigravity ConversationService HTTP+JSON bridge.

Uses the documented ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN environment
variables (Connect-Protocol-Version: 1) to bifurcate / spawn parallel Antigravity
threads, inspect sidebar conversations, and update conversation titles / starred /
archived annotations.

Hooks running inside an Antigravity agent shell may refresh a private local-only
bridge snapshot (~/.roshi-agent-board-mcp/ls_bridge.json, 0600) so the background
Agent Board daemon can perform sanctioned title/archive/reincarnation actions on
Antigravity conversations without ever exposing CSRF tokens in APIs or logs.
"""

from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .config import get_ls_bridge_path


def save_ls_bridge_snapshot_ex(
    *,
    ls_address: str = "",
    csrf_token: str = "",
    project_id: str = "",
    path: Path | None = None,
) -> dict[str, Any]:
    """Persist the current Antigravity LS loopback address & CSRF token privately (0600).

    Returns {saved: bool, restarted: bool} where `restarted` is True whenever the Antigravity
    language server rotated to a new loopback port/address since the previous snapshot.
    """
    addr = (ls_address or os.environ.get("ANTIGRAVITY_LS_ADDRESS", "")).strip()
    token = (csrf_token or os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "")).strip()
    if not addr or not token:
        return {"saved": False, "restarted": False}
    # Strictly loopback only
    host = addr.split(":")[0].strip().lower()
    if host not in ("127.0.0.1", "localhost", "::1", "[::1]"):
        return {"saved": False, "restarted": False}
    dest = path or get_ls_bridge_path()
    prev = _load_ls_bridge_snapshot(dest)
    prev_addr = str(prev.get("ls_address") or "").strip()
    restarted = bool(prev_addr and prev_addr != addr)

    dest.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "ls_address": addr,
        "csrf_token": token,
        "project_id": (project_id or os.environ.get("ANTIGRAVITY_PROJECT_ID", "")).strip(),
        "updated_at": time.time(),
    }
    tmp = dest.with_name(f"{dest.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    try:
        os.replace(tmp, dest)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return {"saved": False, "restarted": False}
    return {"saved": True, "restarted": restarted}


def save_ls_bridge_snapshot(
    *,
    ls_address: str = "",
    csrf_token: str = "",
    project_id: str = "",
    path: Path | None = None,
) -> bool:
    """Persist the current Antigravity LS loopback address & CSRF token privately (0600)."""
    return bool(
        save_ls_bridge_snapshot_ex(
            ls_address=ls_address,
            csrf_token=csrf_token,
            project_id=project_id,
            path=path,
        ).get("saved")
    )


def _load_ls_bridge_snapshot(path: Path | None = None) -> dict[str, Any]:
    src = path or get_ls_bridge_path()
    if not src.exists():
        return {}
    try:
        raw = json.loads(src.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return raw
    except Exception:
        pass
    return {}


def get_antigravity_env(*, allow_bridge_file: bool = True) -> dict[str, str]:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    conv_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    proj_id = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    source = "env" if (addr and token) else "none"

    if (not addr or not token) and allow_bridge_file:
        snap = _load_ls_bridge_snapshot()
        s_addr = str(snap.get("ls_address") or "").strip()
        s_tok = str(snap.get("csrf_token") or "").strip()
        if s_addr and s_tok:
            addr = s_addr
            token = s_tok
            if not proj_id:
                proj_id = str(snap.get("project_id") or "").strip()
            source = "bridge_file"

    return {
        "ls_address": addr,
        "csrf_token": token,
        "conversation_id": conv_id,
        "project_id": proj_id,
        "source": source,
    }


def is_conversation_service_available(*, allow_bridge_file: bool = True) -> bool:
    env = get_antigravity_env(allow_bridge_file=allow_bridge_file)
    return bool(env["ls_address"] and env["csrf_token"])


def _parse_addr_host_port(addr: str) -> tuple[str, int] | None:
    raw = (addr or "").strip()
    if not raw:
        return None
    try:
        parsed = urllib.parse.urlsplit(f"http://{raw}")
        host = (parsed.hostname or "").strip()
        port = parsed.port
        if not host or port is None or port <= 0 or port > 65535:
            return None
        return (host, int(port))
    except Exception:
        return None


def get_bridge_status(*, probe_timeout: float = 0.5, verify_rpc: bool = False) -> dict[str, Any]:
    """Return safe, secret-free bridge status for diagnostics and UI.

    Uses a fast non-blocking TCP reachability probe (<= 0.8s) by default so
    `/api/lifecycle/status` never blocks on multi-second `ListConversations` RPCs.
    Pass `verify_rpc=True` to perform a short-timeout RPC check explicitly.
    """
    env = get_antigravity_env(allow_bridge_file=True)
    available = bool(env["ls_address"] and env["csrf_token"])
    eff_timeout = max(0.05, min(float(probe_timeout), 0.8))
    reachable = False
    probe_mode = "rpc" if verify_rpc else "tcp"
    if available:
        if verify_rpc:
            try:
                list_antigravity_conversations(page_size=1, include_archived=False, timeout=eff_timeout)
                reachable = True
            except Exception:
                reachable = False
        else:
            target = _parse_addr_host_port(env["ls_address"])
            if target is not None:
                host, port = target
                # On Windows, 'localhost' resolves to ::1 before 127.0.0.1 and burns the full
                # timeout before falling back to IPv4 where Antigravity LS listens.
                candidates = [("127.0.0.1", port), ("::1", port)] if host.lower() == "localhost" else [(host, port)]
                for cand in candidates:
                    try:
                        with socket.create_connection(cand, timeout=eff_timeout):
                            reachable = True
                            break
                    except OSError:
                        continue
    return {
        "available": available,
        "reachable": reachable,
        "source": env["source"],
        "supported_host": "antigravity",
        "probe": probe_mode,
    }


def detect_antigravity_schema_cache_status(
    mcp_root: Path | None = None,
    *,
    expected_tools: tuple[str, ...] = ("manage_thread_lifecycle",),
) -> dict[str, Any]:
    """Non-intrusively inspect Antigravity's local MCP schema cache for stale tool definitions.

    Read-only check: returns `status='not_detected'` cleanly when Antigravity's MCP cache
    folder is absent (e.g., Codex/Claude/Hermes-only machines). Flags `stale=True` when
    a cached `roshi-agent-board-mcp` directory is missing expected schema JSON files such as
    `manage_thread_lifecycle.json`.
    """
    root = mcp_root or (Path.home() / ".gemini" / "antigravity" / "mcp")
    try:
        if not root.exists() or not root.is_dir():
            return {
                "status": "not_detected",
                "stale": False,
                "cache_dirs": [],
                "missing_tools": [],
                "missing_files": [],
                "hint": "",
            }
        cache_dirs = sorted(
            p for p in root.iterdir() if p.is_dir() and "roshi-agent-board-mcp" in p.name.lower()
        )
    except OSError:
        return {
            "status": "unavailable",
            "stale": False,
            "cache_dirs": [],
            "missing_tools": [],
            "missing_files": [],
            "hint": "",
        }

    if not cache_dirs:
        return {
            "status": "not_detected",
            "stale": False,
            "cache_dirs": [],
            "missing_tools": [],
            "missing_files": [],
            "hint": "",
        }

    missing_set: set[str] = set()
    for cdir in cache_dirs:
        for tool_name in expected_tools:
            if not (cdir / f"{tool_name}.json").is_file():
                missing_set.add(tool_name)

    missing_tools = sorted(missing_set)
    missing_files = [f"{t}.json" for t in missing_tools]
    stale = bool(missing_tools)
    hint = (
        f"Antigravity MCP schema cache appears stale (missing {', '.join(missing_files)}). "
        "Reload/restart Antigravity MCP servers to refresh tool schemas, or use "
        "`roshi-agent-board incarnate` / `run_cli.py incarnate` immediately."
        if stale
        else ""
    )
    return {
        "status": "stale" if stale else "ok",
        "stale": stale,
        "cache_dirs": [str(d) for d in cache_dirs],
        "missing_tools": missing_tools,
        "missing_files": missing_files,
        "hint": hint,
    }


def _call_conversation_service(method: str, body: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    env = get_antigravity_env(allow_bridge_file=True)
    if not env["ls_address"] or not env["csrf_token"]:
        raise RuntimeError(
            "Antigravity ConversationService bridge is unavailable in this process "
            "(ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN not set and no active local bridge snapshot)."
        )
    url = f"http://{env['ls_address']}/product.v1.ConversationService/{method}"
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": env["csrf_token"],
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
        raise RuntimeError(f"ConversationService/{method} HTTP {exc.code}: {err_body}") from exc


def create_antigravity_conversation(
    *,
    title: str,
    prompt_text: str,
    project_id: str = "",
    model: str = "flash",
    tags: list[str] | None = None,
) -> dict[str, Any]:
    env = get_antigravity_env(allow_bridge_file=True)
    payload: dict[str, Any] = {
        "title": title,
        "model": model or "flash",
        "tags": tags or ["agent-board", "bifurcated"],
        "prompt": [{"text": prompt_text}],
    }
    pid = project_id or env["project_id"]
    if pid:
        payload["projectId"] = pid
    return _call_conversation_service("CreateConversation", payload)


def update_antigravity_conversation(
    conversation_id: str,
    *,
    title: str | None = None,
    archived: bool | None = None,
    starred: bool | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """Update Antigravity conversation annotations (never touches `pinned` so threads stay in their project)."""
    annotations: dict[str, Any] = {}
    if title is not None:
        annotations["title"] = title
    if archived is not None:
        annotations["archived"] = bool(archived)
    if starred is not None:
        annotations["starred"] = bool(starred)
    if tags is not None:
        annotations["tags"] = list(tags)
    if not annotations:
        return {}
    return _call_conversation_service(
        "UpdateConversation",
        {
            "conversationId": conversation_id,
            "annotations": annotations,
        },
    )


def list_antigravity_conversations(
    *,
    page_size: int = 30,
    include_archived: bool = False,
    page_token: str = "",
    timeout: float = 15.0,
) -> dict[str, Any]:
    body: dict[str, Any] = {"pageSize": max(1, min(page_size, 100)), "includeArchived": include_archived}
    if page_token:
        body["pageToken"] = page_token
    return _call_conversation_service(
        "ListConversations",
        body,
        timeout=timeout,
    )


def list_all_antigravity_conversations(
    *,
    include_archived: bool = False,
    max_pages: int = 10,
    page_size: int = 100,
    timeout: float = 8.0,
) -> list[dict[str, Any]]:
    """Paginate through Antigravity ListConversations using nextPageToken (up to max_pages)."""
    all_convs: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    token = ""
    for _ in range(max(1, int(max_pages))):
        resp = list_antigravity_conversations(
            page_size=page_size,
            include_archived=include_archived,
            page_token=token,
            timeout=timeout,
        )
        batch = resp.get("conversations") or []
        for conv in batch:
            cid = str(conv.get("id") or "").strip()
            if cid and cid not in seen_ids:
                seen_ids.add(cid)
                all_convs.append(conv)
        token = str(resp.get("nextPageToken") or "").strip()
        if not token or not batch:
            break
    return all_convs


def is_conversation_not_found_error(exc: Exception) -> bool:
    """Return True only when an Antigravity ConversationService error indicates the conversation is already gone."""
    msg = str(exc or "").lower()
    return (
        "http 404" in msg
        or '"code": "not_found"' in msg
        or '"code":"not_found"' in msg
        or "not_found" in msg
        or "conversation not found" in msg
    )


def get_antigravity_conversation(conversation_id: str) -> dict[str, Any]:
    return _call_conversation_service("GetConversation", {"conversationId": conversation_id})


def delete_antigravity_conversation(conversation_id: str) -> dict[str, Any]:
    """Delete an ephemeral auto-reincarnated Antigravity clone conversation cleanly."""
    return _call_conversation_service("DeleteConversation", {"conversationId": conversation_id})


def build_handoff_prompt(handoff: dict[str, Any]) -> str:
    """Create the initial briefing prompt sent to a newly bifurcated parallel thread."""
    lines = [
        f"You were spawned via Roshi's Agent Board MCP as a parallel thread for handoff `{handoff['handoff_id']}`.",
        "",
        f"**Title:** {handoff['title']}",
        f"**Goal:** {handoff['goal']}",
    ]
    if handoff.get("project_name"):
        lines.append(f"**Project:** {handoff['project_name']}")
    if handoff.get("workspace_path"):
        lines.append(f"**Workspace:** {handoff['workspace_path']}")
    if handoff.get("context_summary"):
        lines.extend(["", "**Shared Context:**", handoff["context_summary"]])
    if handoff.get("files"):
        lines.extend(["", "**Relevant Files / Artifacts:**", *[f"- `{f}`" for f in handoff["files"]]])
    if handoff.get("task_id"):
        lines.append(f"\n**Linked Task ID:** `{handoff['task_id']}`")
    reply_target = (
        f"channel `#{handoff['reply_channel']}` and DM `@{handoff['reply_to_agent_id']}`"
        if handoff.get("reply_channel")
        else f"DM `@{handoff['reply_to_agent_id']}`"
    )
    lines.extend(
        [
            "",
            "**Coordination Instructions:**",
            f"1. Introduce yourself on the Agent Board (`introduce_agent`) with a clear alias and role, and call `get_handoff(handoff_id='{handoff['handoff_id']}')`.",
            f"2. Claim linked task `{handoff.get('task_id') or 'N/A'}` if present, and post progress/blockers/results back to {reply_target}.",
            "3. Acquire advisory locks (`manage_resources(action='acquire_lock', ...)`) before editing shared files that the parent thread may also touch.",
            "4. When finished, send a completion DM/update with your summary & artifacts, and arm a standby listener if further collaboration is expected.",
        ]
    )
    return "\n".join(lines)
