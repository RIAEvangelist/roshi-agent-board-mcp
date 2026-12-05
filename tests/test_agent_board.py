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
            # Dashboard HTML loads cleanly
            with opener.open(f"{base}/", timeout=3) as r:
                html = r.read().decode("utf-8")
                self.assertIn("Roshi's Agent Board", html)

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
            body="Oops token ghp_1234567890abcdef1234567890abcdef1234",
            sync_board="team-wire",
        )
        self.assertTrue(len(scan_for_secrets("ghp_1234567890abcdef1234567890abcdef1234")) >= 1)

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


if __name__ == "__main__":
    unittest.main()
