from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from unittest.mock import patch

from agent_board_mcp import server as board_server
from agent_board_mcp.config import ConfigStore
from agent_board_mcp.daemon import create_server
from agent_board_mcp.lifecycle import (
    BLOCKED_ASK_QUESTION_NOTE,
    detect_interrupted_threads,
    recover_interrupted_threads,
    run_ack_sla_watchdog,
)
from agent_board_mcp.store import BoardStore, utc_from_ts


def _make_env(tmp_path: Path) -> tuple[BoardStore, ConfigStore]:
    store = BoardStore(db_path=tmp_path / "board.db")
    cfg_store = ConfigStore(path=tmp_path / "config.json")
    return store, cfg_store


def test_running_fresh_update_time_not_flagged(tmp_path: Path) -> None:
    store, cfg_store = _make_env(tmp_path)
    local_host = socket.gethostname()
    store.register_agent("ag-sender", alias="sender-1", client_type="antigravity", status="active", machine_id=local_host)
    store.register_agent("ag-healthy-run", alias="healthy-runner", client_type="antigravity", status="active", machine_id=local_host)

    msg = store.send_message(
        sender_id="ag-sender",
        scope="dm",
        recipient_id="ag-healthy-run",
        subject="Continue build",
        body="Please finish step 2.",
        priority="urgent",
        require_ack=True,
        origin_machine=local_host,
    )
    ago_150s = utc_from_ts(time.time() - 150.0)
    fresh_5s = utc_from_ts(time.time() - 5.0)
    with store._connect() as conn:
        conn.execute(
            "UPDATE message_deliveries SET created_at = ?, state = 'delivered', delivered_at = ? WHERE message_id = ?",
            (ago_150s, ago_150s, msg["message_id"]),
        )
        conn.execute("UPDATE agents SET last_seen_at = ? WHERE agent_id = ?", (ago_150s, "ag-healthy-run"))

    conv = {
        "id": "ag-healthy-run",
        "metadata": {"projectId": "proj-1"},
        "annotations": {"title": "Healthy Runner"},
        "state": {"runState": "RUN_STATE_RUNNING", "updateTime": fresh_5s},
    }
    with (
        patch("agent_board_mcp.lifecycle.is_conversation_service_available", return_value=True),
        patch("agent_board_mcp.lifecycle.get_antigravity_conversation", return_value=conv),
        patch("agent_board_mcp.lifecycle.create_antigravity_conversation", side_effect=AssertionError("Must not spawn for fresh running thread")),
    ):
        cands = detect_interrupted_threads(store, cfg_store)
        assert "ag-healthy-run" not in {c["agent_id"] for c in cands}

        wd = run_ack_sla_watchdog(store, cfg_store, dry_run=False)
        assert wd["escalated_count"] == 0
        assert any(s["agent_id"] == "ag-healthy-run" and s["reason"] == "running_fresh_update_time" for s in wd["skipped"])


def test_running_stale_update_time_delivered_require_ack_spawns_once_and_idempotent(tmp_path: Path) -> None:
    store, cfg_store = _make_env(tmp_path)
    local_host = socket.gethostname()
    store.register_agent("ag-sender", alias="sender-1", client_type="antigravity", status="active", machine_id=local_host)
    store.register_agent(
        "ag-frozen-modal",
        alias="frozen-modal",
        display_name="QA Worker",
        client_type="antigravity",
        status="active",
        machine_id=local_host,
        workspace_path="C:/work/board",
        project_name="roshi-agent-board-mcp",
    )

    msg = store.send_message(
        sender_id="ag-sender",
        scope="dm",
        recipient_id="ag-frozen-modal",
        subject="[Q-001] Roshi Answered",
        body="Proceed with origin/qa push and verify pytest.",
        priority="urgent",
        require_ack=True,
        origin_machine=local_host,
        metadata={"question_id": "Q-001", "repo": "RIAEvangelist/roshi-agent-board-mcp", "branch": "qa"},
    )
    ago_180s = utc_from_ts(time.time() - 180.0)
    stale_200s = utc_from_ts(time.time() - 200.0)
    with store._connect() as conn:
        # Simulate hooks.py:266 marking injected message as 'delivered' without ACK
        conn.execute(
            "UPDATE message_deliveries SET created_at = ?, state = 'delivered', delivered_at = ? WHERE message_id = ?",
            (ago_180s, ago_180s, msg["message_id"]),
        )
        conn.execute("UPDATE agents SET last_seen_at = ? WHERE agent_id = ?", (ago_180s, "ag-frozen-modal"))

    spawned_prompts: list[str] = []
    spawn_lock = threading.Lock()

    def _slow_create(**kwargs):
        time.sleep(0.08)
        with spawn_lock:
            idx = len(spawned_prompts) + 1
            spawned_prompts.append(kwargs["prompt_text"])
            return {"conversation": {"id": f"ag-escalation-{idx}"}}

    conv_frozen = {
        "id": "ag-frozen-modal",
        "metadata": {"projectId": "proj-qa"},
        "annotations": {"title": "QA Worker"},
        "state": {"runState": "RUN_STATE_RUNNING", "updateTime": stale_200s},
    }

    with (
        patch("agent_board_mcp.lifecycle.is_conversation_service_available", return_value=True),
        patch("agent_board_mcp.lifecycle.get_antigravity_conversation", return_value=conv_frozen),
        patch("agent_board_mcp.lifecycle.create_antigravity_conversation", side_effect=_slow_create),
    ):
        # 1. detect_interrupted_threads classifies as ui_blocked instead of blindly skipping RUN_STATE_RUNNING!
        cands = detect_interrupted_threads(store, cfg_store)
        cand_map = {c["agent_id"]: c for c in cands}
        assert "ag-frozen-modal" in cand_map
        frozen_cand = cand_map["ag-frozen-modal"]
        assert frozen_cand["blocked_classification"] == "ui_blocked"
        assert "ui_blocked_require_ack_sla" in frozen_cand["signals"]
        assert frozen_cand["can_auto_recover"] is True

        # 2. 5 concurrent watchdog sweeps racing MUST spawn ONLY ONE continuation!
        results: list[dict] = []
        threads = [
            threading.Thread(target=lambda: results.append(run_ack_sla_watchdog(store, cfg_store, dry_run=False)))
            for _ in range(5)
        ]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=5.0)

        assert len(spawned_prompts) == 1
        total_escalated = sum(r.get("escalated_count", 0) for r in results)
        assert total_escalated == 1
        prompt = spawned_prompts[0]
        assert BLOCKED_ASK_QUESTION_NOTE in prompt
        assert "Proceed with origin/qa push and verify pytest." in prompt
        assert "RIAEvangelist/roshi-agent-board-mcp" in prompt
        assert "Q-001" in prompt

        # 3. Subsequent watchdog & detect_interrupted_threads passes produce ZERO duplicate spawns!
        wd2 = run_ack_sla_watchdog(store, cfg_store, dry_run=False)
        assert wd2["escalated_count"] == 0
        cands2 = detect_interrupted_threads(store, cfg_store)
        assert "ag-frozen-modal" not in {c["agent_id"] for c in cands2}

        # Verify delivery was stamped with ack_sla_escalated_at and escalation_successor_id
        with store._connect() as conn:
            drow = conn.execute(
                "SELECT ack_sla_escalated_at, escalation_successor_id FROM message_deliveries WHERE message_id = ?",
                (msg["message_id"],),
            ).fetchone()
        assert drow["ack_sla_escalated_at"] != ""
        assert drow["escalation_successor_id"] == "ag-escalation-1"


def test_cross_machine_thread_never_spawned_locally(tmp_path: Path) -> None:
    store, cfg_store = _make_env(tmp_path)
    remote_host = "ERTX-REMOTE-BOX"
    assert remote_host != socket.gethostname()

    store.register_agent("ag-remote-sender", alias="remote-sender", client_type="antigravity", status="active", machine_id=remote_host)
    store.register_agent(
        "ag-remote-frozen",
        alias="remote-frozen",
        client_type="antigravity",
        status="active",
        machine_id=remote_host,
        metadata={"git_sync_remote": True},
    )
    # Also test a local recipient receiving a message whose origin_machine is remote_host
    store.register_agent("ag-local-target", alias="local-target", client_type="antigravity", status="active", machine_id=socket.gethostname())

    m_remote = store.send_message(
        sender_id="ag-remote-sender",
        scope="dm",
        recipient_id="ag-remote-frozen",
        subject="Remote task",
        body="Remote ask_question deadlock",
        priority="urgent",
        require_ack=True,
        origin_machine=remote_host,
    )
    m_cross = store.send_message(
        sender_id="ag-remote-sender",
        scope="dm",
        recipient_id="ag-local-target",
        subject="Cross-host msg",
        body="From ERTX",
        priority="urgent",
        require_ack=True,
        origin_machine=remote_host,
    )
    ago_200s = utc_from_ts(time.time() - 200.0)
    with store._connect() as conn:
        conn.execute(
            "UPDATE message_deliveries SET created_at = ?, state = 'pending' WHERE message_id IN (?, ?)",
            (ago_200s, m_remote["message_id"], m_cross["message_id"]),
        )
        conn.execute("UPDATE agents SET last_seen_at = ? WHERE agent_id IN ('ag-remote-frozen', 'ag-local-target')", (ago_200s,))

    conv_stale = {
        "id": "ag-remote-frozen",
        "metadata": {"projectId": "p1"},
        "annotations": {"title": "Remote Frozen"},
        "state": {"runState": "RUN_STATE_RUNNING", "updateTime": ago_200s},
    }
    with (
        patch("agent_board_mcp.lifecycle.is_conversation_service_available", return_value=True),
        patch("agent_board_mcp.lifecycle.get_antigravity_conversation", return_value=conv_stale),
        patch("agent_board_mcp.lifecycle.create_antigravity_conversation", side_effect=AssertionError("Cross-machine thread MUST NEVER spawn locally!")),
    ):
        wd = run_ack_sla_watchdog(store, cfg_store, dry_run=False)
        assert wd["escalated_count"] == 0
        cross_reasons = {s["agent_id"]: s["reason"] for s in wd["skipped"]}
        assert cross_reasons.get("ag-remote-frozen") == "cross_machine_boundary"
        assert cross_reasons.get("ag-local-target") == "cross_machine_boundary"

        cands = detect_interrupted_threads(store, cfg_store)
        for c in cands:
            if c["agent_id"] in ("ag-remote-frozen", "ag-local-target"):
                assert c["can_auto_recover"] is False
        rec = recover_interrupted_threads(store, cfg_store, dry_run=False)
        assert rec["recovered_count"] == 0


def test_http_and_mcp_ack_watchdog_endpoints(tmp_path: Path) -> None:
    store, cfg_store = _make_env(tmp_path)
    srv = create_server(host="127.0.0.1", port=0, store=store, config_store=cfg_store)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/lifecycle/ack-watchdog", timeout=5.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        assert data["status"] == "dry_run"
        assert data["sla_seconds"] == 90.0

        with (
            patch.object(board_server, "store", store),
            patch.object(board_server, "config_store", cfg_store),
        ):
            mcp_res = board_server.manage_thread_lifecycle(action="ack_watchdog", dry_run=True)
        assert mcp_res["status"] == "dry_run"
    finally:
        srv.shutdown()
        srv.server_close()
