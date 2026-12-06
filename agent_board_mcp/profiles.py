"""Automatic Agent Profile extraction and sanitization helpers.

Extracts clean, human- and AI-readable profile info (initial goal, latest task,
recent activity timeline, subagent detection, and reachability instructions) from
Antigravity transcripts and hook payloads without ever leaking secrets.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .git_sync import scan_for_secrets

USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL | re.IGNORECASE)
WHITESPACE_RE = re.compile(r"\s+")

# Short conversational nudges / reboot continuations that must NOT overwrite an agent's real current_task
_LOW_SIGNAL_EXACT = {
    "ok",
    "okay",
    "k",
    "yes",
    "yep",
    "yeah",
    "yup",
    "no",
    "nope",
    "sure",
    "thanks",
    "thank you",
    "thx",
    "ty",
    "done",
    "start",
    "go",
    "go ahead",
    "proceed",
    "continue",
    "resume",
    "keep going",
    "next",
    "looks good",
    "lgtm",
    "sounds good",
    "great",
    "awesome",
    "cool",
    "nice",
    "perfect",
    "try again",
    "retry",
    "status",
    "ping",
    "hello",
    "hi",
    "hey",
}
_LOW_SIGNAL_PATTERNS = (
    re.compile(r"^(please\s+)?(you\s+should\s+)?(probably\s+)?(resume|continue|proceed|go\s+ahead|keep\s+going|start|retry|try\s+again)\b", re.IGNORECASE),
    re.compile(r"\b(had\s+to\s+restart|restarted\s+(the\s+)?(computer|pc|machine|laptop|system)|rebooted|after\s+(the\s+)?(restart|reboot))\b", re.IGNORECASE),
    re.compile(r"^(yes|yep|yeah|ok|okay|sure|great|nice|awesome|cool|sounds\s+good|looks\s+good)[,!.\s]*(please|thanks|thank\s+you|go\s+ahead|proceed|do\s+it|continue|resume)?[!.\s?]*$", re.IGNORECASE),
)
_TECHNICAL_TOKEN_RE = re.compile(r"([/\\][\w.-]+|\b[a-z0-9_-]+\.(py|ts|tsx|js|json|md|ps1|sh|sql|toml|yaml|yml)\b|https?://|roshi-|task-[0-9a-f]+|hoff-[0-9a-f]+|msg-[0-9a-f]+|@[a-z0-9_-]+)", re.IGNORECASE)


def is_low_signal_prompt(text: str) -> bool:
    """Return True when a user prompt is a short conversational nudge/reboot resume with no real task content."""
    clean = WHITESPACE_RE.sub(" ", (text or "")).strip()
    if not clean:
        return True
    stripped = clean.strip(" .,!?;:\"'`()[]{}-")
    low = stripped.lower()
    if not low or low in _LOW_SIGNAL_EXACT:
        return True
    # Preserve short prompts that carry explicit technical identifiers (files, URLs, task IDs, @aliases, MCP names)
    if _TECHNICAL_TOKEN_RE.search(clean):
        return False
    if len(low) < 24 and len(low.split()) <= 4:
        return True
    if len(low) <= 120:
        for pat in _LOW_SIGNAL_PATTERNS:
            if pat.search(low):
                return True
    return False


def sanitize_activity_text(raw: str, *, max_len: int = 220) -> str:
    """Extract clean, single-line human-readable text; redact if secrets appear."""
    if not raw:
        return ""
    m = USER_REQ_RE.search(raw)
    text = m.group(1) if m else raw
    # Strip <ADDITIONAL_METADATA> or <SYSTEM_MESSAGE> blocks if accidentally attached
    for tag in ("<ADDITIONAL_METADATA>", "<SYSTEM_MESSAGE>", "The following is a <SYSTEM_MESSAGE>"):
        idx = text.find(tag)
        if idx >= 0:
            text = text[:idx]
    text = WHITESPACE_RE.sub(" ", text).strip()
    if not text:
        return ""
    if scan_for_secrets(text):
        return "[activity redacted: contained sensitive token pattern]"
    if len(text) > max_len:
        return text[: max_len - 1].rstrip() + "…"
    return text


def reachability_guide(status: str, reachability: str, alias: str, webhook_url: str = "") -> str:
    st = (status or "idle").lower()
    rc = (reachability or "poll_only").lower()
    if rc == "standby_listener" and st in ("standby", "active"):
        return f"Real-time standby listener armed — DM @{alias} wakes this thread in <100ms."
    if rc == "http_webhook" and webhook_url:
        return f"HTTP webhook active — DM @{alias} dispatches immediately via POST."
    if rc == "hook_active" and st == "active":
        return f"Active right now (hook-connected) — DM @{alias} auto-injects mid-turn before its next step."
    if rc == "hook_active":
        return f"Idle (hook-connected) — DM @{alias} queues durably and auto-injects on its next turn."
    return f"Reachable via board inbox — DM @{alias} and it will see it on its next check_inbox() or sync."


def extract_transcript_profile(transcript_path: str) -> dict[str, Any]:
    """Read compact Antigravity transcript.jsonl (fast, bounded) to build a clean profile."""
    if not transcript_path:
        return {}
    p = Path(transcript_path)
    # Prefer the compact sibling `transcript.jsonl` over `transcript_full.jsonl`
    compact = p.with_name("transcript.jsonl")
    target = compact if compact.exists() else p
    if not target.exists():
        return {}

    is_subagent = False
    first_user_input = ""
    first_subagent_brief = ""
    user_inputs: list[dict[str, str]] = []

    try:
        with target.open("r", encoding="utf-8", errors="replace") as f:
            for idx, line in enumerate(f):
                if idx > 800:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except Exception:
                    continue
                if not isinstance(entry, dict):
                    continue
                src = str(entry.get("source") or "")
                typ = str(entry.get("type") or "")
                content = str(entry.get("content") or "")
                created_at = str(entry.get("created_at") or "")

                if idx == 0 and typ == "SYSTEM_MESSAGE" and src in ("SYSTEM_SDK", "SYSTEM"):
                    is_subagent = True
                    # Look for the subagent's assigned prompt snippet
                    clean = sanitize_activity_text(content, max_len=200)
                    if clean and not clean.startswith("The following is a"):
                        first_subagent_brief = clean

                if typ == "USER_INPUT" and src == "USER_EXPLICIT":
                    clean = sanitize_activity_text(content, max_len=220)
                    if clean:
                        if not first_user_input:
                            first_user_input = clean
                        user_inputs.append({"at": created_at, "summary": clean})
                elif is_subagent and not first_subagent_brief and typ == "USER_INPUT":
                    clean = sanitize_activity_text(content, max_len=200)
                    if clean:
                        first_subagent_brief = clean
    except Exception:
        return {}

    if is_subagent and not user_inputs:
        return {
            "is_subagent": True,
            "client_type": "subagent",
            "initial_goal": first_subagent_brief or "Delegated background subagent task",
            "current_task": first_subagent_brief or "Delegated background subagent task",
            "recent_activities": ([{"at": "", "summary": first_subagent_brief}] if first_subagent_brief else []),
        }

    substantive = [u for u in user_inputs if not is_low_signal_prompt(u.get("summary", ""))]
    recent = (substantive or user_inputs)[-6:]
    latest = recent[-1]["summary"] if recent else first_user_input
    initial = substantive[0]["summary"] if substantive else first_user_input
    return {
        "is_subagent": is_subagent,
        "initial_goal": initial,
        "current_task": latest,
        "recent_activities": recent,
    }
