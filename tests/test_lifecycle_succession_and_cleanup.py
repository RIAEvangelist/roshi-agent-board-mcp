"""Tests for worker cleanup hardening, pagination, and 2-compaction successor rotation + graveyard retirement."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_board_mcp.config import ConfigStore
from agent_board_mcp.hooks import handle_hook_payload
from agent_board_mcp.lifecycle import (
    cleanup_ephemeral_threads,
    incarnate_worker,
    inspect_transcript_compactions,
    retire_thread_to_successor,
    rotate_bloated_threads,
    run_lifecycle_sweep,
)
from agent_board_mcp.store import BoardStore, utc_from_ts


def _write_fake_transcript(path: Path, *, checkpoints: int = 2, pad_bytes: int = 0) -> None:
    lines: list[dict] = [
        {"step_index": 1, "source": "USER", "type": "USER_INPUT", "content": "Initial standing mission prompt."},
        {"step_index": 2, "source": "MODEL", "type": "PLANNER_RESPONSE", "content": "Acknowledged mission and starting work."},
    ]
    step = 3
    for i in range(1, checkpoints + 1):
        lines.append(
            {
                "step_index": step,
                "source": "SYSTEM",
                "type": "CHECKPOINT",
                "status": "DONE",
                "created_at": f"2026-12-31T0{i}:00:00Z",
                "content": f"# Resuming from a compaction\nCheckpoint #{i} distilled knowledge: keep checking Sprint 30 and #twin-updates.",
            }
        )
        step += 1
        lines.append(
            {
                "step_index": step,
                "source": "USER",
                "type": "USER_INPUT",
                "content": f"Follow-up turn after checkpoint #{i}",
            }
        )
        step += 1
        lines.append(
            {
                "step_index": step,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": f"Completed step after checkpoint #{i} with artifact notes.",
            }
        )
        step += 1
    if pad_bytes > 0:
        lines.append(
            {
                "step_index": step,
                "source": "MODEL",
                "type": "GENERIC",
                "content": "x" * pad_bytes,
            }
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")


class LifecycleSuccessionAndCleanupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = BoardStore(self.root / "board.db")
        self.cfg_store = ConfigStore(self.root / "config.json")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_failed_delete_never_orphans_worker_and_retries_cleanly(self) -> None:
        with (
            patch("agent_board_mcp.lifecycle.is_conversation_service_available", return_value=True),
            patch("agent_board_mcp.lifecycle.create_antigravity_conversation", return_value={"conversation": {"id": "ag-w-retry"}}),
        ):
            w = incarnate_worker(
                self.store,
                self.cfg_store,
                title="Test Worker Retry",
                goal="Run a quick test",
                parent_agent_id="human",
            )
            self.assertEqual(w["status"], "incarnated")

        # Complete task & age worker past 30m idle
        self.store.update_task(w["linked_task_id"], actor_id="ag-w-retry", status="completed", result_summary="Done")
        ago_2h = utc_from_ts(time.time() - 7200)
        with self.store._connect() as conn:
            conn.execute("UPDATE agents SET last_seen_at = ?, status = 'idle' WHERE agent_id = 'ag-w-retry'", (ago_2h,))

        # Bridge throws connection refused -> MUST NOT mark expired_worker or purge!
        with (
            patch("agent_board_mcp.lifecycle.is_conversation_service_available", return_value=True),
            patch("agent_board_mcp.lifecycle.get_antigravity_conversation", return_value={"id": "ag-w-retry", "annotations": {"title": "🤖 Test Worker Retry"}, "state": {"runState": "RUN_STATE_IDLE", "updateTime": ago_2h}}),
            patch("agent_board_mcp.lifecycle.list_antigravity_conversations", return_value={"conversations": []}),
            patch("agent_board_mcp.lifecycle.delete_antigravity_conversation", side_effect=ConnectionRefusedError("port closed")),
        ):
            res_fail = cleanup_ephemeral_threads(self.store, self.cfg_store, dry_run=False, purge_expired_rows=True)
        self.assertEqual(res_fail["ephemeral_workers_cleaned"], [])
        self.assertEqual(len(res_fail["delete_errors"]), 1)
        still_there = self.store.get_agent("ag-w-retry")
        self.assertIsNotNone(still_there)
        self.assertEqual(still_there["lifecycle_state"], "ephemeral_worker")

        # Once bridge recovers, retry deletes & cleans up cleanly!
        deleted: list[str] = []
        with (
            patch("agent_board_mcp.lifecycle.is_conversation_service_available", return_value=True),
            patch("agent_board_mcp.lifecycle.get_antigravity_conversation", return_value={"id": "ag-w-retry", "annotations": {"title": "🤖 Test Worker Retry"}, "state": {"runState": "RUN_STATE_IDLE", "updateTime": ago_2h}}),
            patch("agent_board_mcp.lifecycle.list_antigravity_conversations", return_value={"conversations": []}),
            patch("agent_board_mcp.lifecycle.delete_antigravity_conversation", side_effect=lambda cid: deleted.append(cid) or {}),
        ):
            res_ok = cleanup_ephemeral_threads(self.store, self.cfg_store, dry_run=False, purge_expired_rows=True)
        self.assertEqual(deleted, ["ag-w-retry"])
        self.assertEqual(len(res_ok["ephemeral_workers_cleaned"]), 1)
        self.assertIsNone(self.store.get_agent("ag-w-retry"))

    def test_orphaned_sidebar_workers_reconciled_across_pages(self) -> None:
        ago_3h = utc_from_ts(time.time() - 10800)
        page1 = {
            "conversations": [
                {"id": "orphan-w-1", "annotations": {"title": "🤖 Orphaned Task 1", "starred": False}, "state": {"runState": "RUN_STATE_IDLE", "updateTime": ago_3h}},
                {"id": "starred-w-keep", "annotations": {"title": "🤖 Starred Keep", "starred": True}, "state": {"runState": "RUN_STATE_IDLE", "updateTime": ago_3h}},
            ],
            "nextPageToken": "p2",
        }
        page2 = {
            "conversations": [
                {"id": "orphan-w-2", "annotations": {"title": "🤖 Orphaned Task 2", "starred": False}, "state": {"runState": "RUN_STATE_IDLE", "updateTime": ago_3h}},
                {"id": "running-w-keep", "annotations": {"title": "🤖 Running Worker", "starred": False}, "state": {"runState": "RUN_STATE_RUNNING", "updateTime": ago_3h}},
            ],
            "nextPageToken": "",
        }
        deleted: list[str] = []

        def _fake_list(**kwargs):
            return page2 if kwargs.get("page_token") == "p2" else page1

        with (
            patch("agent_board_mcp.lifecycle.is_conversation_service_available", return_value=True),
            patch("agent_board_mcp.lifecycle.list_antigravity_conversations", side_effect=_fake_list),
            patch("agent_board_mcp.lifecycle.delete_antigravity_conversation", side_effect=lambda cid: deleted.append(cid) or {}),
        ):
            res = cleanup_ephemeral_threads(self.store, self.cfg_store, dry_run=False, reconcile_sidebar_orphans=True)

        self.assertEqual(sorted(deleted), ["orphan-w-1", "orphan-w-2"])
        self.assertEqual(len(res["orphaned_sidebar_workers_cleaned"]), 2)
        self.assertIsNotNone(self.store.get_resource("worker-digest:orphan-w-1"))
        self.assertIsNotNone(self.store.get_resource("worker-digest:orphan-w-2"))

    def test_stale_abandoned_worker_task_auto_closes_after_24h(self) -> None:
        with (
            patch("agent_board_mcp.lifecycle.is_conversation_service_available", return_value=True),
            patch("agent_board_mcp.lifecycle.create_antigravity_conversation", return_value={"conversation": {"id": "ag-w-stale"}}),
        ):
            w = incarnate_worker(
                self.store,
                self.cfg_store,
                title="Abandoned Worker",
                goal="Forgot to close task",
                parent_agent_id="human",
            )

        # Leave task in_progress, age worker 30 hours (>24h default)
        ago_30h = utc_from_ts(time.time() - 30 * 3600)
        with self.store._connect() as conn:
            conn.execute("UPDATE agents SET last_seen_at = ?, status = 'idle' WHERE agent_id = 'ag-w-stale'", (ago_30h,))

        deleted: list[str] = []
        with (
            patch("agent_board_mcp.lifecycle.is_conversation_service_available", return_value=True),
            patch("agent_board_mcp.lifecycle.get_antigravity_conversation", return_value={"id": "ag-w-stale", "annotations": {"title": "🤖 Abandoned Worker"}, "state": {"runState": "RUN_STATE_IDLE", "updateTime": ago_30h}}),
            patch("agent_board_mcp.lifecycle.list_antigravity_conversations", return_value={"conversations": []}),
            patch("agent_board_mcp.lifecycle.delete_antigravity_conversation", side_effect=lambda cid: deleted.append(cid) or {}),
        ):
            res = cleanup_ephemeral_threads(self.store, self.cfg_store, dry_run=False, reconcile_sidebar_orphans=True)

        self.assertEqual(deleted, ["ag-w-stale"])
        self.assertIn(w["linked_task_id"], res["stale_worker_tasks_closed"])
        t_after = next(t for t in self.store.list_tasks(limit=50) if t["task_id"] == w["linked_task_id"])
        self.assertEqual(t_after["status"], "completed")

    def test_two_compaction_successor_rotation_and_graveyard_retirement(self) -> None:
        t_low = self.root / "low" / "transcript.jsonl"
        t_high = self.root / "high" / "transcript.jsonl"
        t_dormant = self.root / "dormant" / "transcript.jsonl"
        _write_fake_transcript(t_low, checkpoints=1)
        _write_fake_transcript(t_high, checkpoints=2, pad_bytes=70000)
        _write_fake_transcript(t_dormant, checkpoints=5)

        self.assertEqual(inspect_transcript_compactions(str(t_low))["compaction_count"], 1)
        c_high = inspect_transcript_compactions(str(t_high))
        self.assertEqual(c_high["compaction_count"], 2)
        self.assertIn("Checkpoint #2 distilled knowledge", c_high["last_checkpoint_content"])

        # Register 3 threads: 1-compaction recent, 2-compaction starred standby (custom alias), 5-compaction dormant (10 days old)
        self.store.register_agent("ag-low", client_type="antigravity", status="idle", transcript_path=str(t_low))
        self.store.register_agent(
            "ag-giant",
            alias="kit-hourly",
            display_name="★ Kit Hourly Comms Check",
            client_type="antigravity",
            model_name="gemini-4-hydrogen-tiered-high",
            status="standby",
            reachability="standby_listener",
            transcript_path=str(t_high),
        )
        self.store.update_agent_lifecycle("ag-giant", protected=True, lifecycle_state="starred", thread_title="★ Kit Hourly Comms Check")
        self.store.join_channel("twin-updates", "ag-giant")
        self.store.add_subscription("ag-giant", topic_pattern="qa.*", delivery_mode="standby_wake")
        open_task = self.store.create_task(title="Standing Comms Check", created_by="human", assigned_to="ag-giant")
        self.store.register_agent("peer-sender", alias="rowan", client_type="antigravity", status="idle")
        self.store.send_message(sender_id="peer-sender", scope="dm", recipient_id="ag-giant", subject="Ping", body="Check Sprint 30")

        # Dormant standby from 10 days ago (even with recent last_seen_at bump!) must NOT be auto-resurrected!
        self.store.register_agent("ag-dormant", client_type="antigravity", status="standby", transcript_path=str(t_dormant))
        ago_10d = utc_from_ts(time.time() - 10 * 86400)
        import os as _os
        _os.utime(t_dormant, (time.time() - 10 * 86400, time.time() - 10 * 86400))
        with self.store._connect() as conn:
            conn.execute("UPDATE agents SET last_seen_at = ? WHERE agent_id = 'ag-dormant'", (ago_10d,))

        # 1. Hook advisory triggers ONCE on PreInvocation when compaction_count >= 2
        hook_out_1 = handle_hook_payload(
            {"hookEventName": "PreInvocation", "conversationId": "ag-giant", "invocationNum": 2, "transcriptPath": str(t_high)},
            store=self.store,
            config_store=self.cfg_store,
        )
        injected_1 = hook_out_1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("CONTEXT SUCCESSION RECOMMENDED", injected_1)
        self.assertIn("2 context compactions", injected_1)
        # Second invocation at same count does not re-spam the advisory
        hook_out_2 = handle_hook_payload(
            {"hookEventName": "PreInvocation", "conversationId": "ag-giant", "invocationNum": 3, "transcriptPath": str(t_high)},
            store=self.store,
            config_store=self.cfg_store,
        )
        self.assertEqual(hook_out_2, {})

        # 2. Below threshold refuses without force
        below = retire_thread_to_successor(self.store, self.cfg_store, "ag-low")
        self.assertEqual(below["status"], "below_threshold")

        # 3. Auto rotation rotates ONLY ag-giant (skips ag-low <2 and ag-dormant >24h idle)
        created_prompts: list[dict] = []
        updated_calls: list[tuple[str, dict]] = []

        def _fake_create(**kwargs):
            created_prompts.append(kwargs)
            return {"conversation": {"id": "ag-giant-gen2"}}

        def _fake_update(cid, **kwargs):
            updated_calls.append((cid, kwargs))
            return {}

        def _fake_get(cid):
            return {
                "id": cid,
                "metadata": {"projectId": "proj-1"},
                "annotations": {"title": "★ Kit Hourly Comms Check", "starred": True, "archived": False},
                "state": {"runState": "RUN_STATE_IDLE"},
            }

        with (
            patch("agent_board_mcp.lifecycle.is_conversation_service_available", return_value=True),
            patch("agent_board_mcp.lifecycle.get_antigravity_conversation", side_effect=_fake_get),
            patch("agent_board_mcp.lifecycle.create_antigravity_conversation", side_effect=_fake_create),
            patch("agent_board_mcp.lifecycle.update_antigravity_conversation", side_effect=_fake_update),
        ):
            rot = rotate_bloated_threads(self.store, self.cfg_store, dry_run=False)

        self.assertEqual(rot["rotated_count"], 1)
        r0 = rot["rotated"][0]
        self.assertEqual(r0["predecessor_id"], "ag-giant")
        self.assertEqual(r0["successor_id"], "ag-giant-gen2")
        self.assertEqual(r0["generation"], 2)
        self.assertTrue(r0["inherit_star"])
        self.assertEqual(r0["transfers"]["alias_transferred"], "kit-hourly")
        self.assertGreaterEqual(r0["transfers"]["channels_transferred"], 1)
        self.assertEqual(r0["transfers"]["subscriptions_transferred"], 1)
        self.assertEqual(r0["transfers"]["tasks_transferred"], 1)
        self.assertGreaterEqual(r0["transfers"]["unread_dms_transferred"], 1)

        # Prompt embeds checkpoint knowledge + post-checkpoint turns + transcript path
        self.assertIn("Checkpoint #2 distilled knowledge", created_prompts[0]["prompt_text"])
        self.assertIn("Completed step after checkpoint #2", created_prompts[0]["prompt_text"])
        self.assertIn("successor-brief:ag-giant", created_prompts[0]["prompt_text"])
        self.assertIsNotNone(self.store.get_resource("successor-brief:ag-giant"))

        # Predecessor retired cleanly to graveyard (💀 + archived + unstarred)
        old_ag = self.store.get_agent("ag-giant")
        self.assertEqual(old_ag["lifecycle_state"], "retired_to_graveyard")
        self.assertEqual(old_ag["status"], "archived")
        self.assertFalse(old_ag["protected"])
        self.assertTrue(old_ag["thread_title"].startswith("💀"))
        self.assertTrue(any(cid == "ag-giant" and kw.get("archived") is True and kw.get("starred") is False for cid, kw in updated_calls))

        # Successor inherited custom @kit-hourly alias, star protection, and open task
        new_ag = self.store.get_agent("ag-giant-gen2")
        self.assertEqual(new_ag["alias"], "kit-hourly")
        self.assertTrue(new_ag["protected"])
        t_moved = next(t for t in self.store.list_tasks(limit=50) if t["task_id"] == open_task["task_id"])
        self.assertEqual(t_moved["assigned_to"], "ag-giant-gen2")

        # After 4h badge expiry, successor settles to ★ permanent (NOT deleted as ephemeral!)
        past_4h = utc_from_ts(time.time() - 4 * 3600)
        self.store.update_agent_lifecycle("ag-giant-gen2", reincarnated_at=past_4h)
        deleted_check: list[str] = []
        with (
            patch("agent_board_mcp.lifecycle.is_conversation_service_available", return_value=True),
            patch("agent_board_mcp.lifecycle.get_antigravity_conversation", return_value={"id": "ag-giant-gen2", "annotations": {"title": "🔥 Kit Hourly Comms Check", "starred": True}, "state": {"runState": "RUN_STATE_IDLE"}}),
            patch("agent_board_mcp.lifecycle.list_antigravity_conversations", return_value={"conversations": []}),
            patch("agent_board_mcp.lifecycle.update_antigravity_conversation", side_effect=_fake_update),
            patch("agent_board_mcp.lifecycle.delete_antigravity_conversation", side_effect=lambda cid: deleted_check.append(cid) or {}),
        ):
            cl = cleanup_ephemeral_threads(self.store, self.cfg_store, dry_run=False)
        self.assertEqual(deleted_check, [])
        self.assertEqual(len(cl["phoenix_badges_cleared"]), 1)
        settled = self.store.get_agent("ag-giant-gen2")
        self.assertEqual(settled["lifecycle_state"], "starred")
        self.assertTrue(settled["thread_title"].startswith("★"))

    def test_sweep_sees_agents_beyond_500_row_limit(self) -> None:
        self.cfg_store.update(rotating_archival_enabled=True, archive_mark_after_days=28.0, auto_rotate_bloated_context=False)
        # Seed 1 very old agent + 510 newer agents
        ago_40d = utc_from_ts(time.time() - 40 * 86400)
        now_iso = utc_from_ts(time.time())
        with self.store._connect() as conn:
            conn.execute(
                """
                INSERT INTO agents (agent_id, alias, display_name, client_type, status, reachability, created_at, last_seen_at)
                VALUES ('ag-very-old', 'ag-very-old', 'Very Old Thread', 'antigravity', 'idle', 'hook_active', ?, ?)
                """,
                (ago_40d, ago_40d),
            )
            conn.executemany(
                """
                INSERT INTO agents (agent_id, alias, display_name, client_type, status, reachability, created_at, last_seen_at)
                VALUES (?, ?, ?, 'antigravity', 'idle', 'hook_active', ?, ?)
                """,
                [(f"ag-new-{i}", f"ag-new-{i}", f"New {i}", now_iso, now_iso) for i in range(510)],
            )

        with (
            patch("agent_board_mcp.lifecycle.is_conversation_service_available", return_value=True),
            patch("agent_board_mcp.lifecycle.list_antigravity_conversations", return_value={"conversations": []}),
            patch("agent_board_mcp.lifecycle.get_antigravity_conversation", return_value={"id": "ag-very-old", "annotations": {"title": "Very Old Thread"}, "state": {"runState": "RUN_STATE_IDLE", "updateTime": ago_40d}}),
            patch("agent_board_mcp.lifecycle.update_antigravity_conversation", return_value={}),
        ):
            sw = run_lifecycle_sweep(self.store, self.cfg_store, dry_run=False)

        self.assertEqual([x["agent_id"] for x in sw["marked_for_archive"]], ["ag-very-old"])


if __name__ == "__main__":
    unittest.main()
