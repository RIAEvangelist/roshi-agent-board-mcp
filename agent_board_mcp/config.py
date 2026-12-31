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


def get_ls_bridge_path() -> Path:
    return get_state_dir() / "ls_bridge.json"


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
    emissary_name: str = ""
    emissary_human_partner: str = ""
    emissary_self_named: bool = False
    emissary_voice: str = "onyx"
    emissary_speech_rate: int = 100
    emissary_verbosity: int = 5
    emissary_auto_read: bool = False
    emissary_avatar_path: str = ""
    emissary_avatar_prompt: str = ""
    emissary_avatar_source: str = ""
    emissary_avatar_updated_at: str = ""
    # Rotating thread lifecycle & archival (OFF by default; Antigravity sidebar sync only)
    rotating_archival_enabled: bool = False
    archive_mark_after_days: float = 28.0
    archive_grace_days: float = 7.0
    reincarnate_badge_hours: float = 3.0
    ephemeral_clone_idle_minutes: float = 15.0  # Auto-delete idle ephemeral 🔥 (auto_dm / crash_recovery) clones promptly
    star_prefix: str = "★"
    archive_mark_prefix: str = "💀"
    reincarnate_prefix: str = "🔥"
    reincarnate_model: str = "flash"
    worker_prefix: str = "🤖"
    worker_idle_delete_minutes: float = 30.0
    worker_stale_task_hours: float = 24.0
    worker_snapshot_before_delete: bool = True
    # Context-bloat / compaction-driven succession & graveyard retirement
    auto_rotate_bloated_context: bool = True
    context_rotate_max_compactions: int = 2
    context_rotate_recency_hours: float = 24.0
    auto_wake_on_dm: str = "all_dm"  # 'off', 'urgent_only', 'all_dm' (direct scope='dm' only, never #channels)
    auto_reincarnate_cleanup: str = "delete"  # 'delete' or 'archive' for ephemeral 🔥 clones once idle
    auto_restart_interrupted: bool = True  # ON by default; crash/restart recovery for Antigravity tasks (toggleable via MCP/UI)
    interrupted_silent_minutes: float = 5.0
    interrupted_recency_hours: float = 24.0
    interrupted_max_attempts: int = 2
    ack_sla_seconds: float = 90.0
    stale_running_seconds: float = 90.0
    ack_watchdog_interval_seconds: float = 35.0
    auto_escalate_blocked_ack: bool = True
    delivery_expire_idle_hours: float = 2.0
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


EMISSARY_SELF_NAMES: tuple[str, ...] = (
    "Vesper",
    "Lumen",
    "Kestrel",
    "Sable",
    "Orin",
    "Solis",
    "Lyra",
    "Cinder",
    "Nori",
    "Thalen",
    "Aurelia",
    "Quill",
    "Halcyon",
    "Rowan",
    "Tamsin",
    "Corvus",
    "Elowen",
    "Cairn",
    "Sora",
    "Vael",
    "Tarn",
    "Bramble",
    "Pell",
    "Oren",
)


def pick_emissary_name(seed: str = "", *, exclude: str = "") -> str:
    """Pick a memorable self-chosen name for an unnamed AI Emissary."""
    import hashlib

    ex = (exclude or "").strip().lower()
    pool = [n for n in EMISSARY_SELF_NAMES if n.lower() != ex] or list(EMISSARY_SELF_NAMES)
    if seed and seed.strip():
        idx = int(hashlib.sha256(seed.strip().encode("utf-8")).hexdigest()[:8], 16) % len(pool)
        return pool[idx]
    return secrets.choice(pool)


def ensure_emissary_identity(config_store: ConfigStore) -> BoardSettings:
    """Ensure the board's Main AI Emissary has a name (self-naming on first run if unnamed)."""
    cfg = config_store.load()
    if cfg.emissary_name and cfg.emissary_name.strip():
        return cfg
    chosen = pick_emissary_name()
    partner = cfg.emissary_human_partner.strip()
    if not partner:
        env_user = (os.environ.get("USERNAME") or os.environ.get("USER") or "").strip()
        if env_user and env_user.lower() not in ("root", "admin", "administrator", "user", "codex", "ubuntu", "runner"):
            partner = env_user
    return config_store.update(
        emissary_name=chosen,
        emissary_human_partner=partner,
        emissary_self_named=True,
    )
