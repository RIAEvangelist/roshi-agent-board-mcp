"""Antigravity & Claude Code lifecycle hook handlers for Roshi's Agent Board MCP.

Runs pure Python stdlib + SQLite WAL directly (<10ms) so it never blocks
or slows down the agent loop.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any
import json
import os
import urllib.request

from .antigravity_bridge import save_ls_bridge_snapshot_ex
from .config import ConfigStore
from .lifecycle import auto_rescue_if_marked, inspect_transcript_compactions, promote_on_human_interaction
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
        sc = m.get("screening") or {}
        hold_tag = f" [SCREENING:{str(sc.get('verdict')).upper()}]" if sc.get("verdict") in ("hold", "caution") else ""
        subj = f" — {m['subject']}" if m.get("subject") else ""
        client = f"/{m['sender_client']}" if m.get("sender_client") else ""
        max_chars = 120 if sc.get("verdict") == "hold" else 280
        body_preview = " ".join(m["body"].strip().split())
        if len(body_preview) > max_chars:
            body_preview = body_preview[: max_chars - 3].rstrip() + "..."
        lines.append(
            f"- ({m['message_id']}) [{scope_tag}{topic_tag}]{prio_tag}{hold_tag} from @{m['sender_alias']}{client}{subj}: {body_preview}"
        )
    lines.append(
        "Use roshi-agent-board-mcp (check_inbox/send_message/ack_messages) to reply or ack."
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
    cfg_store = config_store or ConfigStore()
    cfg = cfg_store.load()
    if not cfg.hook_enabled:
        return {}

    is_claude = "hook_event_name" in payload and "hookEventName" not in payload
    event = str(payload.get("hookEventName") or payload.get("hook_event_name") or "").strip()
    conv_id = str(payload.get("conversationId") or payload.get("session_id") or "").strip()
    if not conv_id:
        return {}

    # Silently refresh the private loopback Antigravity LS bridge snapshot for background lifecycle sweeps.
    # Only run against live production state (skip when tests pass isolated store/config_store).
    # If ANTIGRAVITY_LS_ADDRESS rotated (server restart detected) and auto_restart_interrupted is ON,
    # nudge the long-lived daemon asynchronously (<250ms fire-and-forget) to recover interrupted tasks right away!
    if not is_claude and store is None and config_store is None:
        try:
            bridge_res = save_ls_bridge_snapshot_ex()
            if bridge_res.get("restarted") and bool(getattr(cfg, "auto_restart_interrupted", True)):
                try:
                    url = f"http://127.0.0.1:{int(cfg.daemon_port or 8785)}/api/lifecycle/on-restart"
                    headers = {"Content-Type": "application/json"}
                    if cfg.daemon_token:
                        headers["Authorization"] = f"Bearer {cfg.daemon_token}"
                    req = urllib.request.Request(
                        url,
                        data=json.dumps({"exclude_agent_ids": [conv_id], "silent_minutes": 1.0}).encode("utf-8"),
                        headers=headers,
                        method="POST",
                    )
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                    opener.open(req, timeout=0.25).read()
                except Exception:
                    pass
        except Exception:
            pass

    db = store or BoardStore()
    ag_project_id = "" if is_claude else os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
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
        if ag_project_id and not agent.get("antigravity_project_id"):
            try:
                db.update_agent_lifecycle(conv_id, antigravity_project_id=ag_project_id)
            except Exception:
                pass
        auto_rescue_if_marked(db, cfg_store, conv_id)
        if last_user_input:
            try:
                db.update_agent_lifecycle(conv_id, awaiting_human_review=False)
            except Exception:
                pass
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
            exclude_unmentioned_general=True,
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
            if ag_project_id and not existing.get("antigravity_project_id"):
                try:
                    db.update_agent_lifecycle(conv_id, antigravity_project_id=ag_project_id)
                except Exception:
                    pass
            auto_rescue_if_marked(db, cfg_store, conv_id)
            if last_user_input:
                if existing.get("awaiting_human_review"):
                    try:
                        db.update_agent_lifecycle(conv_id, awaiting_human_review=False)
                    except Exception:
                        pass
                # If a human interacts with a 🔥 reincarnated thread or 🤖 temporary worker,
                # immediately promote it to a normal permanent thread and strip its 🔥 / 🤖 icon!
                # Guard: ignore initial automated spawn turn (inv_num <= 1 on PreInvocation), system prompts,
                # and explicit human requests asking the thread to self-delete/clean up!
                low_in = last_user_input.lower()
                is_auto_prompt = (
                    last_user_input.startswith("You are an **ephemeral")
                    or last_user_input.startswith("You are a **manually reincarnated")
                    or last_user_input.startswith("You are a **temporary")
                    or last_user_input.startswith("You are a **crash-recovery")
                    or last_user_input.startswith("[AGENT BOARD]")
                    or "self delete" in low_in
                    or "self-delete" in low_in
                    or "delete this thread" in low_in
                    or "delete this chat" in low_in
                )
                if (event == "UserPromptSubmit" or inv_num >= 2) and not is_auto_prompt:
                    try:
                        promote_on_human_interaction(db, cfg_store, conv_id)
                    except Exception:
                        pass
                if not is_low_signal_prompt(last_user_input):
                    db.record_agent_activity(conv_id, last_user_input, set_current_task=True)

        compaction_notice = ""
        if (
            not is_claude
            and bool(getattr(cfg, "auto_rotate_bloated_context", True))
            and existing
            and not existing.get("is_subagent")
            and str(existing.get("lifecycle_state") or "") not in ("ephemeral_worker", "retired_to_graveyard", "archived")
        ):
            t_path = transcript_path or str(existing.get("transcript_path") or "")
            if t_path:
                try:
                    t_file = Path(t_path)
                    if t_file.name == "transcript_full.jsonl" and t_file.with_name("transcript.jsonl").is_file():
                        t_file = t_file.with_name("transcript.jsonl")
                    if t_file.is_file() and t_file.stat().st_size >= 65536:
                        cinfo = inspect_transcript_compactions(str(t_file), agent_id=conv_id, max_checkpoint_chars=256)
                        ccount = int(cinfo.get("compaction_count") or 0)
                        max_c = max(1, int(getattr(cfg, "context_rotate_max_compactions", 2)))
                        ex_meta = dict(existing.get("metadata") or {}) if isinstance(existing.get("metadata"), dict) else {}
                        prev_warned = int(ex_meta.get("last_compaction_advisory_count") or 0)
                        if ccount >= max_c and ccount > prev_warned:
                            ex_meta["last_compaction_advisory_count"] = ccount
                            db.register_agent(conv_id, metadata=ex_meta, auto_join_general=False)
                            compaction_notice = (
                                f"[AGENT BOARD — CONTEXT SUCCESSION RECOMMENDED] This thread has reached {ccount} context "
                                f"compactions (policy max: {max_c}). To prevent context degradation, finish your immediate step, "
                                f"distill your active state/decisions/standing cadence into a concise summary, and designate a "
                                f"fresh permanent successor via `manage_thread_lifecycle(action='retire_to_successor', "
                                f"agent_id='{conv_id}', knowledge_summary='...')` (or `python run_cli.py retire-to-successor "
                                f"--agent {conv_id} --summary \"...\"`). Your successor will inherit your knowledge brief, "
                                f"transcript access, ★ star protection, channels, subscriptions, and open tasks while this "
                                f"thread retires cleanly to the graveyard (`💀` + archived)."
                            )
                except Exception:
                    pass

        pending = db.get_inbox(
            conv_id,
            unread_only=True,
            include_delivered=False,
            delivery_modes=["hook_inject", "standby_wake"],
            exclude_unmentioned_general=True,
            limit=cfg.hook_inject_limit,
            mark_state="delivered",
        )
        blocks: list[str] = []
        if compaction_notice:
            blocks.append(compaction_notice)
        if pending:
            blocks.append(
                _format_messages_block(
                    pending,
                    f"[AGENT BOARD — {len(pending)} NEW UNREAD MESSAGE(S)]",
                )
            )
        if not blocks:
            return {}

        return _inject("\n\n".join(blocks))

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
                exclude_unmentioned_general=True,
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
