"""Pure-stdlib CLI for Roshi's Agent Board MCP.

Powers:
- Ultra-fast Antigravity lifecycle hooks (`hook`)
- Event-driven real-time standby wake listener (`wait`)
- Antigravity parallel chat bifurcation (`spawn-handoff`, `bifurcate`)
- Cross-AI terminal & script messaging (`introduce`, `agents`, `send`, `inbox`, `task`, `resource`, `lock`, `search`)
- Localhost HTTP/SSE daemon & dashboard (`daemon-start`, `daemon-run`, `daemon-stop`, `daemon-status`)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .antigravity_bridge import (
    build_handoff_prompt,
    create_antigravity_conversation,
    detect_antigravity_schema_cache_status,
    get_bridge_status,
    save_ls_bridge_snapshot_ex,
)
from .avatars import (
    build_avatar_prompt,
    generate_agent_avatar,
    generate_svg_emblem,
    inspect_local_image_gen,
    save_avatar_from_path,
)
from .clients import get_client_snippets
from .config import CANONICAL_DAEMON_HOSTNAME, ConfigStore
from .daemon import (
    _urlopen_local,
    daemon_health,
    dispatch_side_effects,
    run_daemon_foreground,
    start_daemon_background,
    stop_daemon,
)
from .desktop_app import install_local_desktop_app, open_dashboard_window
from .git_sync import add_git_board, sync_git_board
from .hooks import handle_hook_payload
from .hosting import get_hosting_info, load_hosting_config, set_hosting_mode
from .lifecycle import (
    cleanup_ephemeral_threads,
    incarnate_worker,
    retire_thread_to_successor,
    rotate_bloated_threads,
    run_lifecycle_sweep,
)
from .store import BoardStore
from .waiter import wait_for_events


def _print_json(data: Any) -> None:
    sys.stdout.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _incarnate_via_daemon(cs: ConfigStore, payload: dict[str, Any], *, timeout: float = 15.0) -> dict[str, Any]:
    cfg = cs.load()
    hcfg = load_hosting_config(cs.path.parent)
    token = str(hcfg.get("bearer_token") or cfg.daemon_token or "").strip()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    raw_body = json.dumps(payload).encode("utf-8")
    errors: list[str] = []
    for base in cfg.candidate_daemon_urls():
        url = f"{base}/api/lifecycle/incarnate-worker"
        req = urllib.request.Request(url, data=raw_body, method="POST", headers=headers)
        try:
            with _urlopen_local(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
                if isinstance(data, dict):
                    data.setdefault("transport", "daemon_http")
                    data.setdefault("daemon_url", base)
                    return data
        except urllib.error.HTTPError as exc:
            err_raw = exc.read().decode("utf-8", errors="replace") if exc.fp else str(exc)
            try:
                parsed = json.loads(err_raw)
                if isinstance(parsed, dict):
                    parsed.setdefault("transport", "daemon_http")
                    parsed.setdefault("http_status", exc.code)
                    return parsed
            except Exception:
                pass
            errors.append(f"{base}: HTTP {exc.code}")
        except Exception as exc:
            errors.append(f"{base}: {exc}")
    return {
        "status": "bridge_unavailable",
        "reason": "Antigravity ConversationService bridge is unavailable locally and daemon fallback failed.",
        "fallback_errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="roshi-agent-board", description="Roshi's Agent Board CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("doctor", help="Inspect DB, stats, and daemon health")
    sub.add_parser("hook", help="Handle Antigravity lifecycle hook JSON from stdin")
    sub.add_parser("clients", help="Print cross-AI integration snippets (Antigravity, Codex, Claude Code, Hermes, HTTP/SSE)")

    p_intro = sub.add_parser("introduce", help="Register/introduce an agent on the board")
    p_intro.add_argument("--agent", required=True)
    p_intro.add_argument("--alias", default="")
    p_intro.add_argument("--client", default="custom")
    p_intro.add_argument("--role", default="")
    p_intro.add_argument("--summary", default="")
    p_intro.add_argument("--project", default="")
    p_intro.add_argument("--workspace", default="")
    p_intro.add_argument("--human", default="", help="Human partner name (for cross-machine/team provenance)")
    p_intro.add_argument("--announce", action="store_true")

    p_agents = sub.add_parser("agents", help="List agents on the board")
    p_agents.add_argument("--client", default="")
    p_agents.add_argument("--project", default="")
    p_agents.add_argument("--all", action="store_true")

    p_send = sub.add_parser("send", help="Send a DM, channel message, or global broadcast")
    p_send.add_argument("--from", dest="sender", required=True)
    p_send.add_argument("--scope", choices=["dm", "channel", "global"], default="dm")
    p_send.add_argument("--to", default="", help="DM recipient (@alias or agent_id)")
    p_send.add_argument("--channel", default="general")
    p_send.add_argument("--topic", default="")
    p_send.add_argument("--subject", default="")
    p_send.add_argument("--priority", default="normal")
    p_send.add_argument("--sync-board", default="", help="Optional Git board name to bind this message to")
    p_send.add_argument("body", nargs="+")

    p_inbox = sub.add_parser("inbox", help="Check inbox for an agent")
    p_inbox.add_argument("--agent", required=True)
    p_inbox.add_argument("--all", action="store_true", help="Include already-read messages")
    p_inbox.add_argument("--mark-read", action="store_true")

    p_wait = sub.add_parser("wait", help="Block until a matching DM/mention/channel/topic arrives (standby wake)")
    p_wait.add_argument("--agent", required=True)
    p_wait.add_argument("--topics", default="", help="Comma-separated wildcard topics (e.g. build.*,task.*)")
    p_wait.add_argument("--channels", default="", help="Comma-separated channels")
    p_wait.add_argument("--min-priority", default="low")
    p_wait.add_argument("--timeout", type=float, default=1800.0)
    p_wait.add_argument("--no-mark", action="store_true")

    p_sub = sub.add_parser("subscribe", help="Subscribe an agent to a wildcard topic")
    p_sub.add_argument("--agent", required=True)
    p_sub.add_argument("--topic", default="*")
    p_sub.add_argument("--channel", default="")
    p_sub.add_argument("--min-priority", default="low")
    p_sub.add_argument("--mode", default="hook_inject", choices=["hook_inject", "standby_wake", "digest"])

    p_spawn = sub.add_parser("spawn-handoff", help="Spawn a parallel Antigravity thread from a handoff ID")
    p_spawn.add_argument("handoff_id")
    p_spawn.add_argument("--model", default="flash")
    p_spawn.add_argument("--project-id", default="")

    p_inc = sub.add_parser(
        "incarnate",
        aliases=["incarnate-worker"],
        help="Spawn a temporary 🤖 Antigravity worker with linked Board task & digest snapshot",
    )
    p_inc.add_argument("--title", required=True, help="Concise worker task title")
    p_inc.add_argument("--goal", required=True, help="Detailed goal and completion criteria")
    p_inc.add_argument("--parent", default="", help="Parent agent_id or @alias (defaults to 'human')")
    p_inc.add_argument("--project", default="", help="Project name metadata")
    p_inc.add_argument("--project-id", default="", help="Optional Antigravity project UUID")
    p_inc.add_argument("--workspace", default="", help="Workspace directory path")
    p_inc.add_argument("--reference-agent", default="", help="Optional reference agent_id/@alias for transcript context")
    p_inc.add_argument("--model", default="", help="Optional model override (defaults to configured reincarnate_model)")
    p_inc.add_argument("--reply-channel", default="", help="Optional Board #channel to report results to")
    p_inc.add_argument("--priority", default="normal", choices=["low", "normal", "high", "urgent"])
    p_inc.add_argument("--idle-minutes", type=float, default=None, help="Idle minutes before digest snapshot & self-delete")
    p_inc.add_argument("--context", default="", help="Shared context summary passed to the worker")
    p_inc.add_argument("--files", action="append", default=[], help="Relevant file path(s) (repeatable or comma-separated)")
    p_inc.add_argument("--json", action="store_true", help="Emit structured JSON output (default)")

    sub.add_parser("sync-bridge", help="Refresh local ls_bridge.json snapshot from Antigravity env vars")

    p_ret = sub.add_parser(
        "retire-to-successor",
        help="Designate a permanent successor with full knowledge brief and retire a bloated thread to the graveyard",
    )
    p_ret.add_argument("--agent", required=True, help="Predecessor agent_id or @alias")
    p_ret.add_argument("--summary", default="", help="Optional self-distilled knowledge summary for the successor")
    p_ret.add_argument("--reason", default="", help="Reason for rotation")
    p_ret.add_argument("--model", default="", help="Optional model override for the successor")
    p_ret.add_argument("--force", action="store_true", help="Rotate even if below compaction threshold")
    p_ret.add_argument("--dry-run", action="store_true", help="Preview rotation without creating successor or retiring")

    p_rot = sub.add_parser(
        "rotate-bloated",
        help="Detect and rotate active/standby threads at or above the compaction cap onto fresh successors",
    )
    p_rot.add_argument("--max-compactions", type=int, default=None, help="Override max CHECKPOINT compactions (default 2)")
    p_rot.add_argument("--recency-hours", type=float, default=None, help="Recency window in hours (default 24)")
    p_rot.add_argument("--agent", action="append", default=[], help="Optional specific agent_id(s) to evaluate")
    p_rot.add_argument("--model", default="", help="Optional model override")
    p_rot.add_argument("--dry-run", action="store_true", help="Preview bloated threads without rotating")

    p_cle = sub.add_parser(
        "cleanup-ephemeral",
        help="Clean up idle 🤖 temporary workers (including orphaned sidebar workers) and ephemeral 🔥 clones",
    )
    p_cle.add_argument("--force", action="store_true", help="Clean all idle workers/clones regardless of idle grace timer")
    p_cle.add_argument("--purge-expired", action="store_true", help="Also immediately purge expired rows from board.db")
    p_cle.add_argument("--dry-run", action="store_true", help="Preview cleanup without deleting")

    p_swp = sub.add_parser("lifecycle-sweep", help="Run a full lifecycle sweep (ephemeral cleanup, compaction rotation, archival)")
    p_swp.add_argument("--dry-run", action="store_true", help="Preview sweep without mutating")

    p_search = sub.add_parser("search", help="Full-text search across the board")
    p_search.add_argument("query", nargs="+")

    p_ds = sub.add_parser("daemon-start", help="Start localhost HTTP/SSE dashboard daemon in background")
    p_ds.add_argument("--host", default="")
    p_ds.add_argument("--port", type=int, default=0)

    p_dr = sub.add_parser("daemon-run", help="Run localhost HTTP/SSE dashboard daemon in foreground")
    p_dr.add_argument("--host", default="")
    p_dr.add_argument("--port", type=int, default=0)

    sub.add_parser("daemon-stop", help="Stop background daemon")
    sub.add_parser("daemon-status", help="Check daemon status")

    p_host = sub.add_parser("hosting", help="Manage Local-Only vs Intranet (LAN) hosting mode & Bearer auth")
    host_sub = p_host.add_subparsers(dest="hosting_cmd", required=True)
    host_sub.add_parser("status", help="Show current hosting mode, canonical URL, LAN URLs, and masked auth status")
    p_h_en = host_sub.add_parser("enable-intranet", help="Enable Intranet (LAN) access with mandatory Bearer auth")
    p_h_en.add_argument("--no-restart", action="store_true", help="Do not restart a running daemon automatically")
    p_h_dis = host_sub.add_parser("disable-intranet", help="Switch back to strict Local-Only (127.0.0.1) hosting")
    p_h_dis.add_argument("--no-restart", action="store_true", help="Do not restart a running daemon automatically")
    host_sub.add_parser("rotate-token", help="Rotate the Intranet Bearer token cleanly (never prints raw token)")
    host_sub.add_parser("start", help="Start the daemon under current hosting mode")
    host_sub.add_parser("stop", help="Stop the running daemon")
    p_h_open = host_sub.add_parser(
        "open-dashboard",
        help="Start daemon if needed and open Roshi's Agent Board as a native desktop app window",
    )
    p_h_open.add_argument("--no-prefer-installed", action="store_true", help="Always launch chromeless browser --app mode directly")
    p_h_open.add_argument("--path", default="/", help="Optional initial dashboard path (default /)")
    p_h_inst = host_sub.add_parser(
        "install-app",
        help="Install Roshi's Agent Board as an OS-native local desktop app shortcut (Start Menu + Desktop)",
    )
    p_h_inst.add_argument("--no-desktop-shortcut", action="store_true", help="Skip creating a Desktop shortcut")

    p_gadd = sub.add_parser("git-add", help="Connect a Git repository as a cross-machine/team sync board")
    p_gadd.add_argument("--name", required=True)
    p_gadd.add_argument("--repo", default="", help="Local repo path (defaults to ~/.roshi-agent-board-mcp/git-boards/<name>)")
    p_gadd.add_argument("--remote", default="", help="Optional remote Git URL to clone")
    p_gadd.add_argument("--branch", default="main")
    p_gadd.add_argument("--visibility", default="private", choices=["private", "internal", "public"])
    p_gadd.add_argument("--channels", default="general", help="Comma-separated bound channels (or '*' for all)")
    p_gadd.add_argument("--auto-sync", type=int, default=0, help="Background auto-sync interval in seconds (0=manual)")
    p_gadd.add_argument("--push-on-send", action="store_true")
    p_gadd.add_argument("--agent-export-mode", default="all", choices=["all", "emissary_only", "opted_in", "none"], help="Privacy control for exported local agents")
    p_gadd.add_argument("--resource-namespaces", default="", help="Comma-separated knowledge/learn resource namespaces to sync")
    p_gadd.add_argument("--no-tasks", action="store_true", help="Exclude tasks from Git board sync")
    p_gadd.add_argument("--author-name", default="", help="Optional per-board git commit author name")
    p_gadd.add_argument("--author-email", default="", help="Optional per-board git commit author email")

    p_gsync = sub.add_parser("git-sync", help="Sync one or all connected Git boards (plain pull + non-force push)")
    p_gsync.add_argument("--name", default="", help="Board name (omit to sync all)")
    p_gsync.add_argument("--direction", default="both", choices=["both", "pull", "push"])

    sub.add_parser("git-list", help="List connected Git sync boards")
    sub.add_parser("enrich-profiles", help="Auto-backfill rich agent profiles from transcripts and activity")

    p_prof = sub.add_parser("profile", help="Show detailed profile for an agent (@alias or agent_id)")
    p_prof.add_argument("--agent", required=True)

    p_av = sub.add_parser("avatar", help="Generate, request, set, or inspect agent icons via local image generation")
    av_sub = p_av.add_subparsers(dest="avatar_cmd", required=True)
    av_sub.add_parser("status", help="Inspect local image-gen availability (Model Manager) & pending icon requests")
    p_av_gen = av_sub.add_parser("generate", help="Generate an icon for an agent")
    p_av_gen.add_argument("--agent", required=True)
    p_av_gen.add_argument("--prompt", default="")
    p_av_gen.add_argument("--style", default="badge", choices=["badge", "mascot", "emblem", "minimal"])
    p_av_gen.add_argument("--backend", default="auto", choices=["auto", "local_ai", "project_logo", "svg_emblem"])
    p_av_req = av_sub.add_parser("request", help="Request a custom local-AI generated icon for an agent")
    p_av_req.add_argument("--agent", required=True)
    p_av_req.add_argument("--prompt", default="")
    p_av_req.add_argument("--style", default="badge", choices=["badge", "mascot", "emblem", "minimal"])
    p_av_set = av_sub.add_parser("set", help="Set an agent icon from a local PNG/SVG/WebP/JPG file")
    p_av_set.add_argument("--agent", required=True)
    p_av_set.add_argument("--file", required=True)
    p_av_miss = av_sub.add_parser("generate-missing", help="Generate icons for all agents without one")
    p_av_miss.add_argument("--backend", default="auto", choices=["auto", "local_ai", "project_logo", "svg_emblem"])
    p_av_miss.add_argument("--include-subagents", action="store_true")
    p_av_miss.add_argument("--limit", type=int, default=50)
    p_av_ful = av_sub.add_parser("fulfill-requests", help="Fulfill all queued local-AI icon requests")
    p_av_ful.add_argument("--limit", type=int, default=25)
    p_av_clr = av_sub.add_parser("clear", help="Clear an agent's icon")
    p_av_clr.add_argument("--agent", required=True)

    args = parser.parse_args(argv)
    if "PYTEST_CURRENT_TEST" not in os.environ and args.cmd != "hook":
        try:
            save_ls_bridge_snapshot_ex()
        except Exception:
            pass
    store = BoardStore()
    cs = ConfigStore()

    if args.cmd == "hook":
        raw = sys.stdin.read()
        try:
            payload = json.loads(raw) if raw.strip() else {}
            out = handle_hook_payload(payload if isinstance(payload, dict) else {}, store=store, config_store=cs)
        except Exception:
            out = {}
        sys.stdout.write(json.dumps(out) + "\n")
        sys.stdout.flush()
        return 0

    if args.cmd == "doctor":
        _print_json(
            {
                "stats": store.get_stats(),
                "daemon": daemon_health(cs),
                "antigravity_schema_cache": detect_antigravity_schema_cache_status(),
            }
        )
        return 0

    if args.cmd == "clients":
        _print_json(get_client_snippets(config_store=cs))
        return 0

    if args.cmd == "introduce":
        ag = store.register_agent(
            args.agent,
            alias=args.alias,
            client_type=args.client,
            role=args.role,
            summary=args.summary,
            project_name=args.project,
            workspace_path=args.workspace,
            human_partner=args.human,
            announce=args.announce,
        )
        _print_json({"agent": ag})
        return 0

    if args.cmd == "agents":
        _print_json({"agents": store.list_agent_profiles(client_type=args.client, project_name=args.project, include_offline=args.all, include_subagents=args.all)})
        return 0

    if args.cmd == "send":
        msg = store.send_message(
            sender_id=args.sender,
            scope=args.scope,
            recipient_id=args.to,
            channel_name=args.channel,
            topic=args.topic,
            subject=args.subject,
            priority=args.priority,
            sync_board=args.sync_board,
            body=" ".join(args.body),
        )
        dispatch_side_effects(cs.load(), msg)
        _print_json({"message": msg})
        return 0

    if args.cmd == "inbox":
        msgs = store.get_inbox(
            args.agent,
            unread_only=not args.all,
            mark_state="read" if args.mark_read else "",
        )
        _print_json({"count": len(msgs), "messages": msgs})
        return 0

    if args.cmd == "wait":
        topics = [t.strip() for t in args.topics.split(",") if t.strip()]
        channels = [c.strip() for c in args.channels.split(",") if c.strip()]
        res = wait_for_events(
            args.agent,
            topics=topics,
            channels=channels,
            min_priority=args.min_priority,
            timeout_seconds=args.timeout,
            mark_delivered=not args.no_mark,
            store=store,
            config_store=cs,
        )
        _print_json(res)
        return 0

    if args.cmd == "subscribe":
        s = store.add_subscription(
            args.agent,
            topic_pattern=args.topic,
            channel_name=args.channel,
            min_priority=args.min_priority,
            delivery_mode=args.mode,
        )
        _print_json({"subscription": s})
        return 0

    if args.cmd == "spawn-handoff":
        handoff = store.get_handoff(args.handoff_id)
        if not handoff:
            _print_json({"error": f"Handoff '{args.handoff_id}' not found."})
            return 1
        prompt = build_handoff_prompt(handoff)
        resp = create_antigravity_conversation(
            title=handoff["title"],
            prompt_text=prompt,
            project_id=args.project_id,
            model=args.model,
            tags=["agent-board", "bifurcated"],
        )
        conv_id = (resp.get("conversation") or {}).get("id", "")
        updated = store.update_handoff(
            args.handoff_id,
            status="spawned",
            spawned_conversation_id=conv_id,
            target_agent_id=conv_id,
        )
        _print_json({"status": "spawned", "spawned_conversation_id": conv_id, "handoff": updated})
        return 0

    if args.cmd in ("incarnate", "incarnate-worker"):
        files_list = [part.strip() for raw in (args.files or []) for part in raw.split(",") if part.strip()] or None
        res = incarnate_worker(
            store,
            cs,
            title=args.title,
            goal=args.goal,
            parent_agent_id=args.parent,
            context_summary=args.context,
            files=files_list,
            project_name=args.project,
            project_id=args.project_id,
            workspace_path=args.workspace,
            reference_agent_id=args.reference_agent,
            model=args.model,
            reply_channel=args.reply_channel,
            priority=args.priority,
            idle_delete_minutes=args.idle_minutes,
        )
        if res.get("status") == "bridge_unavailable":
            res = _incarnate_via_daemon(
                cs,
                {
                    "title": args.title,
                    "goal": args.goal,
                    "parent_agent_id": args.parent or "human",
                    "context_summary": args.context,
                    "files": files_list,
                    "project_name": args.project,
                    "project_id": args.project_id,
                    "workspace_path": args.workspace,
                    "reference_agent_id": args.reference_agent,
                    "model": args.model,
                    "reply_channel": args.reply_channel,
                    "priority": args.priority,
                    "idle_delete_minutes": args.idle_minutes,
                },
            )
        _print_json(res)
        return 0 if res.get("status") == "incarnated" else 1

    if args.cmd == "sync-bridge":
        saved = save_ls_bridge_snapshot_ex()
        _print_json({"snapshot": saved, "bridge": get_bridge_status(probe_timeout=0.8, verify_rpc=False)})
        return 0

    if args.cmd == "retire-to-successor":
        res = retire_thread_to_successor(
            store,
            cs,
            args.agent,
            knowledge_summary=args.summary,
            reason=args.reason,
            model=args.model,
            force=bool(args.force),
            dry_run=bool(args.dry_run),
        )
        _print_json(res)
        return 0 if res.get("status") in ("rotated_to_successor", "dry_run") else 1

    if args.cmd == "rotate-bloated":
        res = rotate_bloated_threads(
            store,
            cs,
            dry_run=bool(args.dry_run),
            max_compactions=args.max_compactions,
            recency_hours=args.recency_hours,
            model=args.model,
            agent_ids=args.agent or None,
        )
        _print_json(res)
        return 0

    if args.cmd == "cleanup-ephemeral":
        res = cleanup_ephemeral_threads(
            store,
            cs,
            dry_run=bool(args.dry_run),
            force_all_idle=bool(args.force),
            purge_expired_rows=bool(args.purge_expired or args.force),
        )
        _print_json(res)
        return 0

    if args.cmd == "lifecycle-sweep":
        res = run_lifecycle_sweep(store, cs, dry_run=bool(args.dry_run), include_delivery_sweep=True)
        _print_json(res)
        return 0

    if args.cmd == "search":
        _print_json(store.search(" ".join(args.query)))
        return 0

    if args.cmd == "daemon-start":
        _print_json(start_daemon_background(host=args.host or None, port=args.port or None, config_store=cs))
        return 0

    if args.cmd == "daemon-run":
        run_daemon_foreground(host=args.host or None, port=args.port or None, store=store, config_store=cs)
        return 0

    if args.cmd == "daemon-stop":
        _print_json(stop_daemon(config_store=cs))
        return 0

    if args.cmd == "daemon-status":
        _print_json(daemon_health(config_store=cs))
        return 0

    if args.cmd == "hosting":
        state_dir = cs.path.parent
        if args.hosting_cmd == "status":
            health = daemon_health(config_store=cs)
            info = get_hosting_info(state_dir=state_dir, config_store=cs)
            info["daemon_running"] = bool(health.get("running"))
            _print_json(info)
            return 0
        if args.hosting_cmd in ("enable-intranet", "disable-intranet"):
            target_mode = "intranet" if args.hosting_cmd == "enable-intranet" else "local_only"
            was_running = False if args.no_restart else bool(daemon_health(config_store=cs).get("running"))
            info = set_hosting_mode(
                mode=target_mode,
                require_auth=True,
                rotate_token=False,
                state_dir=state_dir,
                config_store=cs,
            )
            restarted = False
            if was_running:
                stop_daemon(config_store=cs)
                start_daemon_background(config_store=cs)
                restarted = True
            info["daemon_restarted"] = restarted
            _print_json(info)
            return 0
        if args.hosting_cmd == "rotate-token":
            info = set_hosting_mode(
                mode=None,
                require_auth=True,
                rotate_token=True,
                state_dir=state_dir,
                config_store=cs,
            )
            info["token_rotated"] = True
            _print_json(info)
            return 0
        if args.hosting_cmd == "start":
            res = start_daemon_background(config_store=cs)
            info = get_hosting_info(state_dir=state_dir, config_store=cs)
            info["daemon"] = res
            _print_json(info)
            return 0
        if args.hosting_cmd == "stop":
            res = stop_daemon(config_store=cs)
            info = get_hosting_info(state_dir=state_dir, config_store=cs)
            info["daemon"] = res
            _print_json(info)
            return 0
        if args.hosting_cmd == "open-dashboard":
            cfg_now = cs.load()
            res = open_dashboard_window(
                app_name="Roshi's Agent Board",
                short_name="Roshi Board",
                canonical_hostname=CANONICAL_DAEMON_HOSTNAME,
                port=cfg_now.daemon_port,
                state_dir=state_dir,
                ensure_daemon=lambda: start_daemon_background(config_store=cs),
                start_path=args.path,
                prefer_installed=not args.no_prefer_installed,
            )
            _print_json(res)
            return 0 if res.get("opened") else 1
        if args.hosting_cmd == "install-app":
            cfg_now = cs.load()
            logo_path = Path(__file__).resolve().parent.parent / "assets" / "logo.png"
            res = install_local_desktop_app(
                app_name="Roshi's Agent Board",
                short_name="Roshi Board",
                canonical_hostname=CANONICAL_DAEMON_HOSTNAME,
                port=cfg_now.daemon_port,
                logo_path=logo_path if logo_path.exists() else None,
                state_dir=state_dir,
                create_desktop_shortcut=not args.no_desktop_shortcut,
            )
            _print_json(res)
            return 0 if res.get("installed") else 1

    if args.cmd == "git-add":
        ch_list = [c.strip() for c in args.channels.split(",") if c.strip()]
        ns_list = [n.strip() for n in args.resource_namespaces.split(",") if n.strip()] if args.resource_namespaces else None
        _print_json(
            add_git_board(
                store,
                board_name=args.name,
                repo_path=args.repo,
                remote_url=args.remote,
                branch=args.branch,
                visibility=args.visibility,
                channels=ch_list,
                auto_sync_seconds=args.auto_sync,
                push_on_send=args.push_on_send,
                agent_export_mode=args.agent_export_mode,
                resource_namespaces=ns_list,
                include_tasks=not args.no_tasks,
                git_author_name=args.author_name,
                git_author_email=args.author_email,
            )
        )
        return 0

    if args.cmd == "git-sync":
        if args.name:
            _print_json(sync_git_board(store, args.name, direction=args.direction))
        else:
            _print_json({"results": [sync_git_board(store, b["board_name"], direction=args.direction) for b in store.list_git_boards()]})
        return 0

    if args.cmd == "git-list":
        _print_json({"git_boards": store.list_git_boards()})
        return 0

    if args.cmd == "enrich-profiles":
        _print_json(store.enrich_all_agent_profiles())
        return 0

    if args.cmd == "profile":
        _print_json({"profile": store.get_agent_profile(args.agent)})
        return 0

    if args.cmd == "avatar":
        cfg_now = cs.load()
        if args.avatar_cmd == "status":
            pending = store.list_avatar_requests(limit=50)
            _print_json(
                {
                    "local_image_gen": inspect_local_image_gen(cfg_now),
                    "pending_requests_count": len(pending),
                    "pending_requests": [{"agent_id": a["agent_id"], "alias": a["alias"], "avatar_prompt": a["avatar_prompt"]} for a in pending],
                }
            )
            return 0
        if args.avatar_cmd in ("generate-missing", "fulfill-requests"):
            only_req = args.avatar_cmd == "fulfill-requests"
            targets = (
                store.list_avatar_requests(limit=args.limit)
                if only_req
                else [
                    a
                    for a in store.list_agents(include_offline=True, limit=max(args.limit * 2, 100))
                    if (not a.get("avatar_path"))
                    and (args.include_subagents or (not a.get("is_subagent") and a.get("client_type") != "subagent"))
                ][: args.limit]
            )
            eff_backend = "local_ai" if only_req else args.backend
            results = []
            for ag in targets:
                res = generate_agent_avatar(ag, prompt=ag.get("avatar_prompt", ""), backend=eff_backend, settings=cfg_now)
                store.set_agent_avatar(
                    ag["agent_id"],
                    avatar_path=res.get("avatar_path", ""),
                    avatar_prompt=res.get("avatar_prompt", ag.get("avatar_prompt", "")),
                    avatar_source=res.get("avatar_source", ""),
                    avatar_status=res.get("avatar_status", "ready"),
                )
                results.append({"alias": ag["alias"], "status": res.get("status"), "avatar_source": res.get("avatar_source")})
            _print_json({"processed": len(results), "results": results})
            return 0
        ag = store.get_agent(args.agent)
        if not ag:
            _print_json({"error": f"Agent '{args.agent}' not found."})
            return 1
        if args.avatar_cmd == "clear":
            _print_json({"agent": store.clear_agent_avatar(ag["agent_id"])})
            return 0
        if args.avatar_cmd == "set":
            saved = save_avatar_from_path(ag["agent_id"], args.file, normalize_png=True)
            _print_json({"agent": store.set_agent_avatar(ag["agent_id"], avatar_path=str(saved), avatar_source="custom", avatar_status="ready")})
            return 0
        if args.avatar_cmd == "request":
            fp = args.prompt.strip() or build_avatar_prompt(ag, style=args.style)
            cur_p = ag.get("avatar_path") or str(generate_svg_emblem(ag, prompt=fp))
            cur_s = ag.get("avatar_source") or "svg_emblem"
            _print_json(
                {
                    "agent": store.set_agent_avatar(ag["agent_id"], avatar_path=cur_p, avatar_prompt=fp, avatar_source=cur_s, avatar_status="requested"),
                    "local_image_gen": inspect_local_image_gen(cfg_now),
                }
            )
            return 0
        if args.avatar_cmd == "generate":
            res = generate_agent_avatar(ag, prompt=args.prompt, style=args.style, backend=args.backend, settings=cfg_now)
            updated = store.set_agent_avatar(
                ag["agent_id"],
                avatar_path=res.get("avatar_path", ""),
                avatar_prompt=res.get("avatar_prompt", args.prompt.strip()),
                avatar_source=res.get("avatar_source", ""),
                avatar_status=res.get("avatar_status", "ready"),
            )
            _print_json({"result": res, "agent": updated})
            return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
