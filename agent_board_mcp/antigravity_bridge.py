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
import time
import urllib.error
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


def get_bridge_status() -> dict[str, Any]:
    """Return safe, secret-free bridge status for diagnostics and UI."""
    env = get_antigravity_env(allow_bridge_file=True)
    available = bool(env["ls_address"] and env["csrf_token"])
    reachable = False
    if available:
        try:
            list_antigravity_conversations(page_size=1, include_archived=False)
            reachable = True
        except Exception:
            reachable = False
    return {
        "available": available,
        "reachable": reachable,
        "source": env["source"],
        "supported_host": "antigravity",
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
