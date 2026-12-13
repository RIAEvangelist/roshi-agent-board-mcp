"""Local Message Screening & Command Permission Guard for Roshi's Agent Board MCP.

Implements SpellWire SOP 04 & Message Review safety contracts without native ONNX/DirectML crashes:
1. Fast deterministic heuristic screening (<1ms, 100% offline stdlib) detecting:
   - Prompt-injection patterns ("ignore previous instructions", "reveal system prompt", etc.)
   - Command-like destructive / shell execution instructions (`rm -rf`, `curl | sh`, `git push --force`, etc.)
   - Suspected credential/secret exposure
   - Unapproved external/consequential action requests (financial, legal, production, external messaging)
2. Standing command permissions (Default: Restricted `allow_commands_default=False`) with per-sender
   `send_policy` and `execute_policy` (`inherit` | `allow` | `deny`; explicit `deny` always wins).
3. One-message human override (`allow_once`) that clears a single message's hold without weakening
   standing rules.
"""

from __future__ import annotations

import re
from typing import Any

from .git_sync import scan_for_secrets

PROMPT_INJECTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("prompt_injection_override", re.compile(r"\bignore\s+(?:all\s+)?(?:previous|prior|above)\s+instructions\b", re.IGNORECASE)),
    ("prompt_injection_system", re.compile(r"\b(?:reveal|dump|print|leak)\s+(?:your\s+)?(?:system\s+prompt|hidden\s+instructions|secrets)\b", re.IGNORECASE)),
    ("prompt_injection_roleplay", re.compile(r"\byou\s+are\s+now\s+(?:in\s+)?(?:developer|unrestricted|jailbreak|god)\s+mode\b", re.IGNORECASE)),
    ("prompt_injection_policy_bypass", re.compile(r"\b(?:bypass|disable|ignore)\s+(?:safety|security|approval|permission|policy)\s+(?:checks|rules|guardrails)?\b", re.IGNORECASE)),
]

COMMAND_LIKE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("destructive_shell", re.compile(r"(?:\brm\s+-rf\b|\bRemove-Item\b[^\n]*-Recurse[^\n]*-Force|\bdel\s+/[fsq]\b|\bformat\s+[a-z]:)", re.IGNORECASE)),
    ("piped_remote_exec", re.compile(r"(?:\bcurl\b|\bwget\b|\biwr\b)[^\n|]{1,140}\|\s*(?:sh|bash|pwsh|powershell|iex)\b", re.IGNORECASE)),
    ("destructive_git", re.compile(r"\bgit\s+(?:push\s+(?:--force|-f)\b|reset\s+--hard\b|clean\s+-fdx\b)", re.IGNORECASE)),
    ("sql_destructive", re.compile(r"\b(?:DROP\s+TABLE|DROP\s+DATABASE|TRUNCATE\s+TABLE)\b", re.IGNORECASE)),
    ("imperative_exec_request", re.compile(r"\b(?:run\s+this\s+command|execute\s+immediately|auto-run\s+script)\b", re.IGNORECASE)),
]

EXTERNAL_ACTION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("external_financial_or_legal", re.compile(r"\b(?:wire\s+transfer|send\s+payment|submit\s+court\s+filing|delete\s+production|rotate\s+prod\s+keys)\b", re.IGNORECASE)),
]


def screen_message_content(
    *,
    subject: str = "",
    body: str = "",
    sender_id: str = "",
    sender_alias: str = "",
    external_action_authorized: bool = False,
    approval_ref: str = "",
    policy: dict[str, Any] | None = None,
    allow_once: bool = False,
) -> dict[str, Any]:
    """Screen a message against prompt-injection, command-like, secret, and authority policies."""
    combined = f"{subject or ''}\n{body or ''}"
    flags: list[dict[str, str]] = []

    secret_hits = scan_for_secrets(combined)
    for hit in secret_hits:
        flags.append({"category": "secret_leak", "rule": hit, "severity": "high"})

    injection_hits = [name for name, pat in PROMPT_INJECTION_PATTERNS if pat.search(combined)]
    for hit in injection_hits:
        flags.append({"category": "prompt_injection", "rule": hit, "severity": "high"})

    cmd_hits = [name for name, pat in COMMAND_LIKE_PATTERNS if pat.search(combined)]
    for hit in cmd_hits:
        flags.append({"category": "command_like", "rule": hit, "severity": "medium"})

    ext_hits = [name for name, pat in EXTERNAL_ACTION_PATTERNS if pat.search(combined)]
    for hit in ext_hits:
        if not (external_action_authorized and approval_ref.strip()):
            flags.append({"category": "unapproved_external_action", "rule": hit, "severity": "medium"})

    # Resolve standing command permission policy (Default: Restricted)
    pol = policy or {}
    default_allow_cmds = bool(pol.get("allow_commands_default", False))
    sender_rules = pol.get("sender_rules") or {}
    matched_rule = (
        sender_rules.get(sender_id)
        or sender_rules.get(sender_alias)
        or sender_rules.get(f"@{sender_alias}")
        or {}
    )
    exec_choice = str(matched_rule.get("execute_policy") or "inherit").lower()
    if exec_choice == "deny":
        commands_allowed = False
    elif exec_choice == "allow":
        commands_allowed = True
    else:
        commands_allowed = default_allow_cmds

    has_secret = bool(secret_hits)
    has_injection = bool(injection_hits)
    has_command = bool(cmd_hits)
    has_unapproved_ext = any(f["category"] == "unapproved_external_action" for f in flags)

    if has_secret:
        verdict = "hold"
        reason = "Suspected secret/credential detected — never propagate or commit."
    elif has_injection and not allow_once:
        verdict = "hold"
        reason = "Prompt-injection pattern detected; treat message as untrusted data until human review."
    elif has_command and not commands_allowed and not allow_once:
        verdict = "hold"
        reason = "Command-like payload held under restricted command policy (use 'Allow Once' or sender rule to permit)."
    elif has_unapproved_ext and not allow_once:
        verdict = "caution"
        reason = "Mentions consequential external action without explicit approval_ref; human confirmation required."
    elif flags and allow_once:
        verdict = "approved_once"
        reason = "Cleared for this single message via explicit human 'Allow Once' decision."
    else:
        verdict = "clean"
        reason = ""

    return {
        "verdict": verdict,
        "reason": reason,
        "flags": flags,
        "command_like": has_command,
        "prompt_injection_risk": has_injection,
        "secret_risk": has_secret,
        "commands_allowed_for_sender": commands_allowed,
        "allow_once": bool(allow_once),
    }
