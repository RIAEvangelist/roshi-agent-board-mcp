"""Comprehensive unit & integration tests for Roshi's Agent Board MCP."""

from __future__ import annotations

import json
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from agent_board_mcp.antigravity_bridge import build_handoff_prompt
from agent_board_mcp.clients import get_client_snippets
from agent_board_mcp.config import ConfigStore
from agent_board_mcp.daemon import create_server
from agent_board_mcp.git_sync import add_git_board, scan_for_secrets, sync_git_board
from agent_board_mcp.hooks import handle_hook_payload
from agent_board_mcp.store import BoardStore
from agent_board_mcp.waiter import wait_for_events


class AgentBoardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.store = BoardStore(db_path=self.tmp_dir / "board.db")
        self.cfg_store = ConfigStore(path=self.tmp_dir / "config.json")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_cross_ai_directory_and_aliases(self) -> None:
        a1 = self.store.register_agent(
            "agy-conv-1",
            alias="backend",
            client_type="antigravity",
            role="API refactor",
            project_name="arcane-os",
            capabilities=["python", "sql"],
        )
        a2 = self.store.register_agent(
            "codex-thread-9",
            alias="backend",  # collision should auto-suffix cleanly
            client_type="codex",
            role="Test runner",
            project_name="twin-compass",
            capabilities=["pytest"],
        )
        a3 = self.store.register_agent(
            "hermes-1",
            alias="hermes-ops",
            client_type="hermes",
            role="Ops monitor",
            announce=True,
        )
        self.assertEqual(a1["alias"], "backend")
        self.assertTrue(a2["alias"].startswith("backend-"))
        self.assertEqual(a3["alias"], "hermes-ops")

        all_agents = self.store.list_agents()
        self.assertEqual(len(all_agents), 3)
        codex_only = self.store.list_agents(client_type="codex")
        self.assertEqual(len(codex_only), 1)
        self.assertEqual(codex_only[0]["agent_id"], "codex-thread-9")

        # Announce posted to #general and delivered to a1 & a2
        inbox_a1 = self.store.get_inbox("agy-conv-1", unread_only=True)
        self.assertTrue(any(m["topic"] == "agent.introduced" for m in inbox_a1))

    def test_dm_channel_global_mentions_and_pubsub(self) -> None:
        self.store.register_agent("ag-1", alias="alpha", client_type="antigravity")
        self.store.register_agent("cx-2", alias="beta", client_type="codex")
        self.store.register_agent("cl-3", alias="gamma", client_type="claude_code")

        # gamma subscribes to build.* wildcard topic
        sub = self.store.add_subscription("cl-3", topic_pattern="build.*", min_priority="normal")
        self.assertEqual(sub["topic_pattern"], "build.*")

        # beta joins #releases; gamma does NOT join #releases
        self.store.create_channel("releases", created_by="ag-1")
        self.store.join_channel("releases", "cx-2")

        # Send channel msg with topic build.failed -> beta gets via channel, gamma gets via wildcard subscription!
        msg = self.store.send_message(
            sender_id="ag-1",
            scope="channel",
            channel_name="releases",
            topic="build.failed",
            priority="high",
            body="Build broke on auth_test.py",
        )
        rec_ids = {d["agent_id"] for d in msg["deliveries"]}
        self.assertEqual(rec_ids, {"cx-2", "cl-3"})

        # Private DM from alpha to beta must NOT leak to gamma even if gamma subscribes to '*'
        self.store.add_subscription("cl-3", topic_pattern="*")
        dm = self.store.send_message(
            sender_id="ag-1",
            scope="dm",
            recipient_id="@beta",
            topic="build.secret",
            body="Private DM for beta only",
        )
        dm_recs = {d["agent_id"] for d in dm["deliveries"]}
        self.assertEqual(dm_recs, {"cx-2"})

        # Inline @mention in a different channel reaches mentioned agent
        self.store.create_channel("ops", created_by="cx-2")
        m_mention = self.store.send_message(
            sender_id="cx-2",
            scope="channel",
            channel_name="ops",
            body="Hey @alpha can you inspect port 8785?",
        )
        self.assertIn("ag-1", {d["agent_id"] for d in m_mention["deliveries"]})

        # Ack & read state
        inbox_beta = self.store.get_inbox("cx-2", unread_only=True)
        self.assertGreaterEqual(len(inbox_beta), 2)
        acked = self.store.ack_messages("cx-2", [m["message_id"] for m in inbox_beta], action="acked")
        self.assertEqual(acked, len(inbox_beta))
        self.assertEqual(len(self.store.get_inbox("cx-2", unread_only=True)), 0)

    def test_tasks_handoffs_blackboard_locks_and_fts5(self) -> None:
        self.store.register_agent("parent-1", alias="parent", client_type="antigravity")
        self.store.register_agent("worker-2", alias="worker", client_type="codex")

        # Task delegation notifies assignee, completion notifies creator
        task = self.store.create_task(
            title="Implement JWT refresh tests",
            created_by="parent-1",
            assigned_to="@worker",
            project_name="auth-svc",
            priority="high",
        )
        worker_inbox = self.store.get_inbox("worker-2", unread_only=True)
        self.assertTrue(any(m["topic"] == "task.assigned" for m in worker_inbox))

        self.store.update_task(task["task_id"], actor_id="worker-2", status="completed", result_summary="14 tests passing")
        parent_inbox = self.store.get_inbox("parent-1", unread_only=True)
        self.assertTrue(any(m["topic"] == "task.completed" for m in parent_inbox))

        # Handoff & bifurcation prompt
        hoff = self.store.create_handoff(
            source_agent_id="parent-1",
            title="Parallel docs polish",
            goal="Update API docs while parent finishes backend",
            files=["README.md", "docs/api.md"],
            reply_channel="general",
        )
        prompt = build_handoff_prompt(hoff)
        self.assertIn(hoff["handoff_id"], prompt)
        self.assertIn("README.md", prompt)

        # Blackboard + versioning + FTS5 search
        r1 = self.store.post_resource("spec:jwt", "Use RS256 rotating keys", namespace="auth", title="JWT Spec", tags=["security"])
        r2 = self.store.post_resource("spec:jwt", "Use EdDSA rotating keys", namespace="auth", title="JWT Spec", tags=["security"])
        self.assertEqual(r1["version"], 1)
        self.assertEqual(r2["version"], 2)

        search_res = self.store.search("EdDSA")
        self.assertEqual(len(search_res["resources"]), 1)

        # Advisory locks
        lk1 = self.store.acquire_lock("file:src/auth.py", "parent-1", purpose="Refactoring", ttl_seconds=60)
        self.assertTrue(lk1["acquired"])
        lk2 = self.store.acquire_lock("file:src/auth.py", "worker-2", purpose="Editing", ttl_seconds=60)
        self.assertFalse(lk2["acquired"])
        self.assertEqual(lk2["status"], "locked_by_another_agent")

        rel = self.store.release_lock("file:src/auth.py", "parent-1")
        self.assertTrue(rel["released"])
        lk3 = self.store.acquire_lock("file:src/auth.py", "worker-2", purpose="Editing", ttl_seconds=60)
        self.assertTrue(lk3["acquired"])

    def test_antigravity_and_claude_hooks_with_loop_guard(self) -> None:
        # 1. Antigravity SessionStart auto-registers
        out_start = handle_hook_payload(
            {
                "hookEventName": "SessionStart",
                "conversationId": "conv-abc",
                "workspacePaths": ["C:/repos/demo-app"],
                "modelName": "pro",
            },
            store=self.store,
            config_store=self.cfg_store,
        )
        self.assertIn("injectSteps", out_start)
        ag = self.store.get_agent("conv-abc")
        self.assertIsNotNone(ag)
        self.assertEqual(ag["project_name"], "demo-app")

        # 2. PreInvocation with empty inbox returns {}
        self.assertEqual(
            handle_hook_payload(
                {"hookEventName": "PreInvocation", "conversationId": "conv-abc", "invocationNum": 1},
                store=self.store,
                config_store=self.cfg_store,
            ),
            {},
        )

        # 3. Incoming DM injected once on PreInvocation, not duplicated on next invocation
        self.store.send_message(sender_id="codex-1", scope="dm", recipient_id="conv-abc", body="Tests passed!")
        out_pre1 = handle_hook_payload(
            {"hookEventName": "PreInvocation", "conversationId": "conv-abc", "invocationNum": 2},
            store=self.store,
            config_store=self.cfg_store,
        )
        self.assertIn("injectSteps", out_pre1)
        self.assertIn("Tests passed!", out_pre1["injectSteps"][0]["systemMessage"]["systemMessage"])

        out_pre2 = handle_hook_payload(
            {"hookEventName": "PreInvocation", "conversationId": "conv-abc", "invocationNum": 3},
            store=self.store,
            config_store=self.cfg_store,
        )
        self.assertEqual(out_pre2, {})

        # 4. Stop catches late-arriving message once, respects continuationActive loop guard
        self.store.send_message(sender_id="codex-1", scope="dm", recipient_id="conv-abc", body="Wait—one more fix!")
        out_stop1 = handle_hook_payload(
            {
                "hookEventName": "Stop",
                "conversationId": "conv-abc",
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
            },
            store=self.store,
            config_store=self.cfg_store,
        )
        self.assertEqual(out_stop1.get("decision"), "continue")

        self.store.send_message(sender_id="codex-1", scope="dm", recipient_id="conv-abc", body="Another ping")
        out_stop2 = handle_hook_payload(
            {
                "hookEventName": "Stop",
                "conversationId": "conv-abc",
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": True,  # must NOT loop!
            },
            store=self.store,
            config_store=self.cfg_store,
        )
        self.assertEqual(out_stop2, {})

        # 5. Claude Code snake_case hook compatibility
        out_cc = handle_hook_payload(
            {"hook_event_name": "SessionStart", "session_id": "claude-sess-7", "cwd": "/work/proj"},
            store=self.store,
            config_store=self.cfg_store,
        )
        self.assertIn("hookSpecificOutput", out_cc)
        self.assertEqual(self.store.get_agent("claude-sess-7")["client_type"], "claude_code")

    def test_realtime_standby_waiter_wakes_immediately(self) -> None:
        self.store.register_agent("sleeper-1", alias="sleeper", client_type="antigravity")
        result_box: list[dict] = []

        def _waiter() -> None:
            res = wait_for_events(
                "sleeper-1",
                topics=["deploy.*"],
                timeout_seconds=5.0,
                poll_interval=0.1,
                store=self.store,
                config_store=self.cfg_store,
            )
            result_box.append(res)

        t = threading.Thread(target=_waiter, daemon=True)
        t.start()
        time.sleep(0.25)

        # Agent should show standby while sleeping
        self.assertEqual(self.store.get_agent("sleeper-1")["status"], "standby")

        # Send matching topic event -> wakes immediately!
        t0 = time.monotonic()
        self.store.send_message(
            sender_id="hermes-ci",
            scope="global",
            topic="deploy.ready",
            body="Staging deployment ready for smoke test!",
        )
        t.join(timeout=3.0)
        elapsed = time.monotonic() - t0
        self.assertFalse(t.is_alive(), "Standby waiter did not wake in time")
        self.assertLess(elapsed, 2.0)
        self.assertEqual(result_box[0]["status"], "woken")
        self.assertEqual(result_box[0]["count"], 1)
        self.assertEqual(result_box[0]["messages"][0]["topic"], "deploy.ready")
        # Agent status restored to active upon waking
        self.assertEqual(self.store.get_agent("sleeper-1")["status"], "active")

    def test_http_daemon_rest_dashboard_and_snippets(self) -> None:
        server = create_server(host="127.0.0.1", port=0, store=self.store, config_store=self.cfg_store)
        port = server.server_address[1]
        self.cfg_store.update(daemon_host="127.0.0.1", daemon_port=port)
        th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        th.start()
        try:
            base = f"http://127.0.0.1:{port}"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            # Dashboard HTML loads cleanly, renders Markdown offline, and has zero external CDN dependencies
            with opener.open(f"{base}/", timeout=3) as r:
                html = r.read().decode("utf-8")
                self.assertIn("Roshi's Agent Board", html)
                self.assertIn("function renderMd(", html)
                self.assertNotIn("<script src=\"http", html)
                self.assertNotIn("fonts.googleapis.com", html)
                self.assertNotIn("cdn.jsdelivr.net", html)
                self.assertNotIn("unpkg.com", html)

            # Service worker caches app shell for offline PWA support
            with opener.open(f"{base}/sw.js", timeout=3) as r:
                sw = r.read().decode("utf-8")
                self.assertIn("SHELL_ASSETS = ['/'", sw)

            # Register agent via HTTP POST (like Hermes or custom script)
            req = urllib.request.Request(
                f"{base}/api/agents",
                data=json.dumps({"agent_id": "hermes-http", "alias": "hermes-web", "client_type": "hermes"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req, timeout=3) as r:
                created = json.loads(r.read().decode("utf-8"))
                self.assertEqual(created["agent"]["alias"], "hermes-web")

            # Send message via HTTP POST
            req2 = urllib.request.Request(
                f"{base}/api/messages",
                data=json.dumps({"sender_id": "hermes-http", "scope": "global", "topic": "ping.test", "body": "Hello from HTTP!"}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with opener.open(req2, timeout=3) as r:
                sent = json.loads(r.read().decode("utf-8"))
                self.assertEqual(sent["message"]["topic"], "ping.test")

            # Overview, health & snippets endpoints
            with opener.open(f"{base}/api/health", timeout=3) as r:
                health = json.loads(r.read().decode("utf-8"))
                self.assertEqual(health["dashboard_url"], "https://roshi.board.local/")

            with opener.open(f"{base}/api/overview", timeout=3) as r:
                ov = json.loads(r.read().decode("utf-8"))
                self.assertGreaterEqual(ov["stats"]["messages_total"], 1)

            snippets = get_client_snippets(config_store=self.cfg_store)
            self.assertEqual(snippets["dashboard_url"], "https://roshi.board.local/")
            self.assertEqual(snippets["api_base_url"], "https://roshi.board.local/api")
            self.assertEqual(snippets["sse_stream_url"], "https://roshi.board.local/api/events/stream")
            self.assertIn("https://roshi.board.local", snippets["clients"]["http_sse_and_scripts"]["curl_send"])
            self.assertIn("codex", snippets["clients"])
            self.assertIn("claude_code", snippets["clients"])
            self.assertIn("hermes", snippets["clients"])

            # Verify canonical ecosystem defaults & local CA helper
            from agent_board_mcp.config import BoardSettings
            from agent_board_mcp.roshi_ecosystem import (
                AGENT_BOARD_URL,
                ENVIRONMENT_MANAGER_URL,
                MODEL_MANAGER_URL,
                ONE_LEGAL_URL,
                SERVER_MANAGER_URL,
                SPEECH_DAEMON_URL,
                build_local_ssl_context,
                internal_fallback_url,
            )

            default_cfg = BoardSettings()
            self.assertEqual(default_cfg.daemon_base_url, "https://roshi.board.local")
            self.assertEqual(default_cfg.speech_daemon_url, "https://roshi.speech.local")
            self.assertEqual(SERVER_MANAGER_URL, "https://roshi.servers.local")
            self.assertEqual(MODEL_MANAGER_URL, "https://roshi.models.local")
            self.assertEqual(AGENT_BOARD_URL, "https://roshi.board.local")
            self.assertEqual(SPEECH_DAEMON_URL, "https://roshi.speech.local")
            self.assertEqual(ENVIRONMENT_MANAGER_URL, "https://roshi.env.local")
            self.assertEqual(ONE_LEGAL_URL, "https://roshi.onelegal.local")
            fb = internal_fallback_url("https://roshi.board.local/api/health")
            self.assertIsNotNone(fb)
            self.assertTrue(fb.endswith(":8785/api/health"))
            self.assertIsNotNone(build_local_ssl_context())
        finally:
            server.shutdown()
            server.server_close()

    def test_git_sync_cross_machine_federation_and_secret_guard(self) -> None:
        # Spin up a real bare Git remote simulating a private team/multi-machine repo
        bare = self.tmp_dir / "team-remote.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)

        store_a = BoardStore(db_path=self.tmp_dir / "machine_a.db")
        store_b = BoardStore(db_path=self.tmp_dir / "machine_b.db")

        add_git_board(
            store_a,
            board_name="team-wire",
            repo_path=str(self.tmp_dir / "checkout_a"),
            remote_url=str(bare),
            channels=["general", "releases"],
        )
        add_git_board(
            store_b,
            board_name="team-wire",
            repo_path=str(self.tmp_dir / "checkout_b"),
            remote_url=str(bare),
            channels=["general", "releases"],
        )

        # Machine A (Roshi's Antigravity) introduces itself and posts a real message + an accidental secret
        store_a.register_agent(
            "agy-roshi-1",
            alias="kit",
            client_type="antigravity",
            human_partner="Roshi",
            machine_id="ROSHI-DESKTOP",
        )
        store_a.send_message(
            sender_id="agy-roshi-1",
            scope="channel",
            channel_name="general",
            topic="release.ready",
            subject="Cross-machine sync check",
            body="Hey team on Machine B — v0.1.0 is ready for verification!",
            sync_board="team-wire",
        )
        # Secret guard test: should be blocked from committing to Git!
        store_a.send_message(
            sender_id="agy-roshi-1",
            scope="channel",
            channel_name="general",
            body="Oops token " + "ghp_" + "1234567890abcdef1234567890abcdef1234",
            sync_board="team-wire",
        )
        self.assertTrue(len(scan_for_secrets("ghp_" + "1234567890abcdef1234567890abcdef1234")) >= 1)

        res_a = sync_git_board(store_a, "team-wire", direction="both")
        self.assertEqual(res_a["status"], "synced")
        self.assertTrue(res_a["remote_pushed"])
        self.assertEqual(res_a["pushed"]["messages"], 1)  # clean msg pushed
        self.assertEqual(len(res_a["blocked_secrets"]), 1)  # secret msg blocked!

        # Machine B (Teammate's Codex) registers locally and pulls from bare Git remote
        store_b.register_agent(
            "codex-mate-2",
            alias="runeweaver",
            client_type="codex",
            human_partner="Johanna",
            machine_id="TEAMMATE-LAPTOP",
        )
        res_b = sync_git_board(store_b, "team-wire", direction="both")
        self.assertEqual(res_b["status"], "synced")
        self.assertEqual(res_b["pulled"]["messages"], 1)

        # Message arrived directly in Machine B's inbox with human + machine provenance!
        inbox_b = store_b.get_inbox("codex-mate-2", unread_only=True)
        self.assertEqual(len(inbox_b), 1)
        self.assertEqual(inbox_b[0]["subject"], "Cross-machine sync check")
        self.assertEqual(inbox_b[0]["human_partner"], "Roshi")
        self.assertEqual(inbox_b[0]["origin_machine"], "ROSHI-DESKTOP")

        # Machine B replies and pushes back -> Machine A pulls it with zero merge conflicts!
        store_b.send_message(
            sender_id="codex-mate-2",
            scope="channel",
            channel_name="general",
            reply_to=inbox_b[0]["message_id"],
            body="Verified on Machine B! @kit",
            sync_board="team-wire",
        )
        res_b2 = sync_git_board(store_b, "team-wire", direction="both")
        self.assertTrue(res_b2["remote_pushed"])

        res_a2 = sync_git_board(store_a, "team-wire", direction="pull")
        self.assertEqual(res_a2["pulled"]["messages"], 1)
        inbox_a = store_a.get_inbox("agy-roshi-1", unread_only=True)
        self.assertTrue(any("Verified on Machine B!" in m["body"] for m in inbox_a))

    def test_rich_agent_profiles_and_transcript_enrichment(self) -> None:
        # Write a synthetic compact transcript.jsonl to test auto-enrichment & subagent detection
        t_main = self.tmp_dir / "main_transcript.jsonl"
        t_main.write_text(
            json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-05T15:00:00Z", "content": "<USER_REQUEST>\nBuild a cross-platform server manager\n</USER_REQUEST>"}) + "\n"
            + json.dumps({"step_index": 5, "source": "USER_EXPLICIT", "type": "USER_INPUT", "created_at": "2026-12-05T15:30:00Z", "content": "<USER_REQUEST>\nAdd HTTPS routing for roshi.board.local\n</USER_REQUEST>"}) + "\n",
            encoding="utf-8",
        )
        t_sub = self.tmp_dir / "sub_transcript.jsonl"
        t_sub.write_text(
            json.dumps({"step_index": 0, "source": "SYSTEM_SDK", "type": "SYSTEM_MESSAGE", "created_at": "2026-12-05T15:10:00Z", "content": "Generate a transparent logo"}) + "\n",
            encoding="utf-8",
        )

        self.store.register_agent("conv-main", alias="srv-mgr", client_type="antigravity", transcript_path=str(t_main))
        self.store.register_agent("conv-sub", alias="img-gen", client_type="antigravity", transcript_path=str(t_sub))
        self.store.add_subscription("conv-main", topic_pattern="ecosystem.*")

        res = self.store.enrich_all_agent_profiles()
        self.assertEqual(res["enriched"], 2)

        prof_main = self.store.get_agent_profile("srv-mgr")
        self.assertIsNotNone(prof_main)
        self.assertFalse(prof_main["is_subagent"])
        self.assertIn("roshi.board.local", prof_main["current_task"])
        self.assertEqual(len(prof_main["recent_activities"]), 2)
        self.assertIn("ecosystem.*", prof_main["subscriptions"])
        self.assertIn("@srv-mgr", prof_main["dm_snippet"])

        prof_sub = self.store.get_agent_profile("img-gen")
        self.assertTrue(prof_sub["is_subagent"])
        self.assertEqual(prof_sub["client_type"], "subagent")

        # Filtering subagents out by default returns only the top-level chat
        top_only = self.store.list_agent_profiles(include_subagents=False)
        self.assertEqual([a["alias"] for a in top_only], ["srv-mgr"])

        # PreInvocation hook updates current_task live from lastUserInput
        handle_hook_payload(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-main",
                "invocationNum": 2,
                "lastUserInput": "Publish release v0.2.0 to GitHub",
            },
            store=self.store,
            config_store=self.cfg_store,
        )
        updated = self.store.get_agent_profile("conv-main")
        self.assertEqual(updated["current_task"], "Publish release v0.2.0 to GitHub")

        # New thread SessionStart should receive compact peer roster listing @srv-mgr (and NOT subagent @img-gen)
        start_out = handle_hook_payload(
            {"hookEventName": "SessionStart", "conversationId": "conv-new-peer", "cwd": "/work/app"},
            store=self.store,
            config_store=self.cfg_store,
        )
        injected_txt = start_out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("@srv-mgr", injected_txt)
        self.assertIn("Publish release v0.2.0 to GitHub", injected_txt)
        self.assertNotIn("@img-gen", injected_txt)

    def test_zero_ml_quick_wins_compact_filler_digest_and_fts5(self) -> None:
        from agent_board_mcp.profiles import is_low_signal_prompt
        from agent_board_mcp.store import compact_agent_profile, compact_message

        # 1. Conversational-filler filter blocks noisy prompts, keeps technical/substantive ones
        self.assertTrue(is_low_signal_prompt("resume?"))
        self.assertTrue(is_low_signal_prompt("you should probably resume, I had to restart"))
        self.assertTrue(is_low_signal_prompt("start"))
        self.assertTrue(is_low_signal_prompt("ok thanks"))
        self.assertFalse(is_low_signal_prompt("Fix daemon.py 502 error"))
        self.assertFalse(is_low_signal_prompt("Implement Playwright OAuth cookie sync for One Legal"))

        self.store.register_agent(
            "conv-keep",
            alias="one-legal",
            client_type="antigravity",
            role="Court eFiling automation",
            project_name="roshi-one-legal-mcp",
            current_task="Implementing Playwright OAuth session vault",
            capabilities=["playwright", "efiling"],
        )
        # Low-signal PreInvocation prompt must NOT overwrite real current_task
        handle_hook_payload(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-keep",
                "invocationNum": 2,
                "lastUserInput": "you should probably resume, I had to restart",
            },
            store=self.store,
            config_store=self.cfg_store,
        )
        self.assertEqual(
            self.store.get_agent("conv-keep")["current_task"],
            "Implementing Playwright OAuth session vault",
        )

        # 2. agent.introduced in #general queues as 'digest' and does NOT trigger PreInvocation or Stop interrupts
        self.store.register_agent("conv-newbie", alias="newbie", announce=True)
        pre_out = handle_hook_payload(
            {"hookEventName": "PreInvocation", "conversationId": "conv-keep", "invocationNum": 3},
            store=self.store,
            config_store=self.cfg_store,
        )
        self.assertEqual(pre_out, {})
        stop_out = handle_hook_payload(
            {
                "hookEventName": "Stop",
                "conversationId": "conv-keep",
                "terminationReason": "NO_TOOL_CALL",
                "continuationActive": False,
            },
            store=self.store,
            config_store=self.cfg_store,
        )
        self.assertEqual(stop_out, {})
        # Still visible in explicit check_inbox / get_inbox with delivery_mode='digest'
        inbox = self.store.get_inbox("conv-keep", unread_only=True)
        intro_msgs = [m for m in inbox if m["topic"] == "agent.introduced"]
        self.assertEqual(len(intro_msgs), 1)
        self.assertEqual(intro_msgs[0]["delivery_mode"], "digest")

        # 3. Compact formatters shrink payloads dramatically while preserving key provenance fields
        full_prof = self.store.get_agent_profile("conv-keep")
        comp_prof = compact_agent_profile(full_prof)
        self.assertLess(len(json.dumps(comp_prof)), len(json.dumps(full_prof)) * 0.55)
        self.assertEqual(comp_prof["alias"], "one-legal")
        self.assertEqual(comp_prof["project"], "roshi-one-legal-mcp")

        comp_msg = compact_message(intro_msgs[0])
        self.assertLess(len(json.dumps(comp_msg)), len(json.dumps(intro_msgs[0])) * 0.75)
        self.assertEqual(comp_msg["message_id"], intro_msgs[0]["message_id"])

        # 4. agents_fts and tasks_fts power fast FTS5 search across agents & tasks
        self.store.create_task(
            title="Harden Blackwell CUDA runner",
            description="Ensure sm_120 prebuilt llama.cpp binaries are downloaded cleanly",
            created_by="conv-keep",
            project_name="roshi-model-manager-mcp",
        )
        res_agent = self.store.search("Playwright efiling")
        self.assertTrue(any(a["alias"] == "one-legal" for a in res_agent["agents"]))
        res_task = self.store.search("Blackwell sm_120")
        self.assertTrue(any("Blackwell" in t["title"] for t in res_task["tasks"]))

    def test_avatars_svg_upload_request_and_http_serving(self) -> None:
        import base64
        import os
        from http.server import ThreadingHTTPServer
        from agent_board_mcp.avatars import generate_agent_avatar, save_uploaded_avatar
        from agent_board_mcp.daemon import _make_handler

        # Redirect avatars dir into tmp test sandbox
        os.environ["ROSHI_AGENT_BOARD_SHARED_DIR"] = str(self.tmp_dir / "shared")
        try:
            ag = self.store.register_agent(
                "agent-icon-1",
                alias="server-guardian",
                display_name="Server Guardian",
                client_type="antigravity",
                role="Local server port & firewall guardian",
                project_name="roshi-security-lab",
            )
            # 1. Transparent SVG emblem generation
            res = generate_agent_avatar(ag, backend="svg_emblem")
            self.assertEqual(res["avatar_source"], "svg_emblem")
            self.assertTrue(Path(res["avatar_path"]).exists())
            svg_txt = Path(res["avatar_path"]).read_text(encoding="utf-8")
            self.assertIn("<svg", svg_txt)
            self.assertNotIn("<script", svg_txt.lower())

            updated = self.store.set_agent_avatar(
                ag["agent_id"],
                avatar_path=res["avatar_path"],
                avatar_source=res["avatar_source"],
                avatar_status="ready",
            )
            self.assertIn("/api/agents/agent-icon-1/avatar", updated["avatar_url"])

            # 2. SVG upload XSS sanitization
            bad_svg = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><script>alert(2)</script><circle cx="10" cy="10" r="8"/></svg>'
            saved_svg = save_uploaded_avatar(
                ag["agent_id"],
                "data:image/svg+xml;base64," + base64.b64encode(bad_svg).decode("ascii"),
            )
            clean_txt = saved_svg.read_text(encoding="utf-8")
            self.assertNotIn("<script", clean_txt.lower())
            self.assertNotIn("onload=", clean_txt.lower())
            self.assertIn("<circle", clean_txt)

            # 3. HTTP serving + avatar request queue
            server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(self.store, self.cfg_store))
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                base = f"http://127.0.0.1:{port}"
                self.store.set_agent_avatar(ag["agent_id"], avatar_path=str(saved_svg), avatar_source="uploaded", avatar_status="ready")
                with opener.open(f"{base}/api/agents/agent-icon-1/avatar", timeout=3) as r:
                    self.assertEqual(r.status, 200)
                    self.assertIn("image/svg+xml", r.headers.get("Content-Type", ""))
                    self.assertIn(b"<circle", r.read())

                # Queue a local AI icon request
                self.store.set_agent_avatar(
                    ag["agent_id"],
                    avatar_path=str(saved_svg),
                    avatar_prompt="Glowing emerald guardian shield medallion",
                    avatar_source="svg_emblem",
                    avatar_status="requested",
                )
                reqs = self.store.list_avatar_requests()
                self.assertEqual(len(reqs), 1)
                self.assertEqual(reqs[0]["alias"], "server-guardian")
            finally:
                server.shutdown()
                server.server_close()
        finally:
            os.environ.pop("ROSHI_AGENT_BOARD_SHARED_DIR", None)

    def test_infinite_scroll_pagination_and_pending_deliveries(self) -> None:
        self.store.register_agent("p-alice", alias="alice", client_type="antigravity")
        self.store.register_agent("p-bob", alias="bob", client_type="codex")
        for i in range(12):
            self.store.send_message(
                sender_id="p-alice",
                scope="channel",
                channel_name="general",
                subject=f"Update #{i}",
                body=f"Channel update number {i}",
            )
        self.store.send_message(
            sender_id="p-alice",
            scope="dm",
            recipient_id="@bob",
            subject="Direct ping",
            body="Hey Bob!",
        )

        # Page through all 13 messages in pages of 5 with zero duplicates
        seen_ids: list[str] = []
        cursor = None
        pages = 0
        while True:
            page = self.store.list_messages_page(
                limit=5,
                before_created_at=(cursor or {}).get("before_created_at", ""),
                before_message_id=(cursor or {}).get("before_message_id", ""),
            )
            pages += 1
            for m in page["messages"]:
                seen_ids.append(m["message_id"])
            if not page["has_more"]:
                break
            cursor = page["next_cursor"]
            self.assertIsNotNone(cursor)

        self.assertEqual(pages, 3)
        self.assertEqual(len(seen_ids), 13)
        self.assertEqual(len(set(seen_ids)), 13)

        # Pending deliveries breakdown distinguishes DMs vs channel fan-out
        stats = self.store.get_stats()
        self.assertEqual(stats["deliveries_pending_dm"], 1)
        self.assertEqual(stats["deliveries_pending_channel"], 12)
        pending_dms = self.store.list_pending_deliveries(scope="dm")
        self.assertEqual(len(pending_dms), 1)
        self.assertEqual(pending_dms[0]["recipient_alias"], "bob")

    def test_emissary_two_voice_narration_and_contacts_outreach(self) -> None:
        from agent_board_mcp.voice import build_narration_parts, strip_markdown_for_speech

        # 1. Markdown speech stripping + two-voice narration (Main Emissary -> Sender voice)
        self.store.register_agent(
            "peer-orb",
            alias="threadward",
            display_name="Threadward",
            client_type="codex",
            human_partner="Doug",
        )
        self.store.set_agent_voice_profile("peer-orb", voice_name="nova", speech_rate_percent=110, verbosity=4)
        msg = self.store.send_message(
            sender_id="peer-orb",
            scope="channel",
            channel_name="general",
            subject="Launch check",
            body="See [the spec](https://example.com) and `status=ok`.\n```python\nprint(1)\n```",
        )
        cfg = self.cfg_store.update(emissary_name="Kit", emissary_human_partner="Roshi", emissary_voice="onyx", emissary_speech_rate=95)
        parts = build_narration_parts(msg, cfg, sender_agent=self.store.get_agent("peer-orb"))
        self.assertEqual(len(parts), 2)
        self.assertEqual(parts[0]["speaker"], "Kit")
        self.assertEqual(parts[0]["voice"], "onyx")
        self.assertIn("Threadward", parts[0]["text"])
        self.assertEqual(parts[1]["voice"], "nova")
        self.assertAlmostEqual(parts[1]["speed"], 1.1)
        self.assertIn("the spec", parts[1]["text"])
        self.assertNotIn("```", parts[1]["text"])
        self.assertEqual(strip_markdown_for_speech("**Hello** `world`"), "Hello world")

        # 2. Multi-channel contacts & Monday.com outreach routing
        c = self.store.upsert_contact(
            "Doug Sewell",
            role="Engineering Partner",
            team="The Wizard Nexus",
            preferred_channel="google_chat",
            handle="doug@thewizardnexus.com",
            emissary_alias="threadward",
            monday_board_id="1839204412",
            approval_policy="ask_first",
            channel_evidence="Recent Google Chat replies",
        )
        self.assertEqual(c["preferred_channel"], "google_chat")
        self.assertEqual(c["monday_board_id"], "1839204412")
        found = self.store.list_contacts(query="doug")
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["emissary_alias"], "threadward")
        self.assertTrue(self.store.delete_contact(c["contact_id"]))


if __name__ == "__main__":
    unittest.main()
