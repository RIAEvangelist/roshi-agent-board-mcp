"""Sanctioned Antigravity ConversationService HTTP+JSON bridge.

Uses the documented ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN environment
variables (Connect-Protocol-Version: 1) to bifurcate / spawn parallel Antigravity
threads and inspect sidebar conversations.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from typing import Any


def get_antigravity_env() -> dict[str, str]:
    return {
        "ls_address": os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip(),
        "csrf_token": os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip(),
        "conversation_id": os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip(),
        "project_id": os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip(),
    }


def is_conversation_service_available() -> bool:
    env = get_antigravity_env()
    return bool(env["ls_address"] and env["csrf_token"])


def _call_conversation_service(method: str, body: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
    env = get_antigravity_env()
    if not env["ls_address"] or not env["csrf_token"]:
        raise RuntimeError(
            "ANTIGRAVITY_LS_ADDRESS and ANTIGRAVITY_CSRF_TOKEN are not set in this process. "
            "Run via the agent's shell (run_command) using `python run_cli.py spawn-handoff <handoff_id>`."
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
    env = get_antigravity_env()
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


def list_antigravity_conversations(*, page_size: int = 30, include_archived: bool = False) -> dict[str, Any]:
    return _call_conversation_service(
        "ListConversations",
        {"pageSize": max(1, min(page_size, 100)), "includeArchived": include_archived},
    )


def get_antigravity_conversation(conversation_id: str) -> dict[str, Any]:
    return _call_conversation_service("GetConversation", {"conversationId": conversation_id})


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
