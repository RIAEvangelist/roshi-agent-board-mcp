"""Unified Local-Only / Intranet (LAN) hosting configuration and helpers for Roshi's Agent Board MCP.

Persists state atomically at ``<state_dir>/hosting.json`` (``0600`` on POSIX),
detects private RFC 1918 LAN IPv4 addresses strictly offline (no external network calls),
enforces Bearer authentication whenever Intranet (LAN) hosting is enabled, and notifies
``roshi-server-manager-mcp`` silently when it is running.
"""

from __future__ import annotations

import ipaddress
import json
import os
import secrets
import socket
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import CANONICAL_DAEMON_HOSTNAME, DEFAULT_PORT, ConfigStore, get_state_dir
from .roshi_ecosystem import register_with_server_manager

SERVICE_SLUG = "board"
SERVER_ID = "roshi-agent-board-mcp"
SERVICE_NAME = "Roshi's Agent Board MCP"
SERVICE_BLURB = "100% local cross-project, cross-AI real-time message board and orchestration bus."
CANONICAL_HOSTNAME = CANONICAL_DAEMON_HOSTNAME
CANONICAL_URL = f"https://{CANONICAL_HOSTNAME}/"
VALID_MODES = ("local_only", "intranet")

_RFC1918_NETWORKS = (
    ipaddress.IPv4Network("10.0.0.0/8"),
    ipaddress.IPv4Network("172.16.0.0/12"),
    ipaddress.IPv4Network("192.168.0.0/16"),
)

_LOCK = threading.RLock()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def generate_bearer_token() -> str:
    """Generate a high-entropy ``rsh_`` prefixed Bearer token."""
    return f"rsh_{secrets.token_urlsafe(24)}"


def mask_token(token: str | None) -> str:
    """Return a secret-safe masked preview like ``rsh_...abcd`` (never the raw secret)."""
    tok = (token or "").strip()
    if not tok:
        return ""
    if tok.startswith("rsh_") and len(tok) >= 10:
        return f"rsh_...{tok[-4:]}"
    if len(tok) >= 8:
        return f"{tok[:4]}...{tok[-4:]}"
    return "***"


def is_rfc1918_ipv4(addr: str | None) -> bool:
    """Return True strictly for private RFC 1918 IPv4 addresses."""
    if not addr:
        return False
    try:
        ip = ipaddress.IPv4Address(addr.strip())
    except ValueError:
        return False
    if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return False
    return any(ip in net for net in _RFC1918_NETWORKS)


def _lan_sort_key(ip_str: str) -> tuple[int, tuple[int, ...]]:
    octets = tuple(int(p) for p in ip_str.split("."))
    if octets[0] == 192 and octets[1] == 168:
        rank = 0
    elif octets[0] == 10:
        rank = 1
    else:
        rank = 2
    return (rank, octets)


def detect_lan_ipv4_addresses() -> list[str]:
    """Detect local private RFC 1918 IPv4 addresses without making any external network calls."""
    found: set[str] = set()

    try:
        import psutil  # type: ignore[import-untyped]

        for addrs in psutil.net_if_addrs().values():
            for a in addrs:
                if getattr(a, "family", None) == socket.AF_INET and is_rfc1918_ipv4(a.address):
                    found.add(a.address.strip())
    except Exception:
        pass

    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ip_str = str(info[4][0])
            if is_rfc1918_ipv4(ip_str):
                found.add(ip_str)
    except Exception:
        pass

    try:
        hostname = socket.gethostname()
        for ip_str in socket.gethostbyname_ex(hostname)[2]:
            if is_rfc1918_ipv4(ip_str):
                found.add(ip_str)
    except Exception:
        pass

    return sorted(found, key=_lan_sort_key)


def is_loopback_address(addr: str | None) -> bool:
    """Return True if *addr* is a local loopback IP address (IPv4 or IPv6)."""
    if not addr:
        return False
    clean = addr.strip().lower()
    if clean in ("localhost", "127.0.0.1", "::1"):
        return True
    if clean.startswith("::ffff:"):
        clean = clean[len("::ffff:") :]
    if "%" in clean:
        clean = clean.split("%", 1)[0]
    try:
        return ipaddress.ip_address(clean).is_loopback
    except ValueError:
        return False


def is_request_loopback(client_ip: str | None, headers: Any = None) -> bool:
    """Return True only when the peer (and any forwarded client IP header) is strictly loopback."""
    if not is_loopback_address(client_ip):
        return False
    if headers is not None:
        xff = ""
        xri = ""
        try:
            xff = str(headers.get("X-Forwarded-For") or "").strip()
            xri = str(headers.get("X-Real-IP") or "").strip()
        except Exception:
            pass
        if xff:
            first_hop = xff.split(",", 1)[0].strip()
            if first_hop and not is_loopback_address(first_hop):
                return False
        if xri and not is_loopback_address(xri):
            return False
    return True


def verify_bearer_header(auth_header: str | None, expected_token: str | None) -> bool:
    """Constant-time check of an ``Authorization: Bearer <token>`` header."""
    expected = (expected_token or "").strip()
    if not expected:
        return False
    raw = (auth_header or "").strip()
    if not raw.lower().startswith("bearer "):
        return False
    provided = raw[7:].strip()
    return bool(provided) and secrets.compare_digest(provided, expected)


def get_hosting_path(state_dir: Path | None = None) -> Path:
    base = Path(state_dir).expanduser() if state_dir is not None else get_state_dir()
    return base / "hosting.json"


def _default_record() -> dict[str, Any]:
    return {
        "mode": "local_only",
        "require_auth": True,
        "bearer_token": "",
        "server_manager_synced": False,
        "updated_at": "",
    }


def load_hosting_config(state_dir: Path | None = None) -> dict[str, Any]:
    """Load ``hosting.json`` safely with ``local_only`` defaults."""
    path = get_hosting_path(state_dir)
    rec = _default_record()
    with _LOCK:
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    mode = str(raw.get("mode") or "local_only").strip().lower()
                    if mode in VALID_MODES:
                        rec["mode"] = mode
                    if "require_auth" in raw:
                        rec["require_auth"] = bool(raw["require_auth"])
                    if isinstance(raw.get("bearer_token"), str):
                        rec["bearer_token"] = raw["bearer_token"].strip()
                    if "server_manager_synced" in raw:
                        rec["server_manager_synced"] = bool(raw["server_manager_synced"])
                    if isinstance(raw.get("updated_at"), str):
                        rec["updated_at"] = raw["updated_at"]
            except Exception:
                pass
    return rec


def save_hosting_config(data: dict[str, Any], state_dir: Path | None = None) -> Path:
    """Write ``hosting.json`` atomically with ``0600`` permissions on POSIX."""
    path = get_hosting_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "mode": data.get("mode", "local_only"),
        "require_auth": bool(data.get("require_auth", True)),
        "bearer_token": str(data.get("bearer_token") or ""),
        "server_manager_synced": bool(data.get("server_manager_synced", False)),
        "updated_at": str(data.get("updated_at") or _utc_now_iso()),
    }
    serialized = json.dumps(payload, indent=2) + "\n"
    with _LOCK:
        tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
        try:
            tmp.write_text(serialized, encoding="utf-8")
            if os.name != "nt":
                os.chmod(tmp, 0o600)
            os.replace(tmp, path)
            if os.name != "nt":
                os.chmod(path, 0o600)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
    return path


def notify_server_manager(
    *,
    mode: str,
    bind_host: str,
    port: int = DEFAULT_PORT,
) -> bool:
    """Notify ``roshi-server-manager-mcp`` of updated exposure and bind host silently if running."""
    try:
        res = register_with_server_manager(
            server_id=SERVER_ID,
            name=SERVICE_NAME,
            blurb=SERVICE_BLURB,
            local_hostname=CANONICAL_HOSTNAME,
            port=port,
            bind_host=bind_host,
            expected_exposure=mode,
            category="mcp",
            avatar_preset="mcp-bridge",
            health_url=f"https://{CANONICAL_HOSTNAME}/api/health",
        )
        return bool(res.get("registered"))
    except Exception:
        return False


def _build_connect_instructions(
    *,
    mode: str,
    canonical_url: str,
    intranet_urls: list[str],
    port: int,
    lan_ips: list[str],
    auth_required: bool,
) -> dict[str, Any]:
    if mode != "intranet":
        return {
            "summary": (
                f"Service is in Local-Only mode (bound to 127.0.0.1). Open {canonical_url} on this machine, "
                "or switch to Intranet (LAN) mode to connect from phones, tablets, or other machines on your private network."
            ),
            "canonical_url": canonical_url,
            "direct_urls": [],
            "auth_header": "",
            "curl_example": f"curl {canonical_url}api/overview",
            "steps": [
                f"Access locally at {canonical_url}.",
                "Enable Intranet (LAN) mode via dashboard, CLI (`roshi-agent-board hosting enable-intranet`), or MCP (`manage_hosting(action='enable_intranet')`).",
            ],
        }

    direct_urls = [u for u in intranet_urls if u != canonical_url]
    sample_url = direct_urls[0] if direct_urls else canonical_url
    header_hint = "Authorization: Bearer <YOUR_BEARER_TOKEN>" if auth_required else ""
    curl_example = (
        f'curl -H "Authorization: Bearer <YOUR_BEARER_TOKEN>" {sample_url}api/overview'
        if auth_required
        else f"curl {sample_url}api/overview"
    )
    return {
        "summary": (
            f"Intranet (LAN) access is enabled with Bearer authentication. Connect from any device on your private Wi-Fi/LAN "
            f"via {canonical_url} (mDNS / Roshi Server Manager) or a direct LAN IP URL on port {port}."
        ),
        "canonical_url": canonical_url,
        "direct_urls": direct_urls,
        "auth_header": header_hint,
        "curl_example": curl_example,
        "steps": [
            "Ensure your phone, tablet, or other computer is on the same private LAN / Wi-Fi network.",
            f"Open {canonical_url} (or {sample_url}) in a browser or HTTP client.",
            "Reveal the Bearer token on this host machine (never shared over LAN automatically) and send it in the `Authorization: Bearer <token>` header or paste it into the dashboard prompt.",
        ],
    }


def get_hosting_info(
    *,
    state_dir: Path | None = None,
    config_store: ConfigStore | None = None,
    port: int | None = None,
    include_token: bool = False,
    server_manager_synced: bool | None = None,
    active_bind_host: str | None = None,
) -> dict[str, Any]:
    """Return safe hosting status & LAN connection info.

    Never includes the raw ``bearer_token`` unless ``include_token=True`` (strictly reserved
    for explicit loopback-only reveal requests).
    """
    cs = config_store or (ConfigStore(path=Path(state_dir).expanduser() / "config.json") if state_dir is not None else ConfigStore())
    target_state_dir = Path(state_dir).expanduser() if state_dir is not None else cs.path.parent
    cfg = cs.load()
    effective_port = int(cfg.daemon_port if port is None else port)

    rec = load_hosting_config(target_state_dir)
    mode = rec["mode"]
    intranet_enabled = mode == "intranet"
    bind_host = "0.0.0.0" if intranet_enabled else "127.0.0.1"
    lan_ips = detect_lan_ipv4_addresses()
    intranet_urls = (
        [CANONICAL_URL, *[f"http://{ip}:{effective_port}/" for ip in lan_ips]]
        if intranet_enabled
        else []
    )
    raw_token = str(rec.get("bearer_token") or "")
    require_auth = True if intranet_enabled else bool(rec.get("require_auth", True))
    auth_required = bool(intranet_enabled)
    synced = bool(rec.get("server_manager_synced", False)) if server_manager_synced is None else bool(server_manager_synced)

    info: dict[str, Any] = {
        "status": "ok",
        "service": SERVICE_SLUG,
        "server_id": SERVER_ID,
        "mode": mode,
        "intranet_enabled": intranet_enabled,
        "bind_host": bind_host,
        "port": effective_port,
        "canonical_url": CANONICAL_URL,
        "lan_ips": lan_ips,
        "intranet_urls": intranet_urls,
        "auth_required": auth_required,
        "require_auth": require_auth,
        "token_configured": bool(raw_token),
        "token_preview": mask_token(raw_token),
        "connect_instructions": _build_connect_instructions(
            mode=mode,
            canonical_url=CANONICAL_URL,
            intranet_urls=intranet_urls,
            port=effective_port,
            lan_ips=lan_ips,
            auth_required=auth_required,
        ),
        "server_manager_synced": synced,
        "updated_at": rec.get("updated_at") or "",
    }
    if active_bind_host is not None:
        info["active_bind_host"] = active_bind_host
        info["restart_required"] = active_bind_host != bind_host
    if include_token and raw_token:
        info["bearer_token"] = raw_token
    return info


def set_hosting_mode(
    *,
    mode: str | None = None,
    require_auth: bool = True,
    rotate_token: bool = False,
    state_dir: Path | None = None,
    config_store: ConfigStore | None = None,
    notify: bool = True,
) -> dict[str, Any]:
    """Update hosting mode (``local_only`` | ``intranet``), sync ConfigStore, and notify Server Manager."""
    cs = config_store or (ConfigStore(path=Path(state_dir).expanduser() / "config.json") if state_dir is not None else ConfigStore())
    target_state_dir = Path(state_dir).expanduser() if state_dir is not None else cs.path.parent

    existing = load_hosting_config(target_state_dir)
    new_mode = existing["mode"] if mode is None else str(mode).strip().lower()
    if new_mode not in VALID_MODES:
        raise ValueError(f"Invalid hosting mode '{mode}'. Must be one of: {', '.join(VALID_MODES)}.")

    token = str(existing.get("bearer_token") or "")
    if new_mode == "intranet":
        # Mandatory Bearer authentication whenever Intranet (LAN) hosting is enabled.
        effective_require_auth = True
        if rotate_token or not token:
            token = generate_bearer_token()
    else:
        effective_require_auth = bool(require_auth)
        if rotate_token:
            token = generate_bearer_token()

    bind_host = "0.0.0.0" if new_mode == "intranet" else "127.0.0.1"
    cfg_before = cs.load()
    synced = notify_server_manager(mode=new_mode, bind_host=bind_host, port=cfg_before.daemon_port) if notify else False

    rec = {
        "mode": new_mode,
        "require_auth": effective_require_auth,
        "bearer_token": token,
        "server_manager_synced": synced,
        "updated_at": _utc_now_iso(),
    }
    save_hosting_config(rec, state_dir=target_state_dir)

    # Sync daemon bind host & token into ConfigStore
    cfg_before.daemon_host = bind_host
    cfg_before.daemon_require_auth = new_mode == "intranet"
    cfg_before.daemon_token = token
    cs.save(cfg_before)

    return get_hosting_info(
        state_dir=target_state_dir,
        config_store=cs,
        port=cfg_before.daemon_port,
        include_token=False,
        server_manager_synced=synced,
    )
