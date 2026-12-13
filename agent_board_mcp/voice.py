"""SpellWire-compatible two-voice local narration engine backed by Roshi's Speech MCP.

100% Python stdlib. Bridges to Roshi's Speech MCP (https://roshi.speech.local/ — Kokoro-82M fast,
Qwen3-TTS GPU, NVIDIA Magpie TTS) with instant browser Web Speech API fallback when Speech MCP
is not running.

Implements SpellWire's two-part narration protocol:
  1. Main Emissary (e.g. Kit) introduces sender, human partner, and subject in its own voice.
  2. Sender's chosen voice & speech rate reads the clean Markdown-stripped message body.
"""

from __future__ import annotations

import json
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .config import CANONICAL_SPEECH_URL, BoardSettings

# Canonical SpellWire voice aliases mapped to Kokoro-82M voice IDs in Roshi's Speech MCP
SPELLWIRE_VOICES: dict[str, dict[str, str]] = {
    "onyx": {"label": "Onyx (Warm Baritone)", "kokoro": "bm_george"},
    "alloy": {"label": "Alloy (Balanced Neutral)", "kokoro": "af_heart"},
    "ash": {"label": "Ash (Crisp Tenor)", "kokoro": "am_adam"},
    "ballad": {"label": "Ballad (Storyteller)", "kokoro": "bm_lewis"},
    "coral": {"label": "Coral (Warm Expressive)", "kokoro": "af_bella"},
    "echo": {"label": "Echo (Clear Studio)", "kokoro": "am_michael"},
    "fable": {"label": "Fable (British Crisp)", "kokoro": "bf_isabella"},
    "nova": {"label": "Nova (Bright Clear)", "kokoro": "af_nova"},
    "sage": {"label": "Sage (Calm Analytical)", "kokoro": "bf_emma"},
    "shimmer": {"label": "Shimmer (Light Airy)", "kokoro": "af_sky"},
}

_CODE_FENCE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_RAW_URL_RE = re.compile(r"https?://\S+")
_MD_MARKERS_RE = re.compile(r"[#*_~>|]+")
_MULTI_WS_RE = re.compile(r"\s+")

_SPEECH_STATUS_CACHE: tuple[float, dict[str, Any]] | None = None


def normalize_voice(voice: str, fallback: str = "onyx") -> str:
    v = (voice or "").strip().lower()
    if v in SPELLWIRE_VOICES:
        return v
    # Also allow raw Kokoro voice IDs like af_heart, bm_george, etc.
    if re.match(r"^[a-z]{2}_[a-z0-9_]+$", v):
        return v
    return fallback if fallback in SPELLWIRE_VOICES else "onyx"


def normalize_speech_rate(rate_percent: int | float | None, fallback: int = 100) -> int:
    try:
        val = int(round(float(rate_percent)))  # type: ignore[arg-type]
    except Exception:
        val = fallback
    return max(50, min(200, val))


def normalize_verbosity(verbosity: int | None, fallback: int = 5) -> int:
    try:
        val = int(verbosity)  # type: ignore[arg-type]
    except Exception:
        val = fallback
    return max(1, min(10, val))


def resolve_kokoro_voice(voice: str) -> str:
    v = normalize_voice(voice)
    if v in SPELLWIRE_VOICES:
        return SPELLWIRE_VOICES[v]["kokoro"]
    return v


def strip_markdown_for_speech(text: str, *, max_chars: int = 4000) -> str:
    """Convert Markdown text into clean, natural spoken text without raw formatting noise."""
    s = str(text or "")
    s = _CODE_FENCE_RE.sub(" (code snippet omitted) ", s)
    s = _MD_LINK_RE.sub(r"\1", s)
    s = _INLINE_CODE_RE.sub(r"\1", s)
    s = _RAW_URL_RE.sub("a link", s)
    s = _MD_MARKERS_RE.sub(" ", s)
    s = _MULTI_WS_RE.sub(" ", s).strip()
    if len(s) > max_chars:
        s = s[: max_chars - 1].rstrip() + "..."
    return s


def build_narration_parts(
    message: dict[str, Any],
    settings: BoardSettings,
    sender_agent: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build SpellWire-style two-part narration (Main Emissary intro -> Sender voice body)."""
    emissary_name = (settings.emissary_name or "Kit").strip()
    emissary_voice = normalize_voice(settings.emissary_voice, "onyx")
    emissary_rate = normalize_speech_rate(settings.emissary_speech_rate, 100) / 100.0

    sender_name = (
        (sender_agent or {}).get("display_name")
        or message.get("sender_alias")
        or message.get("sender_id")
        or "an agent"
    )
    human_partner = message.get("human_partner") or (sender_agent or {}).get("human_partner") or ""
    sender_voice = normalize_voice((sender_agent or {}).get("voice_name") or "", fallback=emissary_voice)
    sender_rate = normalize_speech_rate((sender_agent or {}).get("speech_rate_percent") or settings.emissary_speech_rate, 100) / 100.0

    scope = str(message.get("scope") or "channel")
    where = f"in channel {message.get('channel_name')}" if scope == "channel" and message.get("channel_name") else (
        "as a direct message" if scope == "dm" else "as a global broadcast"
    )
    partner_phrase = f", emissary for {human_partner}," if human_partner else ""
    subject = str(message.get("subject") or "").strip()
    subj_phrase = f" Subject: {subject}." if subject else ""
    voice_cue = (
        f" Their message follows in their {sender_voice} voice."
        if sender_voice != emissary_voice
        else ""
    )
    superseded_by = message.get("superseded_by") or []
    sup_warn = (
        f"Warning. This message was superseded by correction {superseded_by[-1]}. Treat that linked correction as current. "
        if superseded_by
        else ""
    )
    corr_cue = (
        f" This is a correction to message {message['supersedes']}."
        if message.get("supersedes")
        else ""
    )
    ext_auth = (
        f" External action is authorized under approval reference {message.get('approval_ref') or 'specified'}."
        if message.get("external_action_authorized")
        else ""
    )

    intro = f"{sup_warn}{emissary_name} here. Message from {sender_name}{partner_phrase} {where}.{subj_phrase}{corr_cue}{ext_auth}{voice_cue}"
    spoken_body = strip_markdown_for_speech(str(message.get("body") or ""))

    parts: list[dict[str, Any]] = [
        {
            "role": "emissary-intro",
            "speaker": emissary_name,
            "voice": emissary_voice,
            "kokoro_voice": resolve_kokoro_voice(emissary_voice),
            "speed": round(emissary_rate, 2),
            "text": intro,
        }
    ]
    if spoken_body:
        parts.append(
            {
                "role": "sender-body",
                "speaker": str(sender_name),
                "voice": sender_voice,
                "kokoro_voice": resolve_kokoro_voice(sender_voice),
                "speed": round(sender_rate, 2),
                "text": spoken_body,
            }
        )
    return parts


def _speech_candidates(settings: BoardSettings | None = None) -> list[str]:
    base = (settings.speech_daemon_url if settings else CANONICAL_SPEECH_URL).strip().rstrip("/") or CANONICAL_SPEECH_URL
    cands = [base]
    # Silent internal loopback fallback if canonical HTTPS isn't proxying Speech MCP
    port = 8765
    cfg_path = Path.home() / ".roshi-speech-mcp" / "config.json"
    if cfg_path.exists():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("daemon_port"):
                port = int(raw["daemon_port"])
        except Exception:
            pass
    internal = f"http://127.0.0.1:{port}"
    if internal not in cands:
        cands.append(internal)
    return cands


def _tcp_open(url: str, timeout: float = 0.15) -> bool:
    try:
        p = urllib.parse.urlparse(url)
        host = p.hostname or "127.0.0.1"
        port = p.port or (443 if p.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _local_opener() -> urllib.request.OpenerDirector:
    ctx = ssl._create_unverified_context()
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx),
    )


def inspect_speech_mcp(settings: BoardSettings | None = None, *, force_refresh: bool = False) -> dict[str, Any]:
    """Quick non-blocking check of Roshi's Speech MCP trigger daemon (https://roshi.speech.local/)."""
    global _SPEECH_STATUS_CACHE
    if not force_refresh and _SPEECH_STATUS_CACHE is not None:
        ts, cached = _SPEECH_STATUS_CACHE
        if time.monotonic() - ts < 10.0:
            return dict(cached)

    out: dict[str, Any] = {
        "speech_mcp_online": False,
        "speech_url": f"{CANONICAL_SPEECH_URL}/",
        "backend": "browser_web_speech",
        "voices": SPELLWIRE_VOICES,
        "endpoint_used": "",
    }
    opener = _local_opener()
    for base in _speech_candidates(settings):
        if not _tcp_open(base, timeout=0.18):
            continue
        try:
            req = urllib.request.Request(f"{base}/health", method="GET")
            with opener.open(req, timeout=1.0) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8", errors="replace"))
                    out.update(
                        {
                            "speech_mcp_online": True,
                            "backend": "roshi_speech_mcp",
                            "endpoint_used": base,
                            "engine_info": data if isinstance(data, dict) else {},
                        }
                    )
                    break
        except Exception:
            continue
    _SPEECH_STATUS_CACHE = (time.monotonic(), dict(out))
    return out


def synthesize_via_speech_mcp(
    text: str,
    *,
    voice: str = "onyx",
    speed: float = 1.0,
    settings: BoardSettings | None = None,
) -> tuple[bytes, str] | None:
    """Synthesize local neural speech via Roshi's Speech MCP (/v1/audio/speech) -> (audio_bytes, mime)."""
    clean = strip_markdown_for_speech(text)
    if not clean:
        return None
    status = inspect_speech_mcp(settings)
    if not status.get("speech_mcp_online"):
        return None
    base = str(status.get("endpoint_used") or "").rstrip("/")
    if not base:
        return None

    kokoro_voice = resolve_kokoro_voice(voice)
    spd = max(0.5, min(2.0, float(speed or 1.0)))
    payload = json.dumps(
        {
            "model": "tts-1",
            "input": clean,
            "voice": kokoro_voice,
            "speed": spd,
            "response_format": "wav",
        }
    ).encode("utf-8")
    token = os.environ.get("ROSHI_SPEECH_DAEMON_TOKEN", "").strip()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    opener = _local_opener()
    try:
        req = urllib.request.Request(f"{base}/v1/audio/speech", data=payload, headers=headers, method="POST")
        with opener.open(req, timeout=25.0) as resp:
            if resp.status == 200:
                audio = resp.read()
                ctype = resp.headers.get("Content-Type", "audio/wav")
                if audio:
                    return (audio, ctype)
    except Exception:
        return None
    return None
