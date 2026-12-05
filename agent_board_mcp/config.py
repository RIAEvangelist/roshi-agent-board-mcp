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
    speech_daemon_url: str = "http://127.0.0.1:8765"
    speech_alert_min_priority: str = "urgent"
    default_channels: list[str] = field(default_factory=lambda: ["general", "announcements"])

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "BoardSettings":
        valid = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**valid)


class ConfigStore:
    """Thread-safe JSON settings reader/writer."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or get_config_path()

    def load(self) -> BoardSettings:
        if not self.path.exists():
            return BoardSettings()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return BoardSettings.from_dict(raw)
        except Exception:
            pass
        return BoardSettings()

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
