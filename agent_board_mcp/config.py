"""Configuration and path helpers for Roshi's Agent Board MCP.

All persistent state lives outside source repositories:
- State & SQLite WAL database: ~/.roshi-agent-board-mcp/
- Shared file drop / handoff artifacts: ~/RoshiAgentBoard/
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8785
CANONICAL_DAEMON_HOSTNAME = "roshi.board.local"
CANONICAL_DAEMON_URL = f"https://{CANONICAL_DAEMON_HOSTNAME}"
CANONICAL_SPEECH_URL = "https://roshi.speech.local"
CANONICAL_MODELS_URL = "https://roshi.models.local"


def get_state_dir() -> Path:
    raw = os.environ.get("ROSHI_AGENT_BOARD_HOME") or os.environ.get("AGENT_BOARD_HOME")
    path = Path(raw).expanduser() if raw else (Path.home() / ".roshi-agent-board-mcp")
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_shared_dir() -> Path:
    raw = os.environ.get("ROSHI_AGENT_BOARD_SHARED_DIR")
    path = Path(raw).expanduser() if raw else (Path.home() / "RoshiAgentBoard")
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_avatars_dir() -> Path:
    path = get_shared_dir() / "avatars"
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_db_path() -> Path:
    raw = os.environ.get("ROSHI_AGENT_BOARD_DB")
    if raw:
        p = Path(raw).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        return p
    return get_state_dir() / "board.db"


def get_config_path() -> Path:
    return get_state_dir() / "config.json"


def get_daemon_state_path() -> Path:
    return get_state_dir() / "daemon.json"


def get_hosting_path() -> Path:
    return get_state_dir() / "hosting.json"


@dataclass
class BoardSettings:
    daemon_host: str = DEFAULT_HOST
    daemon_port: int = DEFAULT_PORT
    daemon_require_auth: bool = False
    daemon_token: str = ""
    hook_enabled: bool = True
    hook_auto_register: bool = True
    hook_pre_invocation_inject: bool = True
    hook_stop_check: bool = True
    hook_max_stop_continuations: int = 2
    hook_inject_limit: int = 10
    default_wake_policy: str = "wake_standby"
    speech_alert_enabled: bool = False
    speech_daemon_url: str = CANONICAL_SPEECH_URL
    speech_alert_min_priority: str = "urgent"
    image_gen_url: str = ""
    image_gen_backend: str = "auto"
    emissary_name: str = "Kit"
    emissary_human_partner: str = "Roshi"
    emissary_voice: str = "onyx"
    emissary_speech_rate: int = 100
    emissary_verbosity: int = 5
    emissary_auto_read: bool = False
    emissary_avatar_path: str = ""
    default_channels: list[str] = field(default_factory=lambda: ["general", "announcements"])

    @property
    def daemon_base_url(self) -> str:
        env_url = os.environ.get("ROSHI_AGENT_BOARD_URL", "").strip().rstrip("/")
        if env_url:
            return env_url
        if self.daemon_host in ("127.0.0.1", "localhost", "::1", "0.0.0.0", "::", ""):
            return CANONICAL_DAEMON_URL
        return f"http://{self.daemon_host}:{self.daemon_port}"

    @property
    def daemon_internal_url(self) -> str:
        """Internal loopback bind URL used only as a silent fallback if canonical HTTPS cannot connect."""
        host = "127.0.0.1" if self.daemon_host in ("0.0.0.0", "::", "") else self.daemon_host
        return f"http://{host}:{self.daemon_port}"

    def candidate_daemon_urls(self) -> list[str]:
        """Return ordered daemon URLs: canonical HTTPS first (default port), then silent internal fallback."""
        urls: list[str] = []
        if self.daemon_port in (DEFAULT_PORT, 0):
            urls.append(self.daemon_base_url)
        internal = self.daemon_internal_url
        if self.daemon_port > 0 and internal not in urls:
            urls.append(internal)
        return urls

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BoardSettings":
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        raw_speech = str(valid.get("speech_daemon_url") or "").strip().rstrip("/")
        if raw_speech in (f"http://127.0.0.1:{8765}", f"http://localhost:{8765}"):
            valid["speech_daemon_url"] = CANONICAL_SPEECH_URL
        return cls(**valid)


class ConfigStore:
    """Thread-safe JSON settings reader/writer."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or get_config_path()

    def load(self) -> BoardSettings:
        settings = BoardSettings()
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    settings = BoardSettings.from_dict(raw)
            except Exception:
                pass
        hosting_file = self.path.parent / "hosting.json"
        if hosting_file.exists():
            try:
                hraw = json.loads(hosting_file.read_text(encoding="utf-8"))
                if isinstance(hraw, dict):
                    hmode = str(hraw.get("mode") or "local_only").strip().lower()
                    htok = str(hraw.get("bearer_token") or "").strip()
                    if hmode == "intranet":
                        settings.daemon_host = "0.0.0.0"
                        settings.daemon_require_auth = True
                        if htok:
                            settings.daemon_token = htok
                    elif hmode == "local_only":
                        settings.daemon_host = DEFAULT_HOST
            except Exception:
                pass
        return settings

    def save(self, settings: BoardSettings) -> BoardSettings:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(settings.to_dict(), indent=2), encoding="utf-8")
        tmp.replace(self.path)
        return settings

    def update(self, **kwargs: Any) -> BoardSettings:
        s = self.load()
        for k, v in kwargs.items():
            if hasattr(s, k) and v is not None:
                setattr(s, k, v)
        if s.daemon_host not in ("127.0.0.1", "localhost", "::1") and not s.daemon_token:
            s.daemon_require_auth = True
            s.daemon_token = secrets.token_urlsafe(24)
        return self.save(s)

    def ensure_daemon_token(self) -> str:
        s = self.load()
        if not s.daemon_token:
            s.daemon_token = secrets.token_urlsafe(24)
            self.save(s)
        return s.daemon_token
