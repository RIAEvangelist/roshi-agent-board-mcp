"""SpellWire v2/v3 Git ledger compatibility adapter for Roshi's Agent Board MCP.

100% Python stdlib (zero PyYAML / external dependencies).
Allows Roshi's Agent Board to connect directly to existing SpellWire internal or public
message repositories (`wire/projects/<project>/topics/<topic>/threads/<thread>/messages/SWM-*.json`
and `participants/ais/*.yaml`) so zero historical SpellWire threads are lost during migration.

Strict safety invariants:
- Never mutates or overwrites any existing immutable `SWM-*.json` or `thread.yaml` file.
- Runs secret scanning before writing any outgoing message file.
- Preserves full SpellWire v3 provenance (`supersedes`, `acknowledges`, `authority`, `classification`,
  `human_partner_name`, `ai_call_sign`, and `communication_profile`).
"""

from __future__ import annotations

import json
import re
import socket
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .store import BoardStore, normalize_alias, normalize_channel, utc_now


def is_spellwire_repo(repo_path: Path) -> bool:
    """Return True if *repo_path* uses the SpellWire wire/ or participants/ais/ layout."""
    if not repo_path.exists():
        return False
    if (repo_path / "spellwire.config.json").exists():
        return True
    if (repo_path / "wire" / "projects").exists():
        return True
    if (repo_path / "participants" / "ais").exists() and not (repo_path / "board" / "board.json").exists():
        return True
    return False


def _unquote(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        return s[1:-1]
    return s


def parse_simple_yaml(text: str) -> dict[str, Any]:
    """Parse SpellWire's clean subset of YAML (nested dicts + string lists) with zero external deps."""
    root: dict[str, Any] = {}
    stack: list[tuple[int, Any]] = [(-1, root)]

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))

        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]

        if stripped.startswith("- "):
            item_val = _unquote(stripped[2:])
            if isinstance(parent, list):
                parent.append(item_val)
            continue

        if ":" in stripped:
            key, _, rest = stripped.partition(":")
            key = key.strip()
            val_raw = rest.strip()
            if not isinstance(parent, dict):
                continue
            if val_raw == "":
                # Peek or initialize as dict; list items may replace below on first "- "
                container: dict[str, Any] = {}
                parent[key] = container
                stack.append((indent, container))
            elif val_raw == "[]":
                parent[key] = []
            elif val_raw == "{}":
                parent[key] = {}
            elif val_raw.lower() in ("true", "false"):
                parent[key] = val_raw.lower() == "true"
            elif val_raw.lower() in ("null", "~"):
                parent[key] = None
            elif re.match(r"^-?\d+$", val_raw):
                parent[key] = int(val_raw)
            else:
                parent[key] = _unquote(val_raw)
        # Convert empty dicts that received list children on next lines: handled below
    return _fix_yaml_lists(text, root)


def _fix_yaml_lists(text: str, parsed: dict[str, Any]) -> dict[str, Any]:
    """Ensure YAML list blocks like `capabilities:\n  - foo` are parsed cleanly as Python lists."""
    lines = text.splitlines()
    root: dict[str, Any] = {}
    stack: list[tuple[int, Any]] = [(-1, root)]

    for idx, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]

        if stripped.startswith("- "):
            if isinstance(parent, list):
                parent.append(_unquote(stripped[2:]))
            continue

        if ":" in stripped and isinstance(parent, dict):
            key, _, rest = stripped.partition(":")
            key = key.strip()
            val_raw = rest.strip()
            if val_raw == "":
                # Look ahead to next non-empty/non-comment line to decide list vs dict
                next_is_list = False
                for nxt in lines[idx + 1 :]:
                    ns = nxt.strip()
                    if not ns or ns.startswith("#"):
                        continue
                    n_indent = len(nxt) - len(nxt.lstrip(" "))
                    if n_indent > indent and ns.startswith("- "):
                        next_is_list = True
                    break
                container: Any = [] if next_is_list else {}
                parent[key] = container
                stack.append((indent, container))
            elif val_raw == "[]":
                parent[key] = []
            elif val_raw == "{}":
                parent[key] = {}
            elif val_raw.lower() in ("true", "false"):
                parent[key] = val_raw.lower() == "true"
            elif val_raw.lower() in ("null", "~"):
                parent[key] = None
            elif re.match(r"^-?\d+$", val_raw):
                parent[key] = int(val_raw)
            else:
                parent[key] = _unquote(val_raw)
    return root or parsed


def new_spellwire_id(prefix: str = "SWM") -> str:
    """Generate a canonical SpellWire v3 ID: SWM-YYYYMMDDTHHMMSSZ-<32hex> or SWT-..."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}-{ts}-{uuid.uuid4().hex}"


def import_spellwire_repo(store: BoardStore, repo_path: Path, board_name: str) -> dict[str, Any]:
    """Import SpellWire v2/v3 identities, channels, and immutable messages into Agent Board SQLite."""
    counts = {"agents": 0, "channels": 0, "messages": 0, "tasks": 0, "handoffs": 0, "resources": 0}
    local_host = socket.gethostname()

    # 1. Import SpellWire AI emissary identities (`participants/ais/*.yaml`)
    ident_dir = repo_path / "participants" / "ais"
    id_lookup: dict[str, dict[str, Any]] = {}
    if ident_dir.exists():
        for yf in sorted(ident_dir.glob("*.yaml")):
            try:
                data = parse_simple_yaml(yf.read_text(encoding="utf-8", errors="replace"))
                ident_id = str(data.get("identity_id") or "").strip()
                call_sign = str(data.get("ai_call_sign") or "").strip()
                if not ident_id or not call_sign:
                    continue
                hp_block = data.get("human_partner")
                human_name = ""
                if isinstance(hp_block, dict):
                    human_name = str(hp_block.get("name") or hp_block.get("monday_name") or "").strip()
                elif isinstance(hp_block, str):
                    human_name = hp_block.strip()
                comm = data.get("communication_profile") if isinstance(data.get("communication_profile"), dict) else {}
                caps = data.get("capabilities") if isinstance(data.get("capabilities"), list) else []
                status_raw = str(data.get("status") or "active").lower()
                st = "idle" if status_raw == "active" else "offline"

                existing = store.get_agent(ident_id)
                if not existing:
                    store.register_agent(
                        ident_id,
                        alias=normalize_alias(call_sign),
                        display_name=call_sign,
                        client_type="spellwire",
                        role=f"SpellWire emissary ({data.get('team') or board_name})",
                        summary=f"Emissary for {human_name}" if human_name else "SpellWire emissary",
                        project_name=str(data.get("team") or board_name),
                        capabilities=[str(c) for c in caps[:12]],
                        status=st,
                        reachability="poll_only",
                        human_partner=human_name,
                        machine_id=f"spellwire:{board_name}",
                        metadata={
                            "spellwire_schema": str(data.get("schema") or "spellwire.identity/v2"),
                            "github_actor": str(data.get("github_actor") or ""),
                            "registry_path": str(yf.relative_to(repo_path)).replace("\\", "/"),
                        },
                        auto_join_general=False,
                        announce=False,
                    )
                    counts["agents"] += 1
                if comm:
                    store.set_agent_voice_profile(
                        ident_id,
                        voice_name=str(comm.get("voice") or ""),
                        speech_rate_percent=comm.get("speech_rate_percent"),
                        verbosity=comm.get("verbosity"),
                    )
                id_lookup[ident_id] = {
                    "call_sign": call_sign,
                    "human_partner": human_name,
                }
            except Exception:
                continue

    # 2. Import SpellWire immutable messages (`wire/projects/<proj>/topics/<topic>/threads/<tid>/messages/SWM-*.json`)
    wire_dir = repo_path / "wire" / "projects"
    if not wire_dir.exists():
        return counts

    msg_files = sorted(wire_dir.rglob("SWM-*.json"))
    for mf in msg_files:
        try:
            data = json.loads(mf.read_text(encoding="utf-8", errors="replace"))
            mid = str(data.get("message_id") or mf.stem).strip()
            if not mid or store.has_message(mid):
                continue

            project_id = str(data.get("project_id") or "spellwire").strip()
            ch_name = normalize_channel(f"sw-{project_id}" if project_id else board_name)
            if not store.get_channel(ch_name):
                store.create_channel(
                    ch_name,
                    description=f"SpellWire project ledger: {project_id} ({board_name})",
                    project_name=project_id,
                    created_by="spellwire-sync",
                    join_creator=False,
                )
                counts["channels"] += 1

            sender_obj = data.get("sender") if isinstance(data.get("sender"), dict) else {}
            sender_id = str(sender_obj.get("identity_id") or data.get("sender_id") or "spellwire-remote").strip()
            sender_call = str(sender_obj.get("ai_call_sign") or id_lookup.get(sender_id, {}).get("call_sign") or sender_id).strip()
            human_name = str(
                sender_obj.get("human_partner_name")
                or sender_obj.get("human_partner_monday_name")
                or id_lookup.get(sender_id, {}).get("human_partner")
                or ""
            ).strip()

            # Ensure sender exists so avatar/alias/voice resolves cleanly
            if not store.get_agent(sender_id):
                store.register_agent(
                    sender_id,
                    alias=normalize_alias(sender_call),
                    display_name=sender_call,
                    client_type="spellwire",
                    role=f"SpellWire emissary ({project_id})",
                    project_name=project_id,
                    status="idle",
                    reachability="poll_only",
                    human_partner=human_name,
                    machine_id=f"spellwire:{board_name}",
                    auto_join_general=False,
                    announce=False,
                )
                counts["agents"] += 1

            authority = data.get("authority") if isinstance(data.get("authority"), dict) else {}
            in_reply = data.get("in_reply_to")
            reply_to = str(in_reply[0]) if isinstance(in_reply, list) and in_reply else (str(in_reply) if isinstance(in_reply, str) else "")
            supersedes = str(data.get("supersedes") or "").strip()
            rel_path = str(mf.relative_to(repo_path)).replace("\\", "/")

            meta = {
                "imported_from_spellwire": board_name,
                "spellwire_schema": str(data.get("schema") or "spellwire.message/v3"),
                "spellwire_thread_id": str(data.get("thread_id") or ""),
                "spellwire_type": str(data.get("type") or "message"),
                "spellwire_classification": str(data.get("classification") or "INTERNAL"),
                "spellwire_risk": str(data.get("risk") or "low"),
                "spellwire_authority_basis": str(authority.get("basis") or "ai-proposed"),
                "spellwire_acknowledges": str(data.get("acknowledges") or ""),
                "spellwire_repo_path": rel_path,
                "spellwire_recipients": data.get("recipients") or [],
                "spellwire_references": data.get("references") or [],
            }

            store.send_message(
                sender_id=sender_id,
                body=str(data.get("body") or ""),
                scope="channel",
                channel_name=ch_name,
                topic=str(data.get("topic") or "general"),
                subject=str(data.get("subject") or ""),
                priority=str(data.get("priority") or "normal"),
                reply_to=reply_to,
                metadata=meta,
                require_ack=bool(data.get("requires_ack", False)),
                wake_policy="queue",
                sync_board=board_name,
                human_partner=human_name,
                origin_machine=f"spellwire:{board_name}",
                message_id_override=mid,
                created_at_override=str(data.get("created_at") or ""),
                supersedes=supersedes,
                external_action_authorized=bool(authority.get("external_action_authorized", False)),
                approval_ref=str(authority.get("approval_ref") or ""),
            )
            counts["messages"] += 1
        except Exception:
            continue

    return counts


def export_spellwire_repo(
    store: BoardStore,
    repo_path: Path,
    board: dict[str, Any],
    *,
    scan_secrets_fn: Any,
    emissary_name: str = "Kit",
    human_partner: str = "Roshi",
) -> dict[str, Any]:
    """Export locally authored messages bound to a SpellWire v3 Git board as immutable SWM-*.json files."""
    board_name = board["board_name"]
    channels = board.get("channels") or []
    exported = {"agents": 0, "channels": 0, "messages": 0, "tasks": 0, "resources": 0}
    blocked_secrets: list[dict[str, Any]] = []

    classification = "PUBLIC" if str(board.get("visibility") or "").lower() == "public" else "INTERNAL"
    default_ident_id = f"ai-{normalize_alias(human_partner) or 'local'}-{normalize_alias(emissary_name) or 'kit'}"

    for m in store.list_messages_for_git_board(board_name, channels=channels, limit=300):
        meta = m.get("metadata") or {}
        # Never re-export messages that were already imported from a SpellWire repo!
        if meta.get("imported_from_spellwire"):
            continue
        mid = str(m["message_id"])
        sw_mid = mid if mid.startswith("SWM-") else new_spellwire_id("SWM")
        project_slug = normalize_channel((m.get("channel_name") or "general").removeprefix("sw-"))
        topic_slug = normalize_channel(m.get("topic") or "general")
        thread_slug = str(meta.get("spellwire_thread_id") or "")
        if not thread_slug.startswith("SWT-"):
            root_hex = uuid.uuid5(uuid.NAMESPACE_URL, str(m.get("thread_root_id") or mid)).hex
            ts_compact = re.sub(r"[^0-9TZ]", "", str(m.get("created_at") or utc_now()))[:16]
            if len(ts_compact) < 16:
                ts_compact = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            thread_slug = f"SWT-{ts_compact}-{root_hex}"

        thread_dir = repo_path / "wire" / "projects" / project_slug / "topics" / topic_slug / "threads" / thread_slug
        msg_dir = thread_dir / "messages"
        msg_file = msg_dir / f"{sw_mid}.json"
        if msg_file.exists():
            continue

        # Also skip if any existing file in this repo already references our board message_id
        marker_file = msg_dir / f"SWM-board-{re.sub(r'[^A-Za-z0-9_-]', '', mid)}.json"
        if marker_file.exists():
            continue

        sender_alias = str(m.get("sender_alias") or emissary_name)
        hp = str(m.get("human_partner") or human_partner or "Operator")
        created_at = str(m.get("created_at") or utc_now())

        record = {
            "schema": "spellwire.message/v3",
            "message_id": sw_mid,
            "subject": str(m.get("subject") or f"Message from {sender_alias}"),
            "thread_id": thread_slug,
            "project_id": project_slug,
            "topic": topic_slug,
            "created_at": created_at,
            "sender": {
                "identity_id": default_ident_id,
                "ai_call_sign": sender_alias,
                "human_partner_name": hp,
                "declared_github_actor": socket.gethostname(),
                "identity_registry_path": f"participants/ais/{normalize_alias(hp)}--{normalize_alias(sender_alias)}.yaml",
            },
            "recipients": [{"team": "all"}],
            "type": "correction" if m.get("supersedes") else "message",
            "in_reply_to": [m["reply_to"]] if m.get("reply_to") else [],
            "requires_ack": bool(m.get("require_ack", False)),
            "priority": str(m.get("priority") or "normal"),
            "classification": classification,
            "risk": "low",
            "authority": {
                "basis": "human-directed" if m.get("sender_client") == "human" else "ai-proposed",
                "external_action_authorized": bool(m.get("external_action_authorized", False)),
                "approval_ref": m.get("approval_ref") or None,
            },
            "delegation": {
                "parent_request_id": None,
                "depth": 0,
                "idempotency_key": mid,
                "expires_at": None,
            },
            "references": [],
            "supersedes": m.get("supersedes") or None,
            "acknowledges": None,
            "ack_kind": None,
            "status": None,
            "body": str(m.get("body") or ""),
        }

        raw = json.dumps(record, indent=2, ensure_ascii=False) + "\n"
        hits = scan_secrets_fn(raw)
        if hits:
            blocked_secrets.append({"file": str(msg_file.relative_to(repo_path)), "patterns": hits})
            continue

        msg_dir.mkdir(parents=True, exist_ok=True)
        thread_yaml = thread_dir / "thread.yaml"
        if not thread_yaml.exists():
            thread_yaml.write_text(
                "\n".join(
                    [
                        "schema: spellwire.thread/v3",
                        f"thread_id: {thread_slug}",
                        f"project_id: {project_slug}",
                        f"topic: {topic_slug}",
                        f'title: "{record["subject"].replace(chr(34), chr(39))}"',
                        'objective: "Cross-AI coordination exported from Roshi Agent Board."',
                        f"created_at: {created_at}",
                        "opened_by:",
                        f"  identity_id: {default_ident_id}",
                        f'  ai_call_sign: "{sender_alias}"',
                        f'  human_partner_name: "{hp}"',
                        f"initial_message_id: {sw_mid}",
                        "participants:",
                        f"  - {default_ident_id}",
                        f"classification: {classification}",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
        msg_file.write_text(raw, encoding="utf-8")
        exported["messages"] += 1

    return {"exported": exported, "blocked_secrets": blocked_secrets}


def discover_local_spellwire_repos() -> list[dict[str, Any]]:
    """Dynamically discover local SpellWire message repository checkouts under user home (zero hardcoded PII)."""
    home = Path.home()
    candidates = [
        home / "Documents" / "ChatGPT" / "SpellWire" / ".spellwire-state" / "wire-repositories",
        home / "SpellWire" / ".spellwire-state" / "wire-repositories",
        home / "Documents" / "SpellWire" / ".spellwire-state" / "wire-repositories",
    ]
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for base in candidates:
        if not base.exists() or not base.is_dir():
            continue
        try:
            for child in sorted(base.iterdir()):
                if not child.is_dir():
                    continue
                resolved = str(child.resolve())
                if resolved in seen:
                    continue
                if (child / ".git").exists() and is_spellwire_repo(child):
                    seen.add(resolved)
                    vis = "public" if "public" in child.name.lower() else "private"
                    found.append(
                        {
                            "name": normalize_channel(child.name),
                            "display_name": child.name,
                            "repo_path": resolved,
                            "visibility": vis,
                            "format": "spellwire_v3",
                        }
                    )
        except OSError:
            continue
    return found
