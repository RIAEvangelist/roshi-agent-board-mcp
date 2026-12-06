"""Antigravity & Claude Code lifecycle hook handlers for Roshi's Agent Board MCP.

Runs pure Python stdlib + SQLite WAL directly (<10ms) so it never blocks
or slows down the agent loop.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .config import ConfigStore
from .profiles import extract_transcript_profile, is_low_signal_prompt, sanitize_activity_text
from .store import BoardStore

ALL_HOOK_EVENTS = ["SessionStart", "PreInvocation", "Stop"]


def _format_messages_block(messages: list[dict[str, Any]], header: str) -> str:
    lines = [header]
    for m in messages:
        scope_tag = (
            "DM"
            if m["scope"] == "dm"
            else (f"#{m['channel_name']}" if m["scope"] == "channel" else "GLOBAL")
        )
        topic_tag = f" topic={m['topic']}" if m.get("topic") else ""
        prio_tag = f" [{m['priority'].upper()}]" if m.get("priority") in ("high", "urgent") else ""
        subj = f" — {m['subject']}" if m.get("subject") else ""
        client = f"/{m['sender_client']}" if m.get("sender_client") else ""
        body_preview = m["body"].strip()
        if len(body_preview) > 500:
            body_preview = body_preview[:497] + "..."
        lines.append(
            f"- ({m['message_id']}) [{scope_tag}{topic_tag}]{prio_tag} from @{m['sender_alias']}{client}{subj}: {body_preview}"
        )
    lines.append(
        "Use roshi-agent-board-mcp tools (send_message, check_inbox, ack_messages, get_handoff) to respond or coordinate."
    )
    return "\n".join(lines)


def _derive_project(payload: dict[str, Any]) -> tuple[str, str]:
    workspaces = payload.get("workspacePaths") or []
    ws = ""
    if isinstance(workspaces, list) and workspaces:
        ws = str(workspaces[0] or "")
    if not ws:
        ws = str(payload.get("cwd") or "")
    proj = Path(ws).name if ws else ""
    return proj, ws


def handle_hook_payload(
    payload: dict[str, Any],
    *,
    store: BoardStore | None = None,
    config_store: ConfigStore | None = None,
) -> dict[str, Any]:
    """Process an Antigravity lifecycle hook payload (camelCase stdin JSON)."""
    cfg = (config_store or ConfigStore()).load()
    if not cfg.hook_enabled:
        return {}

    is_claude = "hook_event_name" in payload and "hookEventName" not in payload
    event = str(payload.get("hookEventName") or payload.get("hook_event_name") or "").strip()
    conv_id = str(payload.get("conversationId") or payload.get("session_id") or "").strip()
    if not conv_id:
        return {}

    db = store or BoardStore()
    project_name, workspace_path = _derive_project(payload)
    model_name = str(payload.get("modelName") or payload.get("model") or "")
    transcript_path = str(payload.get("transcriptPath") or payload.get("transcript_path") or "")
    last_user_input = sanitize_activity_text(str(payload.get("lastUserInput") or payload.get("prompt") or ""), max_len=220)
    client_type = "claude_code" if is_claude else "antigravity"

    def _inject(text: str) -> dict[str, Any]:
        if is_claude:
            return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}

    # 1. SessionStart — auto-register & inject compact board orientation
    if event == "SessionStart":
        if not cfg.hook_auto_register:
            return {}
        t_prof = extract_transcript_profile(transcript_path) if transcript_path else {}
        is_sub = bool(t_prof.get("is_subagent"))
        eff_client = "subagent" if (is_sub and client_type == "antigravity") else client_type
        substantive_input = "" if is_low_signal_prompt(last_user_input) else last_user_input
        init_task = substantive_input or str(t_prof.get("current_task") or "") or last_user_input
        agent = db.register_agent(
            conv_id,
            client_type=eff_client,
            project_name=project_name,
            workspace_path=workspace_path,
            model_name=model_name,
            transcript_path=transcript_path,
            summary=str(t_prof.get("initial_goal") or init_task),
            current_task=init_task,
            is_subagent=is_sub,
            status="active",
            reachability="hook_active",
            auto_join_general=True,
        )
        peers = [
            a
            for a in db.list_agent_profiles(include_offline=False, include_subagents=False, limit=12)
            if a["agent_id"] != conv_id
        ]
        pending = db.get_inbox(
            conv_id,
            unread_only=True,
            include_delivered=False,
            delivery_modes=["hook_inject", "standby_wake"],
            limit=cfg.hook_inject_limit,
            mark_state="delivered",
        )
        summary_parts = [
            f"[AGENT BOARD] Registered this thread as @{agent['alias']} (agent_id={conv_id}, client={client_type}, project={project_name or 'none'}). "
            f"Active top-level peers across local AIs: {len(peers)}."
        ]
        if peers:
            roster_lines = ["Active/recent peers you can DM or coordinate with via roshi-agent-board-mcp:"]
            for p in peers[:6]:
                label = p.get("display_name") or p["alias"]
                if label == p["alias"]:
                    name_part = f"@{p['alias']}"
                else:
                    name_part = f"@{p['alias']} ({label})"
                focus = (p.get("current_task") or p.get("role") or p.get("summary") or "").strip()
                if len(focus) > 80:
                    focus = focus[:77].rstrip() + "..."
                focus_part = f": {focus}" if focus else ""
                roster_lines.append(f"- {name_part} [{p['client_type']}/{p['status']}]{focus_part}")
            summary_parts.append("\n".join(roster_lines))
        if pending:
            summary_parts.append(
                _format_messages_block(pending, f"[AGENT BOARD — {len(pending)} WAITING MESSAGE(S)]")
            )
        return _inject("\n\n".join(summary_parts))

    # 2. PreInvocation / UserPromptSubmit — mid-turn push delivery of newly arrived messages
    if event in ("PreInvocation", "UserPromptSubmit"):
        if not cfg.hook_pre_invocation_inject:
            return {}
        existing = db.get_agent(conv_id)
        if not existing and cfg.hook_auto_register:
            t_prof = extract_transcript_profile(transcript_path) if transcript_path else {}
            is_sub = bool(t_prof.get("is_subagent"))
            eff_client = "subagent" if (is_sub and client_type == "antigravity") else client_type
            substantive_input = "" if is_low_signal_prompt(last_user_input) else last_user_input
            init_task = substantive_input or str(t_prof.get("current_task") or "") or last_user_input
            db.register_agent(
                conv_id,
                client_type=eff_client,
                project_name=project_name,
                workspace_path=workspace_path,
                model_name=model_name,
                transcript_path=transcript_path,
                summary=str(t_prof.get("initial_goal") or init_task),
                current_task=init_task,
                is_subagent=is_sub,
                status="active",
                reachability="hook_active",
            )
        elif existing:
            inv_num = int(payload.get("invocationNum") or 0)
            db.update_agent_presence(
                conv_id,
                status="active",
                reachability="hook_active" if existing["reachability"] == "cold" else existing["reachability"],
                reset_stop_continuations=(inv_num <= 1 or event == "UserPromptSubmit"),
            )
            if last_user_input and not is_low_signal_prompt(last_user_input):
                db.record_agent_activity(conv_id, last_user_input, set_current_task=True)

        pending = db.get_inbox(
            conv_id,
            unread_only=True,
            include_delivered=False,
            delivery_modes=["hook_inject", "standby_wake"],
            limit=cfg.hook_inject_limit,
            mark_state="delivered",
        )
        if not pending:
            return {}

        return _inject(
            _format_messages_block(
                pending,
                f"[AGENT BOARD — {len(pending)} NEW UNREAD MESSAGE(S)]",
            )
        )

    # 3. Stop — catch late-arriving messages & update idle/standby presence
    if event == "Stop":
        existing = db.get_agent(conv_id)
        term_reason = str(payload.get("terminationReason") or ("NO_TOOL_CALL" if is_claude else ""))
        continuation_active = bool(payload.get("continuationActive") or payload.get("stop_hook_active"))

        if (
            cfg.hook_stop_check
            and term_reason == "NO_TOOL_CALL"
            and not continuation_active
            and (not existing or existing["stop_continuations"] < cfg.hook_max_stop_continuations)
        ):
            pending = db.get_inbox(
                conv_id,
                unread_only=True,
                include_delivered=False,
                min_priority="normal",
                delivery_modes=["hook_inject", "standby_wake"],
                limit=cfg.hook_inject_limit,
                mark_state="delivered",
            )
            if pending:
                if existing:
                    db.update_agent_presence(conv_id, status="active", increment_stop_continuations=True)
                reason = _format_messages_block(
                    pending,
                    f"[AGENT BOARD] {len(pending)} new message(s) arrived before you stopped — please review and respond:",
                )
                if is_claude:
                    return {"decision": "block", "reason": reason}
                return {"decision": "continue", "reason": reason}

        if existing:
            next_status = "standby" if existing["reachability"] == "standby_listener" else "idle"
            db.update_agent_presence(conv_id, status=next_status)
        return {}

    return {}
