"""Tests for Rule 12 Native Chromeless Desktop App Dashboard & PWA support in Roshi's Agent Board MCP."""

from __future__ import annotations

import http.client
import json
import os
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from agent_board_mcp.cli import main as cli_main
from agent_board_mcp.config import CANONICAL_DAEMON_HOSTNAME, ConfigStore
from agent_board_mcp.daemon import DASHBOARD_HTML, create_server
from agent_board_mcp.desktop_app import (
    SERVICE_WORKER_JS,
    build_manifest_json,
    convert_png_to_ico,
    find_app_mode_browser,
    find_installed_pwa_or_app,
    get_desktop_session_info,
    install_local_desktop_app,
    load_app_install_state,
    open_dashboard_window,
    render_app_install_widget,
)
from agent_board_mcp.server import open_dashboard as mcp_open_dashboard
from agent_board_mcp.store import BoardStore

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_NAME = "Roshi's Agent Board"
SHORT_NAME = "Roshi Board"
CANONICAL_URL = f"https://{CANONICAL_DAEMON_HOSTNAME}/"


@pytest.fixture(autouse=True)
def _isolate_desktop_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate every test from host Start Menu, Desktop, HOME, and ~/.roshi-agent-board-mcp."""
    fake_home = tmp_path / "home"
    fake_appdata = tmp_path / "appdata"
    (fake_home / "Desktop").mkdir(parents=True, exist_ok=True)
    fake_appdata.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("ROSHI_AGENT_BOARD_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("ROSHI_AGENT_BOARD_SHARED_DIR", str(tmp_path / "shared"))
    monkeypatch.delenv("ROSHI_AGENT_BOARD_DB", raising=False)
    monkeypatch.setenv("APPDATA", str(fake_appdata))
    monkeypatch.setenv("USERPROFILE", str(fake_home))
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_DATA_HOME", str(fake_home / ".local" / "share"))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))
    monkeypatch.setattr("agent_board_mcp.hosting.notify_server_manager", lambda **kwargs: False)


def _http_req(
    port: int,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], dict[str, Any], str]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5.0)
    try:
        hdrs = dict(headers or {})
        raw_body: bytes | None = None
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=raw_body, headers=hdrs)
        resp = conn.getresponse()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        text = resp.read().decode("utf-8")
        try:
            data = json.loads(text)
        except Exception:
            data = {}
        return resp.status, resp_headers, data, text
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
    return srv, port, state_dir


def test_manifest_sw_widget_and_dashboard_injection() -> None:
    manifest = build_manifest_json(
        app_name=APP_NAME,
        short_name=SHORT_NAME,
        description="Local agent board",
        canonical_url=CANONICAL_URL,
    )
    assert manifest["name"] == APP_NAME
    assert manifest["short_name"] == SHORT_NAME
    assert manifest["display"] == "standalone"
    assert manifest["background_color"] == "#08101c"
    assert any(ic["src"] == "/assets/logo.png" for ic in manifest["icons"])

    assert "Roshi Local Desktop App Service Worker" in SERVICE_WORKER_JS
    assert "caches.delete" in SERVICE_WORKER_JS

    widget = render_app_install_widget(APP_NAME, CANONICAL_URL)
    assert f"Install {APP_NAME} as a Local Desktop App" in widget or "Install Roshi&#x27;s Agent Board as a Local Desktop App" in widget
    assert "beforeinstallprompt" in widget
    assert "/api/v1/app/install" in widget
    assert "/api/v1/app/dismiss-install" in widget
    assert "/api/v1/app/status" in widget
    assert "roshiAppInstallPill" in widget

    assert '<link rel="manifest" href="/manifest.webmanifest" />' in DASHBOARD_HTML
    assert "roshiAppInstallBackdrop" in DASHBOARD_HTML
    assert "roshiAppInstallPill" in DASHBOARD_HTML


def test_convert_png_to_ico_and_session_browser_helpers(tmp_path: Path) -> None:
    logo = REPO_ROOT / "assets" / "logo.png"
    assert logo.exists()
    ico_out = convert_png_to_ico(logo, tmp_path / "app_icon.ico")
    assert ico_out is not None and ico_out.exists()
    raw = ico_out.read_bytes()
    assert raw[:4] == b"\x00\x00\x01\x00"

    desk = get_desktop_session_info()
    assert "os" in desk and "desktop_name" in desk and "is_interactive_default" in desk

    exe, label = find_app_mode_browser()
    assert (exe is None and label == "") or (bool(exe) and bool(label))


def test_install_local_desktop_app_and_detection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    fake_browser = tmp_path / "msedge.exe"
    fake_browser.write_text("stub", encoding="utf-8")
    monkeypatch.setattr("agent_board_mcp.desktop_app.find_app_mode_browser", lambda: (str(fake_browser), "Microsoft Edge"))

    if sys.platform == "win32":
        def _fake_create_lnk(**kwargs: Any) -> None:
            p: Path = kwargs["shortcut_path"]
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b"LNK:" + kwargs["arguments"].encode("utf-8"))

        monkeypatch.setattr("agent_board_mcp.desktop_app._create_windows_shortcut", _fake_create_lnk)

    assert find_installed_pwa_or_app(APP_NAME, SHORT_NAME, CANONICAL_DAEMON_HOSTNAME, state_dir=state_dir) is None

    res = install_local_desktop_app(
        app_name=APP_NAME,
        short_name=SHORT_NAME,
        canonical_hostname=CANONICAL_DAEMON_HOSTNAME,
        port=8785,
        logo_path=REPO_ROOT / "assets" / "logo.png",
        state_dir=state_dir,
        create_desktop_shortcut=True,
    )
    assert res["status"] == "installed"
    assert res["installed"] is True
    assert res["canonical_url"] == CANONICAL_URL
    assert Path(res["shortcut_path"]).exists()
    assert Path(res["state_file"]).exists()

    saved = load_app_install_state(state_dir)
    assert saved["installed"] is True
    assert saved["canonical_url"] == CANONICAL_URL

    found = find_installed_pwa_or_app(APP_NAME, SHORT_NAME, CANONICAL_DAEMON_HOSTNAME, state_dir=state_dir)
    assert found is not None
    assert found["installed"] is True
    assert found["source"] == "app_install_json"

    if sys.platform == "win32":
        empty_state = tmp_path / "other_state"
        chrome_apps = Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Chrome Apps"
        chrome_apps.mkdir(parents=True, exist_ok=True)
        pwa_lnk = chrome_apps / "BoardPWA.lnk"
        pwa_lnk.write_bytes(b"header" + CANONICAL_DAEMON_HOSTNAME.encode("utf-16le"))
        Path(res["shortcut_path"]).unlink(missing_ok=True)
        if res.get("desktop_shortcut_path"):
            Path(res["desktop_shortcut_path"]).unlink(missing_ok=True)
        found_pwa = find_installed_pwa_or_app(APP_NAME, SHORT_NAME, CANONICAL_DAEMON_HOSTNAME, state_dir=empty_state)
        assert found_pwa is not None
        assert found_pwa["source"] == "windows_chrome_apps"
        assert found_pwa["path"] == str(pwa_lnk)


def test_open_dashboard_prefers_installed_app_then_app_mode_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    state_dir = tmp_path / "state"
    monkeypatch.setattr(
        "agent_board_mcp.desktop_app.get_desktop_session_info",
        lambda: {"os": sys.platform, "desktop_name": "Default", "is_interactive_default": True, "warning": ""},
    )
    monkeypatch.setattr("agent_board_mcp.desktop_app._promote_window", lambda pid, markers: None)

    launched_installed: list[dict[str, Any]] = []
    monkeypatch.setattr(
        "agent_board_mcp.desktop_app._launch_installed_app",
        lambda rec: launched_installed.append(rec) or None,
    )
    monkeypatch.setattr(
        "agent_board_mcp.desktop_app.find_installed_pwa_or_app",
        lambda *a, **kw: {
            "installed": True,
            "source": "app_install_json",
            "path": str(tmp_path / "Board.lnk"),
            "launch_type": "lnk",
            "canonical_url": CANONICAL_URL,
        },
    )

    daemon_called = {"count": 0}

    def _ensure() -> dict[str, Any]:
        daemon_called["count"] += 1
        return {"status": "already_running"}

    res = open_dashboard_window(
        app_name=APP_NAME,
        short_name=SHORT_NAME,
        canonical_hostname=CANONICAL_DAEMON_HOSTNAME,
        port=8785,
        state_dir=state_dir,
        ensure_daemon=_ensure,
        prefer_installed=True,
    )
    assert daemon_called["count"] == 1
    assert res["opened"] is True
    assert res["launch_mode"] == "installed_app"
    assert res["dashboard_url"] == CANONICAL_URL
    assert "127.0.0.1" not in json.dumps(res)
    assert len(launched_installed) == 1

    monkeypatch.setattr("agent_board_mcp.desktop_app.find_installed_pwa_or_app", lambda *a, **kw: None)
    monkeypatch.setattr("agent_board_mcp.desktop_app.find_app_mode_browser", lambda: ("/fake/chrome", "Google Chrome"))
    monkeypatch.setattr("agent_board_mcp.desktop_app._hostname_resolves", lambda h: True)

    spawned_cmds: list[list[str]] = []

    class _FakeProc:
        pid = 5151

    def _fake_popen(cmd: list[str], **kwargs: Any) -> _FakeProc:
        spawned_cmds.append(cmd)
        return _FakeProc()

    monkeypatch.setattr("agent_board_mcp.desktop_app.subprocess.Popen", _fake_popen)

    res2 = open_dashboard_window(
        app_name=APP_NAME,
        short_name=SHORT_NAME,
        canonical_hostname=CANONICAL_DAEMON_HOSTNAME,
        port=8785,
        state_dir=state_dir,
        prefer_installed=True,
    )
    assert res2["opened"] is True
    assert res2["launch_mode"] == "app_mode_browser"
    assert res2["browser_name"] == "Google Chrome"
    assert res2["dashboard_url"] == CANONICAL_URL
    assert spawned_cmds and f"--app={CANONICAL_URL}" in spawned_cmds[0]
    assert "--window-size=1120,840" in spawned_cmds[0]


def test_http_endpoints_loopback_security_and_isolated_desktop_delegation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    srv, port, state_dir = _start_test_server(tmp_path)
    try:
        # Manifest
        code, hdrs, man, _ = _http_req(port, "GET", "/manifest.webmanifest")
        assert code == 200
        assert "application/manifest+json" in hdrs.get("content-type", "")
        assert man["name"] == APP_NAME
        assert man["short_name"] == SHORT_NAME

        # Service Worker
        code, hdrs, _, sw_text = _http_req(port, "GET", "/sw.js")
        assert code == 200
        assert "javascript" in hdrs.get("content-type", "")
        assert hdrs.get("service-worker-allowed") == "/"
        assert "Roshi Local Desktop App Service Worker" in sw_text
        assert "caches.delete" in sw_text

        # Initial status -> should_prompt True
        code, _, st0, _ = _http_req(port, "GET", "/api/v1/app/status")
        assert code == 200
        assert st0["installed"] is False
        assert st0["should_prompt"] is True
        assert st0["canonical_url"] == CANONICAL_URL

        # Non-loopback clients must be blocked with 403 on install, dismiss-install, open
        for ep in ("/api/v1/app/install", "/api/v1/app/dismiss-install", "/api/v1/app/open"):
            code, _, _, _ = _http_req(
                port,
                "POST",
                ep,
                body={},
                headers={"X-Forwarded-For": "10.0.0.42"},
            )
            assert code == 403, f"Expected 403 for non-loopback on {ep}"

        # Dismiss on loopback
        code, _, dis, _ = _http_req(port, "POST", "/api/v1/app/dismiss-install", body={})
        assert code == 200
        assert dis["dismissed"] is True

        _, _, st1, _ = _http_req(port, "GET", "/api/v1/app/status")
        assert st1["dismissed"] is True
        assert st1["should_prompt"] is False

        # Install on loopback
        monkeypatch.setattr("agent_board_mcp.desktop_app.find_app_mode_browser", lambda: ("/fake/msedge", "Microsoft Edge"))
        if sys.platform == "win32":
            monkeypatch.setattr(
                "agent_board_mcp.desktop_app._create_windows_shortcut",
                lambda **kw: (kw["shortcut_path"].parent.mkdir(parents=True, exist_ok=True), kw["shortcut_path"].write_bytes(b"lnk")),
            )

        code, _, inst, _ = _http_req(port, "POST", "/api/v1/app/install", body={"create_desktop_shortcut": True})
        assert code == 200
        assert inst["installed"] is True

        _, _, st2, _ = _http_req(port, "GET", "/api/v1/app/status")
        assert st2["installed"] is True
        assert st2["should_prompt"] is False

        # Isolated desktop delegation via loopback POST /api/v1/app/open
        seen_daemon_open: list[dict[str, Any]] = []

        def _daemon_side_open(**kwargs: Any) -> dict[str, Any]:
            seen_daemon_open.append(kwargs)
            return {
                "status": "opened",
                "opened": True,
                "launch_mode": "installed_app",
                "dashboard_url": CANONICAL_URL,
            }

        monkeypatch.setattr("agent_board_mcp.daemon.open_dashboard_window", _daemon_side_open)
        monkeypatch.setattr(
            "agent_board_mcp.desktop_app.get_desktop_session_info",
            lambda: {"os": "win32", "desktop_name": "exebox-isolated", "is_interactive_default": False, "warning": "isolated"},
        )
        delegated = open_dashboard_window(
            app_name=APP_NAME,
            short_name=SHORT_NAME,
            canonical_hostname=CANONICAL_DAEMON_HOSTNAME,
            port=port,
            state_dir=state_dir,
        )
        assert delegated["opened"] is True
        assert delegated["delegated_via_daemon"] is True
        assert delegated["dashboard_url"] == CANONICAL_URL
        assert seen_daemon_open and seen_daemon_open[0]["allow_daemon_delegation"] is False
    finally:
        srv.shutdown()
        srv.server_close()


def test_mcp_open_dashboard_and_cli_hosting_commands(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        "agent_board_mcp.server.open_dashboard_window",
        lambda **kw: {"status": "opened", "opened": True, "launch_mode": "installed_app", "dashboard_url": CANONICAL_URL},
    )
    out = mcp_open_dashboard()
    assert out["opened"] is True
    assert out["dashboard_url"] == CANONICAL_URL
    assert "127.0.0.1" not in json.dumps(out)

    monkeypatch.setattr(
        "agent_board_mcp.cli.open_dashboard_window",
        lambda **kw: {"status": "opened", "opened": True, "launch_mode": "app_mode_browser", "dashboard_url": CANONICAL_URL},
    )
    rc_open = cli_main(["hosting", "open-dashboard"])
    assert rc_open == 0
    cli_open_data = json.loads(capsys.readouterr().out)
    assert cli_open_data["dashboard_url"] == CANONICAL_URL

    monkeypatch.setattr(
        "agent_board_mcp.cli.install_local_desktop_app",
        lambda **kw: {"status": "installed", "installed": True, "canonical_url": CANONICAL_URL},
    )
    rc_inst = cli_main(["hosting", "install-app", "--no-desktop-shortcut"])
    assert rc_inst == 0
    cli_inst_data = json.loads(capsys.readouterr().out)
    assert cli_inst_data["installed"] is True
    assert cli_inst_data["canonical_url"] == CANONICAL_URL
