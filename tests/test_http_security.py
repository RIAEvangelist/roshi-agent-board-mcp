"""HTTP/HTTPS security regression tests for Roshi's Agent Board MCP."""

from __future__ import annotations

import http.client
import threading
from pathlib import Path

import pytest

from agent_board_mcp.config import ConfigStore
from agent_board_mcp.daemon import create_server
from agent_board_mcp.store import BoardStore


def _raw_http(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        conn.request(method, path, body=body, headers=dict(headers or {}))
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, raw
    finally:
        conn.close()


def test_agent_board_http_security_host_csrf_and_twin_pna(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROSHI_AGENT_BOARD_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("ROSHI_AGENT_BOARD_SHARED_DIR", str(tmp_path / "shared"))
    monkeypatch.delenv("ROSHI_AGENT_BOARD_DB", raising=False)
    monkeypatch.setattr("agent_board_mcp.hosting.notify_server_manager", lambda **kw: False)

    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    store = BoardStore(db_path=state_dir / "board.db")
    cs = ConfigStore(path=state_dir / "config.json")
    httpd = create_server(host="127.0.0.1", port=0, store=store, config_store=cs)
    port = int(httpd.server_address[1])
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        # 1. Host allowlist (DNS rebinding guard)
        assert _raw_http(port, "GET", "/api/health", headers={"Host": "evil.com:8785", "Connection": "close"})[0] == 403
        assert _raw_http(port, "GET", "/api/health", headers={"Host": "attacker.local", "Connection": "close"})[0] == 403
        assert _raw_http(port, "GET", "/api/health", headers={"Host": "roshi.board.local", "Connection": "close"})[0] == 200
        assert _raw_http(port, "GET", "/api/health", headers={"Host": "roshi.board.localhost", "Connection": "close"})[0] == 200

        # 2. Cross-site CSRF & Content-Type guards
        assert (
            _raw_http(
                port,
                "GET",
                "/api/channels",
                headers={"Host": f"127.0.0.1:{port}", "Sec-Fetch-Site": "cross-site", "Connection": "close"},
            )[0]
            == 403
        )
        assert (
            _raw_http(
                port,
                "POST",
                "/api/messages",
                headers={"Host": f"127.0.0.1:{port}", "Content-Type": "text/plain", "Connection": "close"},
                body=b"{}",
            )[0]
            == 415
        )
        assert (
            _raw_http(
                port,
                "POST",
                "/api/messages",
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": "https://evil.com",
                    "Sec-Fetch-Site": "cross-site",
                    "Content-Type": "application/json",
                    "Connection": "close",
                },
                body=b"{}",
            )[0]
            == 403
        )

        # 3. Trusted TWiN websites + PNA preflight + strict Origin reflection
        for origin in ("https://ai.precrisis.ai", "https://ai.bosslibraries.com", "https://portal.thewizardnexus.com"):
            st_opt, hdr_opt, _ = _raw_http(
                port,
                "OPTIONS",
                "/api/channels",
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": origin,
                    "Access-Control-Request-Private-Network": "true",
                    "Connection": "close",
                },
            )
            assert st_opt == 204
            assert hdr_opt.get("access-control-allow-origin") == origin
            assert hdr_opt.get("access-control-allow-private-network") == "true"
            assert "Origin" in hdr_opt.get("vary", "")

            st_get, hdr_get, _ = _raw_http(
                port,
                "GET",
                "/api/channels",
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": origin,
                    "Sec-Fetch-Site": "cross-site",
                    "Connection": "close",
                },
            )
            assert st_get == 200
            assert hdr_get.get("access-control-allow-origin") == origin

        for spoof in ("http://thewizardnexus.com", "https://evil-precrisis.ai", "https://precrisis.ai.evil.com"):
            st_sp, hdr_sp, _ = _raw_http(
                port,
                "OPTIONS",
                "/api/channels",
                headers={"Host": f"127.0.0.1:{port}", "Origin": spoof, "Connection": "close"},
            )
            assert st_sp == 403
            assert "access-control-allow-origin" not in hdr_sp

        # 4. Host-only endpoints remain protected from cross-origin websites (incl. trailing/dup slashes)
        for restricted in ("/api/v1/hosting/share", "/api/v1/hosting", "/api/v1/hosting/", "/api/v1//hosting", "/api/v1/app/open"):
            st_r, hdr_r, _ = _raw_http(
                port,
                "GET" if "share" in restricted else "POST",
                restricted,
                headers={
                    "Host": f"127.0.0.1:{port}",
                    "Origin": "https://ai.precrisis.ai",
                    "Content-Type": "application/json",
                    "Connection": "close",
                },
                body=None if "share" in restricted else b"{}",
            )
            assert st_r == 403, restricted
            assert "access-control-allow-origin" not in hdr_r

        # HEAD rejection returns Content-Length: 0 and empty body
        st_head, hdr_head, raw_head = _raw_http(
            port, "HEAD", "/api/health", headers={"Host": "evil.com", "Connection": "close"}
        )
        assert st_head == 403
        assert hdr_head.get("content-length") == "0"
        assert raw_head == b""
    finally:
        httpd.shutdown()
        httpd.server_close()
