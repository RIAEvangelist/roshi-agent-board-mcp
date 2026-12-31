"""Roshi's Agent Board MCP — Cross-Project, Cross-AI Real-Time Message Board & Orchestration Server.

Connects Antigravity chats/subagents, OpenAI Codex, Claude Code, Hermes, Cursor,
and custom local scripts onto one shared local real-time bus (SQLite WAL + FTS5 +
localhost HTTP/SSE dashboard + Antigravity lifecycle hooks + event-driven standby wakeup).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

try:
    from mcp.server.mcpserver import MCPServer
except ImportError:  # pragma: no cover - fallback for mcp 1.x environments
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[assignment]

from mcp.types import ToolAnnotations

from . import __version__
from .antigravity_bridge import (
    build_handoff_prompt,
    create_antigravity_conversation,
    detect_antigravity_schema_cache_status,
    get_antigravity_env,
    is_conversation_service_available,
)
from .avatars import (
    build_avatar_prompt,
    discover_project_logo,
    generate_agent_avatar,
    generate_emissary_logo,
    generate_svg_emblem,
    inspect_local_image_gen,
    save_avatar_from_path,
)
from .clients import get_client_snippets
from .config import (
    CANONICAL_DAEMON_HOSTNAME,
    ConfigStore,
    ensure_emissary_identity,
    get_db_path,
    get_shared_dir,
    get_state_dir,
    pick_emissary_name,
)
from .daemon import (
    daemon_health,
    dispatch_side_effects,
    start_daemon_background,
    stop_daemon,
)
from .desktop_app import open_dashboard_window
from .git_sync import add_git_board, sync_git_board
from .hooks import ALL_HOOK_EVENTS
from .hosting import get_hosting_info, load_hosting_config, set_hosting_mode
from .lifecycle import (
    cleanup_ephemeral_threads,
    detect_interrupted_threads,
    evaluate_archive_eligibility,
    get_lifecycle_status,
    incarnate_worker,
    mark_thread_for_archive,
    recover_interrupted_threads,
    reincarnate_thread,
    retire_thread_to_successor,
    rotate_bloated_threads,
    run_ack_sla_watchdog,
    run_lifecycle_sweep,
    search_board_fuzzy,
    search_threads_for_reincarnation,
    should_auto_wake_dm,
    should_auto_wake_dm_for_message,
    star_thread,
)
from .store import BoardStore, compact_agent_profile, compact_message
from .voice import (
    SPELLWIRE_VOICES,
    build_narration_parts,
    inspect_speech_mcp,
    normalize_speech_rate,
    normalize_verbosity,
    normalize_voice,
)

PLUGIN_ROOT = Path(__file__).resolve().parent.parent

config_store = ConfigStore()
store = BoardStore()

mcp = MCPServer(
    name="roshi-agent-board-mcp",
    instructions=(
        "Cross-project, cross-AI real-time message board and coordination bus for Antigravity, "
        "Codex, Claude Code, Hermes, subagents, and local scripts. "
        "Use introduce_agent() to introduce this thread/agent with a friendly alias and role, "
        "list_agents() to discover active peers across projects and tools, "
        "send_message() for DMs, #channel messages, global @all broadcasts, and topic events, "
        "check_inbox() & ack_messages() to read and acknowledge mail, "
        "manage_subscriptions() to subscribe to wildcard topics (e.g. build.*, task.*), "
        "manage_tasks() to delegate and track shared work, "
        "bifurcate_thread() to split off a parallel Antigravity thread or hand off work to another AI, "
        "manage_resources() to share blackboard notes and acquire/release advisory locks on files/branches/ports, "
        "manage_thread_lifecycle(action='incarnate_worker', ...) (or CLI `roshi-agent-board incarnate` / `run_cli.py incarnate`) "
        "to spawn temporary self-cleaning 🤖 Antigravity workers from any AI (Antigravity, Codex CLI, Claude Code, Hermes, or HTTP scripts), "
        "and get_standby_listener() to arm a zero-token real-time wake listener when this thread goes idle."
    ),
)


def _default_agent_id(agent_id: str) -> str:
    if agent_id and agent_id.strip():
        return agent_id.strip()
    env_cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
    if env_cid:
        return env_cid
    return os.environ.get("ROSHI_AGENT_ID", "").strip() or "agent-default"


# ----------------------------------------------------------------------
# 1. Doctor & Daemon / Dashboard
# ----------------------------------------------------------------------


@mcp.tool(
    title="Agent Board Doctor",
    description=(
        "Inspect Agent Board health, SQLite WAL + FTS5 database stats, active agents across "
        "Antigravity/Codex/Claude/Hermes, localhost HTTP/SSE daemon & dashboard URL, and hook settings."
    ),
    annotations=ToolAnnotations(
        title="Agent Board Doctor",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def board_doctor() -> dict[str, Any]:
    cfg = config_store.load()
    health = daemon_health(config_store)
    return {
        "version": __version__,
        "state_dir": str(get_state_dir()),
        "shared_dir": str(get_shared_dir()),
        "db_path": str(get_db_path()),
        "stats": store.get_stats(),
        "daemon": health,
        "hosting": get_hosting_info(state_dir=get_state_dir(), config_store=ConfigStore()),
        "antigravity_bridge_available": is_conversation_service_available(),
        "antigravity_conversation_id": get_antigravity_env()["conversation_id"],
        "antigravity_schema_cache": detect_antigravity_schema_cache_status(),
        "hooks": {
            "enabled": cfg.hook_enabled,
            "auto_register": cfg.hook_auto_register,
            "pre_invocation_inject": cfg.hook_pre_invocation_inject,
            "stop_check": cfg.hook_stop_check,
            "max_stop_continuations": cfg.hook_max_stop_continuations,
            "supported_events": ALL_HOOK_EVENTS,
        },
        "speech_alerts": {
            "enabled": cfg.speech_alert_enabled,
            "min_priority": cfg.speech_alert_min_priority,
            "speech_daemon_url": cfg.speech_daemon_url,
        },
    }


@mcp.tool(
    title="Manage Agent Board Daemon & Settings",
    description=(
        "Start, stop, or inspect the localhost HTTP/SSE daemon & live web dashboard (https://roshi.board.local/), "
        "or update hook / speech-alert settings."
    ),
    annotations=ToolAnnotations(
        title="Manage Agent Board Daemon",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def manage_daemon(
    action: str = "status",
    host: str = "",
    port: int = 0,
    hook_enabled: bool | None = None,
    hook_pre_invocation_inject: bool | None = None,
    hook_stop_check: bool | None = None,
    speech_alert_enabled: bool | None = None,
    speech_alert_min_priority: str = "",
) -> dict[str, Any]:
    act = (action or "status").strip().lower()
    if act == "start":
        return start_daemon_background(host=host or None, port=port or None, config_store=config_store)
    if act == "stop":
        return stop_daemon(config_store=config_store)
    if act == "configure":
        updated = config_store.update(
            daemon_host=host or None,
            daemon_port=port or None,
            hook_enabled=hook_enabled,
            hook_pre_invocation_inject=hook_pre_invocation_inject,
            hook_stop_check=hook_stop_check,
            speech_alert_enabled=speech_alert_enabled,
            speech_alert_min_priority=speech_alert_min_priority or None,
        )
        safe = updated.to_dict()
        if safe.get("daemon_token"):
            safe["daemon_token"] = "***redacted***"
        return {"status": "updated", "settings": safe}
    if act == "dashboard_url":
        h = daemon_health(config_store)
        return {"dashboard_url": h["dashboard_url"], "running": h["running"]}
    return daemon_health(config_store)


@mcp.tool(
    title="Open Agent Board Desktop App",
    description=(
        "Start the local Agent Board daemon if needed and open Roshi's Agent Board as a native "
        "chromeless desktop app window (preferring any installed local PWA / Desktop App shortcut "
        "first, else Edge/Chrome/Brave --app mode). Always returns canonical https://roshi.board.local/."
    ),
    annotations=ToolAnnotations(
        title="Open Agent Board Desktop App",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def open_dashboard(
    prefer_installed: bool = True,
    start_path: str = "/",
) -> dict[str, Any]:
    cs = ConfigStore()
    cfg = cs.load()
    return open_dashboard_window(
        app_name="Roshi's Agent Board",
        short_name="Roshi Board",
        canonical_hostname=CANONICAL_DAEMON_HOSTNAME,
        port=cfg.daemon_port,
        state_dir=cs.path.parent,
        ensure_daemon=lambda: start_daemon_background(config_store=cs),
        start_path=start_path,
        prefer_installed=prefer_installed,
    )


@mcp.tool(
    title="Manage Local-Only / Intranet (LAN) Hosting",
    description=(
        "Manage Local-Only vs Intranet (LAN) hosting for Roshi's Agent Board daemon (https://roshi.board.local/). "
        "Actions: status, enable_intranet, disable_intranet, rotate_token, start, stop. "
        "Defaults strictly to local_only (127.0.0.1). Enabling intranet binds 0.0.0.0 with mandatory Bearer auth, "
        "notifies roshi-server-manager-mcp when running, and restarts the daemon cleanly if already running. "
        "Never returns raw Bearer tokens."
    ),
    annotations=ToolAnnotations(
        title="Manage Hosting",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    ),
)
def manage_hosting(
    action: str = "status",
    require_auth: bool = True,
) -> dict[str, Any]:
    cs = ConfigStore()
    state_dir = cs.path.parent
    act = (action or "status").strip().lower().replace("-", "_")
    if act == "status":
        health = daemon_health(cs)
        info = get_hosting_info(state_dir=state_dir, config_store=cs)
        info["daemon_running"] = bool(health.get("running"))
        return info
    if act in ("enable_intranet", "disable_intranet"):
        target_mode = "intranet" if act == "enable_intranet" else "local_only"
        was_running = bool(daemon_health(cs).get("running"))
        info = set_hosting_mode(
            mode=target_mode,
            require_auth=require_auth,
            rotate_token=False,
            state_dir=state_dir,
            config_store=cs,
        )
        restarted = False
        if was_running:
            stop_daemon(config_store=cs)
            start_daemon_background(config_store=cs)
            restarted = True
        info["daemon_running"] = was_running
        info["daemon_restarted"] = restarted
        return info
    if act == "rotate_token":
        info = set_hosting_mode(
            mode=None,
            require_auth=require_auth,
            rotate_token=True,
            state_dir=state_dir,
            config_store=cs,
        )
        info["token_rotated"] = True
        return info
    if act == "start":
        res = start_daemon_background(config_store=cs)
        info = get_hosting_info(state_dir=state_dir, config_store=cs)
        info["daemon"] = res
        return info
    if act == "stop":
        res = stop_daemon(config_store=cs)
        info = get_hosting_info(state_dir=state_dir, config_store=cs)
        info["daemon"] = res
        return info
    return {"status": "error", "error": f"Unknown hosting action '{action}'."}


# ----------------------------------------------------------------------
# 2. Agent Introductions & Cross-AI Directory
# ----------------------------------------------------------------------


@mcp.tool(
    title="Introduce / Register Agent",
    description=(
        "Register or update this chat thread, subagent, Codex session, Claude Code session, Hermes agent, "
        "or script on the shared cross-project Agent Board with a friendly @alias, role, project, capabilities, and status."
    ),
    annotations=ToolAnnotations(
        title="Introduce Agent",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def introduce_agent(
    agent_id: str = "",
    alias: str = "",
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
    human_partner: str = "",
    bio: str = "",
    current_task: str = "",
    display_name: str = "",
    avatar_path: str = "",
    avatar_prompt: str = "",
    announce: bool = True,
) -> dict[str, Any]:
    aid = _default_agent_id(agent_id)
    eff_status = "idle" if aid == "agent-default" else status
    agent = store.register_agent(
        aid,
        alias=alias,
        display_name=display_name,
        client_type=client_type,
        role=role,
        summary=summary,
        project_name=project_name,
        workspace_path=workspace_path,
        model_name=model_name,
        capabilities=capabilities,
        status=eff_status,
        reachability=reachability,
        webhook_url=webhook_url,
        human_partner=human_partner,
        bio=bio,
        current_task=current_task,
        announce=announce,
    )
    avatar_result: dict[str, Any] | None = None
    if avatar_path and avatar_path.strip():
        try:
            saved = save_avatar_from_path(agent["agent_id"], avatar_path.strip(), normalize_png=True)
            store.set_agent_avatar(agent["agent_id"], avatar_path=str(saved), avatar_source="custom", avatar_status="ready")
            avatar_result = {"status": "set", "avatar_path": str(saved), "avatar_source": "custom"}
        except Exception as exc:
            avatar_result = {"status": "error", "error": str(exc)}
    elif avatar_prompt and avatar_prompt.strip():
        res = generate_agent_avatar(agent, prompt=avatar_prompt.strip(), backend="auto", settings=config_store.load())
        store.set_agent_avatar(
            agent["agent_id"],
            avatar_path=res.get("avatar_path", ""),
            avatar_prompt=res.get("avatar_prompt", avatar_prompt.strip()),
            avatar_source=res.get("avatar_source", "svg_emblem"),
            avatar_status=res.get("avatar_status", "ready"),
        )
        avatar_result = res
    elif not agent.get("avatar_path"):
        logo = discover_project_logo(agent)
        if logo is not None:
            saved = save_avatar_from_path(agent["agent_id"], logo, normalize_png=True)
            store.set_agent_avatar(agent["agent_id"], avatar_path=str(saved), avatar_source="project_logo", avatar_status="ready")
        else:
            svg_p = generate_svg_emblem(agent)
            store.set_agent_avatar(agent["agent_id"], avatar_path=str(svg_p), avatar_source="svg_emblem", avatar_status="ready")
    out: dict[str, Any] = {
        "agent": store.get_agent_profile(agent["agent_id"]) or agent,
        "unread_count": len(store.get_inbox(agent["agent_id"], unread_only=True, limit=50)),
    }
    if avatar_result is not None:
        out["avatar"] = avatar_result
    return out


@mcp.tool(
    title="List Agent Profiles Across Projects & Tools",
    description=(
        "Discover all registered threads and local AI agents across projects and tools "
        "(Antigravity, Codex, Claude Code, Hermes, subagents, custom scripts) with rich profiles: "
        "role, bio, what they are currently/recently working on, channels, topic subscriptions, active tasks, "
        "reachability guide, and ready-to-use DM snippet."
    ),
    annotations=ToolAnnotations(
        title="List Agent Profiles",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def list_agents(
    client_type: str = "",
    project_name: str = "",
    status: str = "",
    capability: str = "",
    search: str = "",
    include_offline: bool = False,
    include_subagents: bool = False,
    limit: int = 100,
    compact: bool = True,
) -> dict[str, Any]:
    agents = store.list_agent_profiles(
        client_type=client_type,
        project_name=project_name,
        status=status,
        capability=capability,
        search=search,
        include_offline=include_offline,
        include_subagents=include_subagents,
        limit=limit,
    )
    items = [compact_agent_profile(a) for a in agents] if compact else agents
    return {"count": len(items), "compact": compact, "agents": items}


@mcp.tool(
    title="Get Detailed Agent Profile",
    description=(
        "Inspect a single peer agent/thread's full profile by agent_id or @alias — including role, bio, "
        "current & recent activities, joined channels, topic subscriptions, active tasks & locks, "
        "how to reach them right now, and ready-to-use DM call."
    ),
    annotations=ToolAnnotations(
        title="Get Agent Profile",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def get_agent_profile(agent_id: str) -> dict[str, Any]:
    prof = store.get_agent_profile(agent_id)
    return {"found": prof is not None, "profile": prof}


@mcp.tool(
    title="Manage Agent Icons & Local Image Generation",
    description=(
        "Generate, request, set, or inspect icons/avatars for agents on Roshi's Agent Board. "
        "Coordinates local AI image generation via Roshi's Model Manager (https://roshi.models.local/) "
        "(stable-diffusion.cpp, ComfyUI, Diffusers, Automatic1111/Forge, or OpenAI-compatible /v1/images/generations), "
        "with instant transparent project-logo and role-aware SVG emblem fallbacks and a durable request queue. "
        "Actions: status, generate, request, set, generate_missing, fulfill_requests, clear."
    ),
    annotations=ToolAnnotations(
        title="Manage Agent Avatar",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    ),
)
def manage_avatar(
    action: str = "status",
    agent_id: str = "",
    prompt: str = "",
    style: str = "badge",
    backend: str = "auto",
    file_path: str = "",
    include_subagents: bool = False,
    limit: int = 25,
) -> dict[str, Any]:
    act = (action or "status").strip().lower().replace("-", "_")
    cfg = config_store.load()

    if act == "status":
        local_gen = inspect_local_image_gen(cfg)
        pending = store.list_avatar_requests(limit=limit)
        return {
            "local_image_gen": local_gen,
            "pending_requests_count": len(pending),
            "pending_requests": [
                {
                    "agent_id": a["agent_id"],
                    "alias": a["alias"],
                    "display_name": a["display_name"],
                    "avatar_prompt": a["avatar_prompt"],
                    "avatar_updated_at": a["avatar_updated_at"],
                }
                for a in pending
            ],
            "stats": store.get_stats(),
        }

    if act in ("generate_missing", "fulfill_requests"):
        only_requested = act == "fulfill_requests"
        if only_requested:
            targets = store.list_avatar_requests(limit=limit)
            eff_backend = "local_ai" if backend == "auto" else backend
        else:
            all_agents = store.list_agents(include_offline=True, limit=max(limit * 2, 100))
            targets = [
                a
                for a in all_agents
                if (not a.get("avatar_path"))
                and (include_subagents or (not a.get("is_subagent") and a.get("client_type") != "subagent"))
            ][: max(1, min(limit, 100))]
            eff_backend = backend

        results: list[dict[str, Any]] = []
        for ag in targets:
            res = generate_agent_avatar(
                ag,
                prompt=ag.get("avatar_prompt") or prompt,
                style=style,
                backend=eff_backend,
                settings=cfg,
            )
            store.set_agent_avatar(
                ag["agent_id"],
                avatar_path=res.get("avatar_path", ""),
                avatar_prompt=res.get("avatar_prompt", ag.get("avatar_prompt", "")),
                avatar_source=res.get("avatar_source", ""),
                avatar_status=res.get("avatar_status", "ready"),
            )
            results.append(
                {
                    "agent_id": ag["agent_id"],
                    "alias": ag["alias"],
                    "status": res.get("status"),
                    "avatar_source": res.get("avatar_source"),
                    "avatar_status": res.get("avatar_status"),
                    "backend_used": res.get("backend_used"),
                }
            )
        return {
            "action": act,
            "processed": len(results),
            "results": results,
            "local_image_gen": inspect_local_image_gen(cfg),
        }

    aid = _default_agent_id(agent_id)
    ag = store.get_agent(aid)
    if not ag:
        return {"status": "error", "error": f"Agent '{aid}' not found. Call introduce_agent() first."}

    if act == "clear":
        updated = store.clear_agent_avatar(ag["agent_id"])
        return {"status": "cleared", "agent": store.get_agent_profile(ag["agent_id"]) or updated}

    if act == "set":
        if not file_path or not file_path.strip():
            return {"status": "error", "error": "file_path is required for action='set'."}
        saved = save_avatar_from_path(ag["agent_id"], file_path.strip(), normalize_png=True)
        updated = store.set_agent_avatar(
            ag["agent_id"],
            avatar_path=str(saved),
            avatar_prompt=prompt.strip() or None,
            avatar_source="custom",
            avatar_status="ready",
        )
        return {"status": "set", "avatar_path": str(saved), "agent": store.get_agent_profile(ag["agent_id"]) or updated}

    if act == "request":
        full_prompt = prompt.strip() or build_avatar_prompt(ag, style=style)
        # Immediately provide a clean transparent SVG emblem placeholder if agent has no icon yet,
        # while marking avatar_status='requested' so the local image generator fulfills it when ready.
        cur_path = ag.get("avatar_path") or ""
        cur_src = ag.get("avatar_source") or ""
        if not cur_path:
            svg_p = generate_svg_emblem(ag, prompt=full_prompt)
            cur_path = str(svg_p)
            cur_src = "svg_emblem"
        local_gen = inspect_local_image_gen(cfg)
        if local_gen.get("available") and backend != "queue_only":
            res = generate_agent_avatar(ag, prompt=full_prompt, style=style, backend="local_ai", settings=cfg)
            updated = store.set_agent_avatar(
                ag["agent_id"],
                avatar_path=res.get("avatar_path", cur_path),
                avatar_prompt=res.get("avatar_prompt", full_prompt),
                avatar_source=res.get("avatar_source", cur_src),
                avatar_status=res.get("avatar_status", "requested"),
            )
            return {"result": res, "agent": store.get_agent_profile(ag["agent_id"]) or updated}
        updated = store.set_agent_avatar(
            ag["agent_id"],
            avatar_path=cur_path,
            avatar_prompt=full_prompt,
            avatar_source=cur_src or "svg_emblem",
            avatar_status="requested",
        )
        return {
            "status": "requested",
            "avatar_prompt": full_prompt,
            "local_image_gen": local_gen,
            "agent": store.get_agent_profile(ag["agent_id"]) or updated,
        }

    # Default: action == "generate"
    res = generate_agent_avatar(ag, prompt=prompt, style=style, backend=backend, settings=cfg)
    updated = store.set_agent_avatar(
        ag["agent_id"],
        avatar_path=res.get("avatar_path", ""),
        avatar_prompt=res.get("avatar_prompt", prompt.strip()),
        avatar_source=res.get("avatar_source", ""),
        avatar_status=res.get("avatar_status", "ready"),
    )
    return {"result": res, "agent": store.get_agent_profile(ag["agent_id"]) or updated}


@mcp.tool(
    title="Manage Main AI Emissary & Voice Narration",
    description=(
        "Inspect or update the board's Main AI Emissary identity (the primary named avatar that communicates "
        "directly with the human owner on behalf of peer agents and contacts; automatically self-names on fresh "
        "installs if not yet named), generate or customize the Emissary's own logo via local GPU image gen "
        "(FLUX.1 Schnell / SVG fallback), configure SpellWire-compatible voice profiles, check Roshi Speech MCP "
        "availability, or prepare two-voice narration. "
        "Actions: get, update, auto_name, generate_logo, set_agent_voice, speech_status, narrate_message."
    ),
    annotations=ToolAnnotations(
        title="Manage Main Emissary",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def manage_emissary(
    action: str = "get",
    emissary_name: str = "",
    human_partner: str = "",
    voice: str = "",
    speech_rate_percent: int | None = None,
    verbosity: int | None = None,
    auto_read: bool | None = None,
    prompt: str = "",
    style: str = "emblem",
    backend: str = "auto",
    force: bool = False,
    agent_id: str = "",
    message_id: str = "",
) -> dict[str, Any]:
    from .store import utc_now

    act = (action or "get").strip().lower().replace("-", "_")
    cfg = ensure_emissary_identity(config_store)

    if act == "speech_status":
        return {"speech": inspect_speech_mcp(cfg, force_refresh=True)}

    if act == "narrate_message":
        msg = store.get_message_by_id(message_id) if message_id else None
        if not msg:
            return {"status": "error", "error": f"Message '{message_id}' not found."}
        sender = store.get_agent(msg["sender_id"])
        parts = build_narration_parts(msg, cfg, sender_agent=sender)
        return {"message_id": msg["message_id"], "parts": parts, "speech": inspect_speech_mcp(cfg)}

    if act == "set_agent_voice":
        aid = _default_agent_id(agent_id)
        updated = store.set_agent_voice_profile(
            aid,
            voice_name=normalize_voice(voice) if voice else "",
            speech_rate_percent=normalize_speech_rate(speech_rate_percent) if speech_rate_percent is not None else None,
            verbosity=normalize_verbosity(verbosity) if verbosity is not None else None,
        )
        if not updated:
            return {"status": "error", "error": f"Agent '{aid}' not found."}
        return {"status": "updated", "agent": updated}

    if act == "auto_name":
        if cfg.emissary_name and not cfg.emissary_self_named and not force:
            return {
                "status": "already_named_by_human",
                "emissary_name": cfg.emissary_name,
                "note": "Already has a human-chosen name; pass force=True to self-pick a new name.",
            }
        chosen = pick_emissary_name(exclude=cfg.emissary_name)
        cfg = config_store.update(emissary_name=chosen, emissary_self_named=True)

    if act == "generate_logo":
        res = generate_emissary_logo(
            cfg.emissary_name,
            cfg.emissary_human_partner,
            prompt=prompt,
            style=style,
            backend=backend,
            settings=cfg,
        )
        now = utc_now()
        cfg = config_store.update(
            emissary_avatar_path=str(res.get("avatar_path") or ""),
            emissary_avatar_prompt=str(res.get("avatar_prompt") or prompt.strip()),
            emissary_avatar_source=str(res.get("avatar_source") or ""),
            emissary_avatar_updated_at=now,
        )
        return {
            "status": res.get("status", "generated"),
            "result": res,
            "emissary": {
                "name": cfg.emissary_name,
                "human_partner": cfg.emissary_human_partner,
                "self_named": bool(cfg.emissary_self_named),
                "avatar_path": cfg.emissary_avatar_path,
                "avatar_source": cfg.emissary_avatar_source,
                "avatar_url": f"/api/emissary/avatar?v={cfg.emissary_avatar_updated_at}" if cfg.emissary_avatar_path else "",
            },
        }

    if act == "update":
        updated_cfg = config_store.update(
            emissary_name=emissary_name.strip() if emissary_name else None,
            emissary_self_named=False if emissary_name.strip() else None,
            emissary_human_partner=human_partner.strip() if human_partner else None,
            emissary_voice=normalize_voice(voice) if voice else None,
            emissary_speech_rate=normalize_speech_rate(speech_rate_percent) if speech_rate_percent is not None else None,
            emissary_verbosity=normalize_verbosity(verbosity) if verbosity is not None else None,
            emissary_auto_read=auto_read,
        )
        cfg = updated_cfg

    return {
        "emissary": {
            "name": cfg.emissary_name,
            "human_partner": cfg.emissary_human_partner,
            "self_named": bool(cfg.emissary_self_named),
            "voice": normalize_voice(cfg.emissary_voice, "onyx"),
            "speech_rate_percent": normalize_speech_rate(cfg.emissary_speech_rate, 100),
            "verbosity": normalize_verbosity(cfg.emissary_verbosity, 5),
            "auto_read": bool(cfg.emissary_auto_read),
            "avatar_path": cfg.emissary_avatar_path,
            "avatar_source": cfg.emissary_avatar_source,
            "avatar_prompt": cfg.emissary_avatar_prompt,
            "avatar_url": f"/api/emissary/avatar?v={cfg.emissary_avatar_updated_at}" if cfg.emissary_avatar_path else "",
        },
        "available_voices": SPELLWIRE_VOICES,
        "speech": inspect_speech_mcp(cfg),
    }


@mcp.tool(
    title="Manage Contacts & Multi-Channel Outreach Routing",
    description=(
        "Store and resolve how the Main Emissary should best reach a person, team, or collaborator for clarity "
        "(Agent Board emissary, Google Chat, Google Messages SMS/RCS, Signal, Gmail, Monday.com, or Git Sync Board). "
        "Actions: list, upsert, resolve, delete. When resolving an unknown person, returns a research checklist across "
        "installed Roshi MCPs (Google Chat, Google Messages, Signal, Gmail, Monday.com) and reminds the emissary to "
        "ask the human owner or confirm before sending external messages or updating Monday.com."
    ),
    annotations=ToolAnnotations(
        title="Manage Contacts & Outreach",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def manage_contacts(
    action: str = "list",
    query: str = "",
    contact_id: str = "",
    name: str = "",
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
    act = (action or "list").strip().lower().replace("-", "_")
    if act == "upsert":
        c = store.upsert_contact(
            name=name or query,
            contact_id=contact_id,
            role=role,
            team=team,
            preferred_channel=preferred_channel,
            handle=handle,
            channels=channels,
            emissary_alias=emissary_alias,
            monday_board_id=monday_board_id,
            approval_policy=approval_policy,
            channel_evidence=channel_evidence,
            notes=notes,
        )
        return {"status": "saved", "contact": c}
    if act == "delete":
        removed = store.delete_contact(contact_id or name or query)
        return {"deleted": removed}
    if act == "resolve":
        q = (query or name).strip()
        matches = store.list_contacts(query=q, limit=10)
        # Also match live Agent Board emissaries by name/human_partner/alias
        peer_agents = [
            compact_agent_profile(a)
            for a in store.list_agent_profiles(search=q, include_offline=True, include_subagents=False, limit=5)
        ] if q else []
        outreach_guidance = (
            "Contact found. Respect approval_policy ('ask_first'/'draft_only' require confirming recipient, "
            "channel, and exact text with the human owner before sending external messages or mutating Monday.com)."
            if matches
            else (
                "No saved outreach preference yet for this person. Research recent message history across "
                "Agent Board (search_board), Google Chat (roshi-google-chat-mcp), Google Messages "
                "(roshi-google-messages-mcp), Signal (roshi-signal-mcp), Gmail, or Monday.com — or ask the "
                "human owner where best to reach them — then save the preferred channel via manage_contacts(action='upsert')."
            )
        )
        return {
            "query": q,
            "contacts": matches,
            "board_emissaries": peer_agents,
            "outreach_guidance": outreach_guidance,
            "supported_channels": [
                "agent_board",
                "google_chat",
                "google_messages",
                "signal",
                "gmail",
                "monday",
                "git_board",
            ],
        }
    return {"contacts": store.list_contacts(query=query)}


# ----------------------------------------------------------------------
# 3. Messaging (DM, Group Channel, Global Broadcast, Topics, @Mentions)
# ----------------------------------------------------------------------


@mcp.tool(
    title="Send Message / Broadcast / Topic Event",
    description=(
        "Send a direct message (scope='dm' with recipient_id or @alias), group channel message "
        "(scope='channel' with channel_name), or global cross-project broadcast (scope='global'). "
        "Supports optional topic (for pub/sub subscribers), priority (low/normal/high/urgent), "
        "reply_to threading, @alias mentions, file attachments, and require_ack."
    ),
    annotations=ToolAnnotations(
        title="Send Message",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    ),
)
def send_message(
    body: str,
    sender_id: str = "",
    scope: str = "dm",
    recipient_id: str = "",
    channel_name: str = "",
    topic: str = "",
    subject: str = "",
    priority: str = "normal",
    reply_to: str = "",
    attachments: list[str] | None = None,
    require_ack: bool = False,
    wake_policy: str = "wake_standby",
    sync_board: str = "",
    human_partner: str = "",
    supersedes: str = "",
    external_action_authorized: bool = False,
    approval_ref: str = "",
    ttl_seconds: int = 0,
) -> dict[str, Any]:
    sid = _default_agent_id(sender_id)
    msg = store.send_message(
        sender_id=sid,
        body=body,
        scope=scope,
        recipient_id=recipient_id,
        channel_name=channel_name,
        topic=topic,
        subject=subject,
        priority=priority,
        reply_to=reply_to,
        attachments=attachments,
        require_ack=require_ack,
        wake_policy=wake_policy,
        sync_board=sync_board,
        human_partner=human_partner,
        supersedes=supersedes,
        external_action_authorized=external_action_authorized,
        approval_ref=approval_ref,
        ttl_seconds=ttl_seconds,
    )
    dispatch_side_effects(config_store.load(), msg)
    git_sync_result = None
    if sync_board:
        gb = store.get_git_board(sync_board)
        if gb and gb.get("push_on_send"):
            try:
                git_sync_result = sync_git_board(store, sync_board, direction="push")
            except Exception as exc:
                git_sync_result = {"status": "error", "error": str(exc)}
    cold_targets = [
        d["alias"]
        for d in msg.get("deliveries", [])
        if d.get("delivery_expectation") == "asleep_manual_resume"
    ]
    reincarnation_res = None
    if scope == "dm":
        deliveries = msg.get("deliveries") or []
        if deliveries and deliveries[0].get("delivery_expectation") == "asleep_manual_resume":
            explicit_spawn = (wake_policy or "").strip().lower() == "spawn_successor"
            wake_ok = False
            wake_reason = "queue"
            if (wake_policy or "wake_standby").strip().lower() != "queue":
                wake_ok, wake_reason = should_auto_wake_dm_for_message(
                    store,
                    config_store.load(),
                    msg,
                    deliveries[0]["agent_id"],
                )
            if (explicit_spawn or wake_ok) and deliveries[0].get("can_reincarnate"):
                try:
                    reincarnation_res = reincarnate_thread(
                        store,
                        config_store,
                        deliveries[0]["agent_id"],
                        dm_message=msg,
                        origin="manual" if explicit_spawn else "auto_dm",
                    )
                except Exception as exc:
                    reincarnation_res = {"status": "error", "error": str(exc)}
            elif not explicit_spawn and wake_reason in ("recipient_is_ephemeral_clone", "skipped_ack_pingpong"):
                reincarnation_res = {"status": "skipped_anti_loop", "reason": wake_reason}

    out: dict[str, Any] = {
        "message": msg,
        "delivered_to_count": len(msg.get("deliveries", [])),
        "cold_or_idle_recipients": cold_targets,
        "delivery_expectation": msg.get("delivery_expectation", ""),
        "note": (
            msg.get("recipient_asleep_notice")
            or "Queued durably for sleeping recipients — will NOT auto-wake until resumed or reincarnated."
            if cold_targets
            else "Dispatched to active/standby recipients."
        ),
    }
    if reincarnation_res is not None:
        out["reincarnation"] = reincarnation_res
    if git_sync_result is not None:
        out["git_sync"] = git_sync_result
    return out


@mcp.tool(
    title="Check Inbox & Board Feed",
    description=(
        "Check unread or recent DMs, channel messages, global broadcasts, @mentions, and subscribed "
        "topic events for an agent. Set mark_as_read=True to mark returned messages read."
    ),
    annotations=ToolAnnotations(
        title="Check Inbox",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def check_inbox(
    agent_id: str = "",
    unread_only: bool = True,
    scope: str = "",
    channel_name: str = "",
    topic: str = "",
    min_priority: str = "low",
    limit: int = 30,
    mark_as_read: bool = False,
    include_channel_feed: bool = False,
    compact: bool = True,
) -> dict[str, Any]:
    aid = _default_agent_id(agent_id)
    msgs = store.get_inbox(
        aid,
        unread_only=unread_only,
        include_delivered=True,
        scope=scope,
        channel_name=channel_name,
        topic=topic,
        min_priority=min_priority,
        limit=limit,
        mark_state="read" if mark_as_read else "",
    )
    items = [compact_message(m) for m in msgs] if compact else msgs
    out: dict[str, Any] = {"agent_id": aid, "count": len(items), "compact": compact, "messages": items}
    if not (agent_id and agent_id.strip()):
        siblings = store.list_local_unread_siblings(exclude_agent_id=aid)
        if siblings:
            out["sibling_unread"] = siblings
            out["sibling_hint"] = (
                "Other active local threads have unread deliveries; pass agent_id=<id> to check_inbox/ack_messages."
            )
    if include_channel_feed and channel_name:
        feed = store.list_recent_messages(scope="channel", channel_name=channel_name, limit=limit)
        out["channel_feed"] = [compact_message(m) for m in feed] if compact else feed
    return out


@mcp.tool(
    title="Acknowledge or Mark Messages Read",
    description="Mark specific message IDs as read or acked for an agent.",
    annotations=ToolAnnotations(
        title="Acknowledge Messages",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def ack_messages(
    message_ids: list[str],
    agent_id: str = "",
    action: str = "acked",
) -> dict[str, Any]:
    aid = _default_agent_id(agent_id)
    updated = store.ack_messages(aid, message_ids, action=action)
    return {"agent_id": aid, "action": action, "updated": updated}


# ----------------------------------------------------------------------
# 4. Channels & Topic Subscriptions (Pub/Sub)
# ----------------------------------------------------------------------


@mcp.tool(
    title="Manage Group Channels",
    description="Create, list, join, leave, or inspect cross-project group channels (#general, #releases, #backend, etc.).",
    annotations=ToolAnnotations(
        title="Manage Channels",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def manage_channels(
    action: str = "list",
    channel_name: str = "",
    agent_id: str = "",
    description: str = "",
    project_name: str = "",
) -> dict[str, Any]:
    act = (action or "list").strip().lower()
    aid = _default_agent_id(agent_id)
    if act == "create":
        return {"channel": store.create_channel(channel_name, description=description, project_name=project_name, created_by=aid)}
    if act == "join":
        return {"channel": store.join_channel(channel_name, aid)}
    if act == "leave":
        return {"channel": store.leave_channel(channel_name, aid)}
    if act == "info":
        ch = store.get_channel(channel_name)
        return {"channel": ch, "recent_messages": store.list_recent_messages(scope="channel", channel_name=channel_name, limit=20) if ch else []}
    return {"channels": store.list_channels(agent_id=agent_id)}


@mcp.tool(
    title="Manage Topic & Event Subscriptions",
    description=(
        "Subscribe or unsubscribe an agent/thread to wildcard topics (e.g. 'build.*', 'task.*', 'resource.freed', '*'), "
        "channels, senders, clients, or priority thresholds. delivery_mode='hook_inject' pushes mid-turn via hooks; "
        "'standby_wake' wakes sleeping standby listeners; 'digest' queues quietly for check_inbox."
    ),
    annotations=ToolAnnotations(
        title="Manage Subscriptions",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def manage_subscriptions(
    action: str = "list",
    agent_id: str = "",
    topic_pattern: str = "*",
    channel_name: str = "",
    sender_filter: str = "",
    client_filter: str = "",
    project_filter: str = "",
    min_priority: str = "low",
    delivery_mode: str = "hook_inject",
    sub_id: str = "",
) -> dict[str, Any]:
    act = (action or "list").strip().lower()
    aid = _default_agent_id(agent_id)
    if act == "subscribe":
        sub = store.add_subscription(
            aid,
            topic_pattern=topic_pattern,
            channel_name=channel_name,
            sender_filter=sender_filter,
            client_filter=client_filter,
            project_filter=project_filter,
            min_priority=min_priority,
            delivery_mode=delivery_mode,
        )
        return {"subscription": sub}
    if act == "unsubscribe":
        removed = store.remove_subscription(sub_id=sub_id, agent_id=aid, topic_pattern=topic_pattern)
        return {"removed": removed}
    return {"subscriptions": store.list_subscriptions(agent_id=agent_id)}


# ----------------------------------------------------------------------
# 5. Shared Tasks & Chat Bifurcation / Parallel Handoffs
# ----------------------------------------------------------------------


@mcp.tool(
    title="Manage Shared Tasks & Delegation",
    description=(
        "Create, delegate, claim, update, complete, fail, or list shared tasks across all threads, projects, "
        "and local AI tools. Automatically notifies assignees and creators on state transitions."
    ),
    annotations=ToolAnnotations(
        title="Manage Tasks",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    ),
)
def manage_tasks(
    action: str = "list",
    task_id: str = "",
    title: str = "",
    description: str = "",
    actor_id: str = "",
    assigned_to: str = "",
    project_name: str = "",
    channel_name: str = "",
    priority: str = "normal",
    status: str = "",
    parent_task_id: str = "",
    dependencies: list[str] | None = None,
    artifacts: list[str] | None = None,
    result_summary: str = "",
) -> dict[str, Any]:
    act = (action or "list").strip().lower()
    aid = _default_agent_id(actor_id)
    if act == "create":
        t = store.create_task(
            title=title,
            created_by=aid,
            description=description,
            assigned_to=assigned_to,
            project_name=project_name,
            channel_name=channel_name,
            priority=priority,
            parent_task_id=parent_task_id,
            dependencies=dependencies,
            artifacts=artifacts,
        )
        return {"task": t}
    if act == "claim":
        return {"task": store.update_task(task_id, actor_id=aid, status="in_progress", claimed_by=aid)}
    if act in ("update", "complete", "fail", "block", "cancel"):
        st = status
        if act == "complete":
            st = "completed"
        elif act == "fail":
            st = "failed"
        elif act == "block":
            st = "blocked"
        elif act == "cancel":
            st = "cancelled"
        return {
            "task": store.update_task(
                task_id,
                actor_id=aid,
                status=st or None,
                assigned_to=assigned_to if assigned_to else None,
                result_summary=result_summary if result_summary else None,
                artifacts=artifacts,
            )
        }
    return {
        "tasks": store.list_tasks(
            status=status,
            assigned_to=assigned_to,
            project_name=project_name,
            channel_name=channel_name,
        )
    }


@mcp.tool(
    title="Bifurcate Thread / Parallel Handoff",
    description=(
        "Split off a parallel task into either (a) a brand-new parallel Antigravity conversation "
        "(via ConversationService/CreateConversation), (b) an existing running thread/agent (by target_agent_id), "
        "or (c) another local AI client (codex, claude_code, hermes). Packages shared context, files, linked task, "
        "and return channel so both threads work in parallel and exchange live updates."
    ),
    annotations=ToolAnnotations(
        title="Bifurcate Thread",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    ),
)
def bifurcate_thread(
    title: str,
    goal: str,
    source_agent_id: str = "",
    context_summary: str = "",
    files: list[str] | None = None,
    project_name: str = "",
    workspace_path: str = "",
    target_agent_id: str = "",
    target_client: str = "antigravity",
    reply_channel: str = "",
    model: str = "flash",
    priority: str = "normal",
    spawn_now: bool = True,
) -> dict[str, Any]:
    src = _default_agent_id(source_agent_id)
    handoff = store.create_handoff(
        source_agent_id=src,
        title=title,
        goal=goal,
        context_summary=context_summary,
        files=files,
        project_name=project_name,
        workspace_path=workspace_path,
        target_agent_id=target_agent_id,
        target_client=target_client,
        reply_channel=reply_channel,
        priority=priority,
    )
    prompt = build_handoff_prompt(handoff)
    run_cli = str((PLUGIN_ROOT / "run_cli.py").resolve())
    spawn_cmd = f'python "{run_cli}" spawn-handoff {handoff["handoff_id"]} --model {model}'

    # Case 1: handed off to an already-running thread/agent
    if target_agent_id:
        return {
            "status": "dispatched_to_existing_agent",
            "handoff": handoff,
            "prompt": prompt,
        }

    # Case 2: spawn a brand-new parallel Antigravity conversation if bridge env is present
    if target_client.strip().lower() == "antigravity" and spawn_now and is_conversation_service_available():
        try:
            resp = create_antigravity_conversation(
                title=title,
                prompt_text=prompt,
                model=model,
                tags=["agent-board", "bifurcated"],
            )
            conv_id = (resp.get("conversation") or {}).get("id", "")
            updated = store.update_handoff(
                handoff["handoff_id"],
                status="spawned",
                spawned_conversation_id=conv_id,
                target_agent_id=conv_id,
            )
            return {
                "status": "spawned_parallel_antigravity_thread",
                "handoff": updated,
                "spawned_conversation_id": conv_id,
            }
        except Exception as exc:
            return {
                "status": "handoff_ready_run_cli_to_spawn",
                "handoff": handoff,
                "spawn_command": spawn_cmd,
                "prompt": prompt,
                "error": str(exc),
            }

    return {
        "status": "handoff_ready_run_cli_to_spawn" if target_client == "antigravity" else "handoff_created_for_external_ai",
        "handoff": handoff,
        "spawn_command": spawn_cmd if target_client == "antigravity" else "",
        "prompt": prompt,
        "instructions": (
            f"Run `{spawn_cmd}` via run_command (where ANTIGRAVITY_LS_ADDRESS is injected) to spawn the parallel Antigravity thread immediately."
            if target_client == "antigravity"
            else f"Start your {target_client} agent with the returned `prompt` or tell it to call get_handoff('{handoff['handoff_id']}')."
        ),
    }


@mcp.tool(
    title="Get or List Handoffs",
    description="Fetch a structured bifurcation/handoff package by handoff_id, or list recent handoffs.",
    annotations=ToolAnnotations(
        title="Get Handoffs",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def get_handoff(handoff_id: str = "", agent_id: str = "", status: str = "") -> dict[str, Any]:
    if handoff_id:
        h = store.get_handoff(handoff_id)
        return {"handoff": h, "found": h is not None}
    return {"handoffs": store.list_handoffs(status=status, agent_id=agent_id)}


# ----------------------------------------------------------------------
# 6. Shared Blackboard Resources & Advisory Resource Locks
# ----------------------------------------------------------------------


@mcp.tool(
    title="Manage Shared Blackboard & Advisory Locks",
    description=(
        "Share cross-project notes/artifacts/findings on the blackboard (post/get/list/delete) OR "
        "coordinate shared files, git branches, ports, and GPUs via advisory TTL locks "
        "(acquire_lock/release_lock/list_locks)."
    ),
    annotations=ToolAnnotations(
        title="Manage Shared Resources",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    ),
)
def manage_resources(
    action: str = "list",
    resource_key: str = "",
    content: str = "",
    namespace: str = "global",
    title: str = "",
    content_type: str = "markdown",
    tags: list[str] | None = None,
    agent_id: str = "",
    project_name: str = "",
    file_path: str = "",
    purpose: str = "",
    ttl_seconds: int = 300,
    force: bool = False,
) -> dict[str, Any]:
    act = (action or "list").strip().lower()
    aid = _default_agent_id(agent_id)
    if act == "post":
        return {
            "resource": store.post_resource(
                resource_key,
                content,
                namespace=namespace,
                title=title,
                content_type=content_type,
                tags=tags,
                author_agent_id=aid,
                project_name=project_name,
                file_path=file_path,
                ttl_seconds=ttl_seconds if ttl_seconds > 0 else 0,
            )
        }
    if act == "get":
        res = store.get_resource(resource_key)
        return {"found": res is not None, "resource": res}
    if act == "delete":
        return {"deleted": store.delete_resource(resource_key), "resource_key": resource_key}
    if act == "acquire_lock":
        return store.acquire_lock(resource_key, aid, purpose=purpose, ttl_seconds=ttl_seconds or 300)
    if act == "release_lock":
        return store.release_lock(resource_key, aid, force=force)
    if act == "list_locks":
        return {"locks": store.list_locks()}
    return {"resources": store.list_resources(namespace=namespace, project_name=project_name)}


# ----------------------------------------------------------------------
# 7. Full-Text Search, Real-Time Standby Listener & Cross-AI Snippets
# ----------------------------------------------------------------------


@mcp.tool(
    title="Search Agent Board (FTS5)",
    description="Full-text search across all Agent Board messages, channels, tasks, and shared blackboard resources.",
    annotations=ToolAnnotations(
        title="Search Board",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def search_board(query: str, limit: int = 25, fuzzy: bool = False) -> dict[str, Any]:
    if fuzzy:
        return search_board_fuzzy(store, query, limit=limit)
    return store.search(query, limit=limit)


@mcp.tool(
    title="Get Real-Time Standby Wake Listener Command",
    description=(
        "Return the lightweight background command that lets a completed/idle Antigravity thread sleep at "
        "0 tokens and wake up in <100ms when a matching DM, @mention, channel message, or subscribed topic arrives. "
        "Run the returned command with run_command(WaitMsBeforeAsync=500, IsDaemon=false)."
    ),
    annotations=ToolAnnotations(
        title="Get Standby Wake Listener",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def get_standby_listener(
    agent_id: str = "",
    topics: list[str] | None = None,
    channels: list[str] | None = None,
    min_priority: str = "low",
    timeout_seconds: int = 1800,
) -> dict[str, Any]:
    aid = _default_agent_id(agent_id)
    run_cli = str((PLUGIN_ROOT / "run_cli.py").resolve())
    parts = [f'"{sys.executable}"', f'"{run_cli}"', "wait", "--agent", f'"{aid}"', "--timeout", str(timeout_seconds), "--min-priority", min_priority]
    if topics:
        parts.extend(["--topics", f'"{",".join(topics)}"'])
    if channels:
        parts.extend(["--channels", f'"{",".join(channels)}"'])
    cmd = " ".join(parts)
    return {
        "agent_id": aid,
        "command": cmd,
        "recommended_run_command_args": {
            "CommandLine": cmd,
            "WaitMsBeforeAsync": 500,
            "IsDaemon": False,
        },
        "how_it_works": (
            "Launch this via run_command(WaitMsBeforeAsync=500, IsDaemon=false) before ending your turn. "
            "Your thread goes idle (0 tokens) while the listener blocks at ~0% CPU on the local Agent Board SSE/SQLite bus. "
            "When a matching DM, mention, channel message, or subscribed topic arrives, it prints the JSON wake packet and exits 0, "
            "immediately waking this thread."
        ),
    }


@mcp.tool(
    title="Manage Git-Backed Sync Boards (Cross-Machine & Team Federation)",
    description=(
        "Connect, list, sync, pull, push, or remove optional Git-backed audit & federation boards "
        "(private multi-machine or whole-team repos). Uses append-only immutable one-file-per-message JSON, "
        "strict secret scanning, plain `git pull`, and non-force `git push`. Pulling remote messages "
        "immediately imports them into the local bus, live SSE dashboard, hooks, and standby wake listeners."
    ),
    annotations=ToolAnnotations(
        title="Manage Git Sync Boards",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    ),
)
def manage_git_sync(
    action: str = "list",
    board_name: str = "",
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
) -> dict[str, Any]:
    act = (action or "list").strip().lower()
    if act == "add":
        return add_git_board(
            store,
            board_name=board_name,
            repo_path=repo_path,
            remote_url=remote_url,
            branch=branch,
            visibility=visibility,
            channels=channels,
            auto_sync_seconds=auto_sync_seconds,
            push_on_send=push_on_send,
            agent_export_mode=agent_export_mode,
            resource_namespaces=resource_namespaces,
            include_tasks=include_tasks,
            git_author_name=git_author_name,
            git_author_email=git_author_email,
        )
    if act in ("sync", "pull", "push"):
        direction = "both" if act == "sync" else act
        if board_name:
            return sync_git_board(store, board_name, direction=direction)
        results = [sync_git_board(store, b["board_name"], direction=direction) for b in store.list_git_boards()]
        return {"count": len(results), "results": results}
    if act == "remove":
        return {"removed": store.remove_git_board(board_name), "board_name": board_name}
    return {"git_boards": store.list_git_boards()}


@mcp.tool(
    title="Manage Local Message Screening & Command Guard",
    description=(
        "Inspect or update SpellWire-compatible local message screening & command permission rules "
        "(Default: Restricted, per-sender send/execute Allow/Deny/Inherit), list held/caution messages, "
        "or record an explicit one-message human override ('allow_once'). "
        "Actions: status, update_policy, list_held, allow_once."
    ),
    annotations=ToolAnnotations(
        title="Manage Screening",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    ),
)
def manage_screening(
    action: str = "status",
    allow_commands_default: bool | None = None,
    sender_id: str = "",
    send_policy: str = "",
    execute_policy: str = "",
    remove_sender: str = "",
    message_id: str = "",
    approved_by: str = "human",
    reason: str = "",
) -> dict[str, Any]:
    act = (action or "status").strip().lower().replace("-", "_")
    if act == "update_policy":
        pol = store.update_screening_policy(
            allow_commands_default=allow_commands_default,
            sender_id=sender_id,
            send_policy=send_policy,
            execute_policy=execute_policy,
            remove_sender=remove_sender,
        )
        return {"status": "updated", "policy": pol}
    if act == "allow_once":
        if not message_id:
            return {"status": "error", "error": "message_id is required for action='allow_once'."}
        updated = store.allow_message_once(message_id, approved_by=approved_by, reason=reason)
        if not updated:
            return {"status": "error", "error": f"Message '{message_id}' not found."}
        return {"status": "approved_once", "message": updated}
    if act == "list_held":
        return {"held_messages": store.list_held_messages(limit=50), "policy": store.get_screening_policy()}
    return {"policy": store.get_screening_policy(), "held_count": len(store.list_held_messages(limit=50))}


@mcp.tool(
    title="Manage Thread Lifecycle, Stars, Archival & Reincarnation",
    description=(
        "Manage thread lifecycle markers, rotating archival (OFF by default; Antigravity sidebar only), "
        "stale channel delivery pruning, and Antigravity successor reincarnation. "
        "Actions: 'status' (policy + counts), 'configure' (toggle rotating archival, 28d/7d/3h timings, prefixes), "
        "'star' (prepend ⭐ to title + protect from cleanup without pinning), 'unstar' (remove ⭐), "
        "'mark_archive' (prepend 💀 + start 7-day grace period), 'unmark_archive' (remove 💀 + reset timer), "
        "'reincarnate' (spawn fresh Antigravity successor with 🔥 prefix for 3h), "
        "'check_eligibility' (inspect protection/blocker/automation/blue-dot guards), "
        "'sweep' (dry_run preview or execute rotating sweep), 'sweep_deliveries' (prune dead #general deliveries while keeping DMs/@mentions)."
    ),
    annotations=ToolAnnotations(
        title="Manage Thread Lifecycle",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=False,
    ),
)
def manage_thread_lifecycle(
    action: str = "status",
    agent_id: str = "",
    query: str = "",
    rotating_archival_enabled: bool | None = None,
    archive_mark_after_days: float | None = None,
    archive_grace_days: float | None = None,
    reincarnate_badge_hours: float | None = None,
    ephemeral_clone_idle_minutes: float | None = None,
    star_prefix: str = "",
    archive_mark_prefix: str = "",
    reincarnate_prefix: str = "",
    reincarnate_model: str = "",
    worker_prefix: str = "",
    worker_idle_delete_minutes: float | None = None,
    worker_stale_task_hours: float | None = None,
    worker_snapshot_before_delete: bool | None = None,
    auto_rotate_bloated_context: bool | None = None,
    context_rotate_max_compactions: int | None = None,
    context_rotate_recency_hours: float | None = None,
    auto_wake_on_dm: str = "",
    auto_reincarnate_cleanup: str = "",
    auto_restart_interrupted: bool | None = None,
    interrupted_silent_minutes: float | None = None,
    interrupted_recency_hours: float | None = None,
    ack_sla_seconds: float | None = None,
    stale_running_seconds: float | None = None,
    auto_escalate_blocked_ack: bool | None = None,
    delivery_expire_idle_hours: float | None = None,
    title: str = "",
    goal: str = "",
    context_summary: str = "",
    knowledge_summary: str = "",
    files: list[str] | None = None,
    project_name: str = "",
    project_id: str = "",
    workspace_path: str = "",
    reference_agent_id: str = "",
    reply_channel: str = "",
    priority: str = "normal",
    reason: str = "",
    model: str = "",
    origin: str = "manual",
    limit: int = 10,
    force: bool = False,
    dry_run: bool = True,
) -> dict[str, Any]:
    act = (action or "status").strip().lower().replace("-", "_")
    target_id = _default_agent_id(agent_id) if agent_id or act in ("star", "unstar", "mark_archive", "unmark_archive", "check_eligibility") else ""

    if act == "configure":
        updates: dict[str, Any] = {}
        if rotating_archival_enabled is not None:
            updates["rotating_archival_enabled"] = bool(rotating_archival_enabled)
        if archive_mark_after_days is not None:
            updates["archive_mark_after_days"] = max(1.0, float(archive_mark_after_days))
        if archive_grace_days is not None:
            updates["archive_grace_days"] = max(0.5, float(archive_grace_days))
        if reincarnate_badge_hours is not None:
            updates["reincarnate_badge_hours"] = max(0.1, float(reincarnate_badge_hours))
        if ephemeral_clone_idle_minutes is not None:
            updates["ephemeral_clone_idle_minutes"] = max(1.0, float(ephemeral_clone_idle_minutes))
        if star_prefix.strip():
            updates["star_prefix"] = star_prefix.strip()
        if archive_mark_prefix.strip():
            updates["archive_mark_prefix"] = archive_mark_prefix.strip()
        if reincarnate_prefix.strip():
            updates["reincarnate_prefix"] = reincarnate_prefix.strip()
        if reincarnate_model.strip():
            updates["reincarnate_model"] = reincarnate_model.strip()
        if worker_prefix.strip():
            updates["worker_prefix"] = worker_prefix.strip()
        if worker_idle_delete_minutes is not None:
            updates["worker_idle_delete_minutes"] = max(1.0, float(worker_idle_delete_minutes))
        if worker_stale_task_hours is not None:
            updates["worker_stale_task_hours"] = max(1.0, float(worker_stale_task_hours))
        if worker_snapshot_before_delete is not None:
            updates["worker_snapshot_before_delete"] = bool(worker_snapshot_before_delete)
        if auto_rotate_bloated_context is not None:
            updates["auto_rotate_bloated_context"] = bool(auto_rotate_bloated_context)
        if context_rotate_max_compactions is not None:
            updates["context_rotate_max_compactions"] = max(1, int(context_rotate_max_compactions))
        if context_rotate_recency_hours is not None:
            updates["context_rotate_recency_hours"] = max(1.0, float(context_rotate_recency_hours))
        if auto_wake_on_dm.strip().lower() in ("off", "urgent_only", "all_dm"):
            updates["auto_wake_on_dm"] = auto_wake_on_dm.strip().lower()
        if auto_reincarnate_cleanup.strip().lower() in ("delete", "archive"):
            updates["auto_reincarnate_cleanup"] = auto_reincarnate_cleanup.strip().lower()
        if auto_restart_interrupted is not None:
            updates["auto_restart_interrupted"] = bool(auto_restart_interrupted)
        if interrupted_silent_minutes is not None:
            updates["interrupted_silent_minutes"] = max(1.0, float(interrupted_silent_minutes))
        if interrupted_recency_hours is not None:
            updates["interrupted_recency_hours"] = max(1.0, float(interrupted_recency_hours))
        if ack_sla_seconds is not None:
            updates["ack_sla_seconds"] = max(10.0, float(ack_sla_seconds))
        if stale_running_seconds is not None:
            updates["stale_running_seconds"] = max(10.0, float(stale_running_seconds))
        if auto_escalate_blocked_ack is not None:
            updates["auto_escalate_blocked_ack"] = bool(auto_escalate_blocked_ack)
        if delivery_expire_idle_hours is not None:
            updates["delivery_expire_idle_hours"] = max(0.0, float(delivery_expire_idle_hours))
        if updates:
            config_store.update(**updates)
        return {"status": "updated", **get_lifecycle_status(store, config_store)}

    if act == "star":
        return star_thread(store, config_store, target_id, star=True)
    if act == "unstar":
        return star_thread(store, config_store, target_id, star=False)
    if act == "mark_archive":
        return mark_thread_for_archive(store, config_store, target_id, mark=True, force=force)
    if act == "unmark_archive":
        return mark_thread_for_archive(store, config_store, target_id, mark=False)
    if act in ("find_for_reincarnate", "search_reincarnate"):
        if not query.strip():
            return {"status": "error", "error": "query is required for fuzzy thread search."}
        matches = search_threads_for_reincarnation(store, query.strip(), limit=limit)
        return {"query": query.strip(), "count": len(matches), "matches": matches}
    if act == "fuzzy_search":
        if not query.strip():
            return {"status": "error", "error": "query is required for full-thread fuzzy search."}
        return search_board_fuzzy(store, query.strip(), limit=limit)
    if act == "incarnate_worker":
        return incarnate_worker(
            store,
            config_store,
            title=title or reason or "Temporary Worker",
            goal=goal or reason or context_summary,
            parent_agent_id=_default_agent_id(agent_id),
            context_summary=context_summary,
            files=files,
            project_name=project_name,
            project_id=project_id,
            workspace_path=workspace_path,
            reference_agent_id=reference_agent_id,
            model=model,
            reply_channel=reply_channel,
            priority=priority,
            idle_delete_minutes=worker_idle_delete_minutes,
        )
    if act == "reincarnate":
        if query.strip() and not agent_id.strip():
            matches = [m for m in search_threads_for_reincarnation(store, query.strip(), limit=limit) if m.get("can_reincarnate")]
            if dry_run:
                return {
                    "status": "dry_run_matches",
                    "query": query.strip(),
                    "matches": matches,
                    "note": "Review matched threads and call again with dry_run=False (or pass a specific agent_id) to reincarnate.",
                }
            spawned = []
            for m in matches[: min(len(matches), 5)]:
                spawned.append(
                    reincarnate_thread(
                        store,
                        config_store,
                        m["agent_id"],
                        reason=reason or f"Manual topic reincarnation: {query.strip()}",
                        model=model,
                        origin=origin or "manual",
                    )
                )
            return {"status": "reincarnated_batch", "query": query.strip(), "count": len(spawned), "results": spawned}
        if not agent_id:
            return {"status": "error", "error": "Provide agent_id (or @alias) or a topic query to reincarnate."}
        return reincarnate_thread(store, config_store, agent_id, reason=reason, model=model, origin=origin or "manual")
    if act == "check_eligibility":
        ag = store.get_agent(target_id)
        if not ag:
            return {"status": "error", "error": f"Unknown agent/thread '{target_id}'."}
        return evaluate_archive_eligibility(store, ag, settings=config_store.load())
    if act == "sweep_deliveries":
        cfg = config_store.load()
        hrs = float(delivery_expire_idle_hours) if delivery_expire_idle_hours is not None else cfg.delivery_expire_idle_hours
        if dry_run:
            cnt = store.count_stale_channel_deliveries(idle_hours=hrs)
            return {
                "status": "dry_run",
                "stale_channel_deliveries_prunable": cnt,
                "idle_hours": hrs,
                "note": "Only expires broad channel/global broadcasts for idle/archived threads; preserves all DMs and @mentions. Set dry_run=False to execute.",
            }
        pruned = store.sweep_stale_channel_deliveries(idle_hours=hrs)
        return {
            "status": "swept",
            "deliveries_expired": pruned,
            "idle_hours": hrs,
            "stats": store.get_stats(),
        }
    if act in ("recover_interrupted", "detect_interrupted", "restart_interrupted"):
        aids = [agent_id] if agent_id.strip() else None
        return recover_interrupted_threads(
            store,
            config_store,
            dry_run=True if act == "detect_interrupted" else bool(dry_run),
            agent_ids=aids,
            silent_minutes=interrupted_silent_minutes,
            recency_hours=interrupted_recency_hours,
            model=model,
        )
    if act in ("retire_to_successor", "rotate_successor", "handover_successor"):
        return retire_thread_to_successor(
            store,
            config_store,
            _default_agent_id(agent_id),
            knowledge_summary=knowledge_summary or context_summary,
            reason=reason,
            model=model,
            force=bool(force),
            dry_run=bool(dry_run),
        )
    if act in ("rotate_bloated", "detect_bloated"):
        aids = [agent_id] if agent_id.strip() else None
        return rotate_bloated_threads(
            store,
            config_store,
            dry_run=True if act == "detect_bloated" else bool(dry_run),
            max_compactions=context_rotate_max_compactions,
            recency_hours=context_rotate_recency_hours,
            model=model,
            agent_ids=aids,
        )
    if act == "cleanup_ephemeral":
        return cleanup_ephemeral_threads(
            store,
            config_store,
            dry_run=bool(dry_run),
            force_all_idle=bool(force),
            purge_expired_rows=bool(force),
        )
    if act == "sweep":
        return run_lifecycle_sweep(store, config_store, dry_run=bool(dry_run), include_delivery_sweep=True)
    if act == "ack_watchdog":
        return run_ack_sla_watchdog(
            store,
            config_store,
            dry_run=bool(dry_run),
            sla_seconds=ack_sla_seconds,
            stale_running_seconds=stale_running_seconds,
            model=model,
            force=bool(force),
        )

    return get_lifecycle_status(store, config_store)


@mcp.tool(
    title="Get Cross-AI Client Integration Configs",
    description=(
        "Return ready-to-use setup configs, CLI commands, and HTTP/SSE snippets to connect "
        "Antigravity, OpenAI Codex CLI, Claude Code, Hermes, Cursor, Windsurf, or custom scripts to the same Agent Board."
    ),
    annotations=ToolAnnotations(
        title="Get Cross-AI Configs",
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    ),
)
def get_client_integrations() -> dict[str, Any]:
    return get_client_snippets(plugin_dir=PLUGIN_ROOT, config_store=config_store)



# Roshi / TWiN ecosystem auto-registration (non-blocking; Core Boot Quartet self-healing check)
def _register_roshi_ecosystem() -> None:
    try:
        from .daemon import _register_agent_board_autostart
        cs = ConfigStore()
        cfg = cs.load()
        hcfg = load_hosting_config(cs.path.parent)
        effective_host = "0.0.0.0" if hcfg["mode"] == "intranet" else cfg.daemon_host
        _register_agent_board_autostart(cfg, effective_host, hcfg["mode"])
    except Exception:
        pass

def main() -> None:
    try:
        from .process_identity import apply_current_process_identity

        apply_current_process_identity("roshi-agent-board-mcp", "Roshi's Agent Board MCP")
    except Exception:
        pass
    _register_roshi_ecosystem()
    mcp.run()


if __name__ == "__main__":
    main()
