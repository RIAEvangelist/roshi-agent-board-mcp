"""Comprehensive tests for Local-Only / Intranet (LAN) hosting in Roshi's Agent Board MCP."""

from __future__ import annotations

import http.client
import json
import threading
from pathlib import Path
from typing import Any

import pytest

from agent_board_mcp.cli import main as cli_main
from agent_board_mcp.config import ConfigStore
from agent_board_mcp.daemon import DASHBOARD_HTML, create_server
from agent_board_mcp.hosting import (
    detect_lan_ipv4_addresses,
    get_hosting_info,
    is_loopback_address,
    is_request_loopback,
    is_rfc1918_ipv4,
    load_hosting_config,
    mask_token,
    set_hosting_mode,
)
from agent_board_mcp.server import manage_hosting as mcp_manage_hosting
from agent_board_mcp.store import BoardStore


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate every test from host ~/.roshi-agent-board-mcp and live Server Manager."""
    monkeypatch.setenv("ROSHI_AGENT_BOARD_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("ROSHI_AGENT_BOARD_SHARED_DIR", str(tmp_path / "shared"))
    monkeypatch.delenv("ROSHI_AGENT_BOARD_DB", raising=False)
    monkeypatch.setattr("agent_board_mcp.hosting.notify_server_manager", lambda **kwargs: False)


def _http_req(
    port: int,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any], str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        hdrs = dict(headers or {})
        raw_body: bytes | None = None
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw_body, headers=hdrs)
        resp = conn.getresponse()
        text = resp.read().decode("utf-8")
        try:
            data = json.loads(text)
        except Exception:
            data = {}
        return resp.status, data, text
    finally:
        conn.close()


def _start_test_server(tmp_path: Path):
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    store = BoardStore(db_path=state_dir / "board.db")
    cs = ConfigStore(path=state_dir / "config.json")
    srv = create_server(host="127.0.0.1", port=0, store=store, config_store=cs)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, port, cs


def test_hosting_helpers_and_rfc1918_detection() -> None:
    assert is_rfc1918_ipv4("192.168.0.10") is True
    assert is_rfc1918_ipv4("10.1.2.3") is True
    assert is_rfc1918_ipv4("172.20.5.6") is True
    assert is_rfc1918_ipv4("172.15.0.1") is False
    assert is_rfc1918_ipv4("127.0.0.1") is False
    assert is_rfc1918_ipv4("169.254.12.34") is False
    assert is_rfc1918_ipv4("1.1.1.1") is False

    lan_ips = detect_lan_ipv4_addresses()
    assert isinstance(lan_ips, list)
    for ip in lan_ips:
        assert is_rfc1918_ipv4(ip)

    assert is_loopback_address("127.0.0.1") is True
    assert is_loopback_address("::1") is True
    assert is_loopback_address("::ffff:127.0.0.1") is True
    assert is_loopback_address("10.0.0.5") is False

    assert is_request_loopback("127.0.0.1", {}) is True
    assert is_request_loopback("127.0.0.1", {"X-Forwarded-For": "192.168.1.44"}) is False
    assert is_request_loopback("127.0.0.1", {"X-Real-IP": "10.0.0.8"}) is False
    assert is_request_loopback("192.168.1.44", {}) is False

    assert mask_token("") == ""
    assert mask_token("rsh_1234567890abcdef") == "rsh_...cdef"


def test_hosting_mode_persistence_sync_and_secret_masking(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    cs = ConfigStore(path=state_dir / "config.json")
    monkeypatch.setattr("agent_board_mcp.hosting.detect_lan_ipv4_addresses", lambda: ["192.168.1.77"])

    synced_calls: list[dict[str, Any]] = []

    def _fake_notify(*, mode: str, bind_host: str, port: int) -> bool:
        synced_calls.append({"mode": mode, "bind_host": bind_host, "port": port})
        return True

    monkeypatch.setattr("agent_board_mcp.hosting.notify_server_manager", _fake_notify)

    # Default state is strictly local_only
    info0 = get_hosting_info(state_dir=state_dir, config_store=cs)
    assert info0["service"] == "board"
    assert info0["mode"] == "local_only"
    assert info0["intranet_enabled"] is False
    assert info0["canonical_url"] == "https://roshi.board.local/"
    assert info0["intranet_urls"] == []
    assert info0["token_configured"] is False
    assert "bearer_token" not in info0

    # Enable intranet -> generates rsh_ token, syncs ConfigStore, notifies Server Manager
    info1 = set_hosting_mode(mode="intranet", require_auth=True, state_dir=state_dir, config_store=cs)
    assert info1["mode"] == "intranet"
    assert info1["intranet_enabled"] is True
    assert info1["bind_host"] == "0.0.0.0"
    assert info1["auth_required"] is True
    assert info1["token_configured"] is True
    assert info1["token_preview"].startswith("rsh_...")
    assert info1["server_manager_synced"] is True
    assert info1["intranet_urls"] == ["https://roshi.board.local/", "http://192.168.1.77:8785/"]
    assert "bearer_token" not in info1
    assert synced_calls[-1] == {"mode": "intranet", "bind_host": "0.0.0.0", "port": 8785}

    raw_token1 = load_hosting_config(state_dir)["bearer_token"]
    assert raw_token1.startswith("rsh_")
    assert raw_token1 not in json.dumps(info1)

    loaded = cs.load()
    assert loaded.daemon_host == "0.0.0.0"
    assert loaded.daemon_require_auth is True
    assert loaded.daemon_token == raw_token1

    # Rotate token
    info2 = set_hosting_mode(mode="intranet", rotate_token=True, state_dir=state_dir, config_store=cs)
    raw_token2 = load_hosting_config(state_dir)["bearer_token"]
    assert raw_token2 != raw_token1
    assert raw_token2 not in json.dumps(info2)
    assert info2["token_preview"] == mask_token(raw_token2)

    # Switch back to local_only
    info3 = set_hosting_mode(mode="local_only", state_dir=state_dir, config_store=cs)
    assert info3["mode"] == "local_only"
    assert info3["intranet_enabled"] is False
    assert info3["bind_host"] == "127.0.0.1"
    assert info3["intranet_urls"] == []
    assert synced_calls[-1] == {"mode": "local_only", "bind_host": "127.0.0.1", "port": 8785}
    assert cs.load().daemon_host == "127.0.0.1"

    with pytest.raises(ValueError):
        set_hosting_mode(mode="public_internet", state_dir=state_dir, config_store=cs)


def test_http_hosting_endpoints_loopback_reveal_and_non_loopback_auth(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("agent_board_mcp.hosting.detect_lan_ipv4_addresses", lambda: ["192.168.1.66"])
    srv, port, _ = _start_test_server(tmp_path)
    try:
        # 1. Initial GET /api/v1/hosting -> local_only, no raw token
        code, d0, _ = _http_req(port, "GET", "/api/v1/hosting")
        assert code == 200
        assert d0["mode"] == "local_only"
        assert d0["canonical_url"] == "https://roshi.board.local/"
        assert "bearer_token" not in d0

        # 2. POST /api/v1/hosting from loopback -> enable intranet
        code, d1, _ = _http_req(port, "POST", "/api/v1/hosting", body={"mode": "intranet", "require_auth": True})
        assert code == 200
        assert d1["mode"] == "intranet"
        assert d1["intranet_enabled"] is True
        assert d1["auth_required"] is True
        assert d1["token_configured"] is True
        assert "bearer_token" not in d1

        # 3. GET /api/v1/hosting without reveal_token -> masked only
        code, d2, _ = _http_req(port, "GET", "/api/v1/hosting")
        assert code == 200
        assert "bearer_token" not in d2

        # 4. GET /api/v1/hosting?reveal_token=1 from strictly loopback -> returns raw token
        code, d3, _ = _http_req(port, "GET", "/api/v1/hosting?reveal_token=1")
        assert code == 200
        raw_tok = d3.get("bearer_token", "")
        assert raw_tok.startswith("rsh_")
        assert d3["token_preview"] == mask_token(raw_tok)

        # 5. Simulated non-loopback LAN client (via X-Forwarded-For):
        lan_hdrs = {"X-Forwarded-For": "192.168.1.120"}
        assert _http_req(port, "GET", "/api/v1/hosting?reveal_token=1", headers=lan_hdrs)[0] == 401
        assert _http_req(port, "POST", "/api/v1/hosting", body={"mode": "local_only"}, headers=lan_hdrs)[0] == 401
        assert _http_req(port, "GET", "/api/overview", headers=lan_hdrs)[0] == 401

        # Invalid Bearer token rejected
        bad_hdrs = {**lan_hdrs, "Authorization": "Bearer rsh_invalidtoken"}
        assert _http_req(port, "POST", "/api/v1/hosting", body={"mode": "local_only"}, headers=bad_hdrs)[0] == 401

        # Valid Bearer token -> GET /api/v1/hosting?reveal_token=1 succeeds 200 BUT NEVER leaks raw token!
        auth_hdrs = {**lan_hdrs, "Authorization": f"Bearer {raw_tok}"}
        code, d_lan, text_lan = _http_req(port, "GET", "/api/v1/hosting?reveal_token=1", headers=auth_hdrs)
        assert code == 200
        assert "bearer_token" not in d_lan
        assert raw_tok not in text_lan

        # Valid Bearer token -> GET /api/overview succeeds 200
        assert _http_req(port, "GET", "/api/overview", headers=auth_hdrs)[0] == 200

        # Valid Bearer token -> POST /api/v1/hosting succeeds 200 (rotate token)
        code, d_rot, _ = _http_req(
            port,
            "POST",
            "/api/v1/hosting",
            body={"mode": "intranet", "rotate_token": True},
            headers=auth_hdrs,
        )
        assert code == 200
        assert "bearer_token" not in d_rot

        # Old token immediately rejected on LAN
        assert _http_req(port, "GET", "/api/overview", headers=auth_hdrs)[0] == 401

        # Invalid mode returns 400
        assert _http_req(port, "POST", "/api/v1/hosting", body={"mode": "bogus"})[0] == 400
    finally:
        srv.shutdown()
        srv.server_close()


def test_mcp_manage_hosting_restarts_daemon_when_running(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr("agent_board_mcp.server.daemon_health", lambda cs=None: {"running": True, "pid": 4321})
    monkeypatch.setattr("agent_board_mcp.server.stop_daemon", lambda config_store=None: calls.append("stop") or {"status": "stopped"})
    monkeypatch.setattr("agent_board_mcp.server.start_daemon_background", lambda config_store=None: calls.append("start") or {"status": "started"})

    st0 = mcp_manage_hosting(action="status")
    assert st0["mode"] == "local_only"
    assert st0["daemon_running"] is True
    assert "bearer_token" not in st0

    en = mcp_manage_hosting(action="enable_intranet")
    assert en["mode"] == "intranet"
    assert en["daemon_restarted"] is True
    assert en["token_configured"] is True
    assert "bearer_token" not in en
    assert calls == ["stop", "start"]

    rot = mcp_manage_hosting(action="rotate_token")
    assert rot["token_rotated"] is True
    assert "bearer_token" not in rot

    dis = mcp_manage_hosting(action="disable_intranet")
    assert dis["mode"] == "local_only"
    assert dis["daemon_restarted"] is True
    assert calls == ["stop", "start", "stop", "start"]


def test_cli_hosting_subcommands(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    monkeypatch.setattr("agent_board_mcp.cli.daemon_health", lambda config_store=None: {"running": False})

    assert cli_main(["hosting", "status"]) == 0
    out0 = json.loads(capsys.readouterr().out)
    assert out0["mode"] == "local_only"
    assert "bearer_token" not in out0

    assert cli_main(["hosting", "enable-intranet"]) == 0
    out1 = json.loads(capsys.readouterr().out)
    assert out1["mode"] == "intranet"
    assert out1["token_configured"] is True
    raw1 = load_hosting_config(tmp_path / "state")["bearer_token"]
    assert raw1 not in json.dumps(out1)

    assert cli_main(["hosting", "rotate-token"]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["token_rotated"] is True
    raw2 = load_hosting_config(tmp_path / "state")["bearer_token"]
    assert raw2 != raw1
    assert raw2 not in json.dumps(out2)

    assert cli_main(["hosting", "disable-intranet"]) == 0
    out3 = json.loads(capsys.readouterr().out)
    assert out3["mode"] == "local_only"


def test_dashboard_includes_hosting_controls() -> None:
    assert "Hosting &amp; Intranet (LAN) Access" in DASHBOARD_HTML
    assert "/api/v1/hosting" in DASHBOARD_HTML
    assert "Enable Intranet Access" in DASHBOARD_HTML
    assert "Switch to Local Only" in DASHBOARD_HTML
    assert "Reveal Token" in DASHBOARD_HTML
    assert "Rotate Token" in DASHBOARD_HTML
    assert "Copy Connect Info" in DASHBOARD_HTML
