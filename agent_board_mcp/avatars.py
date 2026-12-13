"""Local Agent Icon / Avatar generation & Roshi Model Manager image-gen bridge.

100% Python stdlib core (opportunistically uses Pillow if installed for PNG resize/alpha matting).
Coordinates local AI image generation exclusively through Roshi's Model Manager
(https://roshi.models.local/) or user-configured local image servers (stable-diffusion.cpp,
ComfyUI, Diffusers, Automatic1111/Forge, OpenAI-compatible /v1/images/generations) — never
spawning unmanaged GPU model processes silently.

When no local diffusion model is installed yet, provides:
1. Automatic discovery of matching Roshi MCP / workspace transparent logos (assets/logo.png).
2. Crisp, deterministic, transparent-background role-aware SVG emblems (zero external deps).
3. Durable local-AI icon request queueing so agents or users can request custom icons and
   fulfill them in one click once a local image model is available in Model Manager.
"""

from __future__ import annotations

import base64
import hashlib
import html
import io
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from .config import CANONICAL_MODELS_URL, BoardSettings, get_avatars_dir

MAX_AVATAR_BYTES = 2 * 1024 * 1024  # 2 MB cap
ALLOWED_EXTENSIONS = {".png", ".svg", ".webp", ".jpg", ".jpeg"}
MIME_BY_EXT = {
    ".png": "image/png",
    ".svg": "image/svg+xml; charset=utf-8",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}
EXT_BY_MIME = {
    "image/png": ".png",
    "image/svg+xml": ".svg",
    "image/webp": ".webp",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
}

_SVG_SCRIPT_RE = re.compile(r"<\s*script\b[^>]*>.*?<\s*/\s*script\s*>", re.IGNORECASE | re.DOTALL)
_SVG_EVENT_RE = re.compile(r"\son[a-z]+\s*=\s*(['\"]).*?\1", re.IGNORECASE | re.DOTALL)
_SVG_JS_HREF_RE = re.compile(r"(href|xlink:href)\s*=\s*(['\"])\s*javascript:.*?\2", re.IGNORECASE | re.DOTALL)


def _safe_agent_slug(agent_id: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "_", (agent_id or "agent").strip()).strip("._")
    return cleaned[:80] or "agent"


def _slug_norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def _loopback_opener() -> urllib.request.OpenerDirector:
    ctx = ssl._create_unverified_context()
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        urllib.request.HTTPSHandler(context=ctx),
    )


def _http_json(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    timeout: float = 5.0,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    hdrs = {"Accept": "application/json", **(headers or {})}
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    opener = _loopback_opener()
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return (resp.status, json.loads(raw))
            except Exception:
                return (resp.status, raw)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        try:
            return (exc.code, json.loads(raw))
        except Exception:
            return (exc.code, {"error": raw or str(exc)})


def _http_bytes(url: str, *, timeout: float = 15.0) -> bytes:
    req = urllib.request.Request(url, method="GET")
    opener = _loopback_opener()
    with opener.open(req, timeout=timeout) as resp:
        data = resp.read(MAX_AVATAR_BYTES + 1)
        if len(data) > MAX_AVATAR_BYTES:
            raise ValueError("Generated image exceeded 2 MB limit")
        return data


def _model_manager_candidates() -> list[str]:
    env_url = os.environ.get("ROSHI_MODEL_MANAGER_URL", "").strip().rstrip("/")
    cands: list[str] = []
    if env_url:
        cands.append(env_url)
    cands.append(CANONICAL_MODELS_URL)
    # Silent internal loopback fallback if canonical HTTPS proxy isn't active
    cfg_path = Path.home() / ".roshi-model-manager-mcp" / "config.json"
    port = 8790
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


def _mm_request(path: str, *, method: str = "GET", payload: dict[str, Any] | None = None, timeout: float = 4.0) -> tuple[str | None, int, Any]:
    token = os.environ.get("ROSHI_MODEL_DAEMON_TOKEN", "").strip()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    for base in _model_manager_candidates():
        try:
            code, data = _http_json(f"{base}{path}", method=method, payload=payload, timeout=timeout, headers=headers)
            if code < 500:
                return (base, code, data)
        except Exception:
            continue
    return (None, 0, None)


_LOCAL_IMAGE_GEN_CACHE: tuple[float, dict[str, Any]] | None = None


def _tcp_port_open(url: str, timeout: float = 0.15) -> bool:
    try:
        parsed = urllib.parse.urlparse(url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_direct_endpoint(url: str, timeout: float = 1.2) -> dict[str, Any] | None:
    if not _tcp_port_open(url, timeout=0.15):
        return None
    base = url.rstrip("/")
    # 1. ComfyUI
    try:
        code, data = _http_json(f"{base}/system_stats", timeout=timeout)
        if code == 200 and isinstance(data, dict) and ("system" in data or "devices" in data):
            return {"provider": "comfyui", "endpoint_url": base, "runner_id": "comfyui", "model_name": "ComfyUI"}
    except Exception:
        pass
    # 2. Automatic1111 / Forge
    try:
        code, data = _http_json(f"{base}/sdapi/v1/sd-models", timeout=timeout)
        if code == 200 and isinstance(data, list):
            first = str(data[0].get("title") or data[0].get("model_name") or "SD WebUI") if data and isinstance(data[0], dict) else "SD WebUI"
            return {"provider": "automatic1111", "endpoint_url": base, "runner_id": "automatic1111", "model_name": first}
    except Exception:
        pass
    # 3. OpenAI-compatible image server (sd-server, diffusers worker, LocalAI)
    for probe_path in ("/v1/models", "/health"):
        try:
            code, data = _http_json(f"{base}{probe_path}", timeout=timeout)
            if code == 200:
                model_name = "Local Image Server"
                if isinstance(data, dict):
                    if isinstance(data.get("data"), list) and data["data"]:
                        model_name = str(data["data"][0].get("id") or model_name)
                    elif data.get("model"):
                        model_name = str(data["model"])
                return {
                    "provider": "openai_compatible",
                    "endpoint_url": base,
                    "runner_id": "openai_compatible",
                    "model_name": model_name,
                }
        except Exception:
            continue
    return None


def inspect_local_image_gen(settings: BoardSettings | None = None, *, force_refresh: bool = False) -> dict[str, Any]:
    """Inspect local AI image generation availability via Roshi's Model Manager and local endpoints."""
    global _LOCAL_IMAGE_GEN_CACHE
    custom_url = (
        os.environ.get("ROSHI_IMAGE_GEN_URL", "").strip()
        or (settings.image_gen_url.strip() if settings else "")
    )
    if not force_refresh and not custom_url and _LOCAL_IMAGE_GEN_CACHE is not None:
        ts, cached = _LOCAL_IMAGE_GEN_CACHE
        if time.monotonic() - ts < 10.0:
            return dict(cached)
    result: dict[str, Any] = {
        "available": False,
        "ready_now": False,
        "provider": "none",
        "runner_id": "",
        "model_name": "",
        "endpoint_url": "",
        "model_manager_online": False,
        "model_manager_url": f"{CANONICAL_MODELS_URL}/",
        "availability": "not_installed",
        "installed_models": [],
        "recommended_install": [],
        "setup_hint": (
            "Install a local image runner & model via Roshi's Model Manager "
            "(https://roshi.models.local/) or roshi-environment-mcp "
            "manage_models(action='install_runner', runner_id='stable-diffusion.cpp')."
        ),
    }

    # 1. Explicit configured local image endpoint takes priority if reachable
    if custom_url:
        hit = _probe_direct_endpoint(custom_url, timeout=1.5)
        if hit:
            result.update(
                {
                    "available": True,
                    "ready_now": True,
                    "provider": hit["provider"],
                    "runner_id": hit["runner_id"],
                    "model_name": hit["model_name"],
                    "endpoint_url": hit["endpoint_url"],
                    "availability": "running",
                }
            )
            return result

    # 2. Query Roshi's Model Manager (Boss of the Model Work Day) — bounded timeout so UI never blocks
    mm_base, code, resolved = _mm_request("/api/v1/tasks/resolve?task=image", timeout=1.5)
    if mm_base and code == 200 and isinstance(resolved, dict):
        result["model_manager_online"] = True
        avail = str(resolved.get("availability") or "not_installed")
        result["availability"] = avail
        running_managed = resolved.get("running_managed_models") or []
        running_ext = resolved.get("running_external_matches") or []
        installed = resolved.get("installed_candidates") or []
        recommended = resolved.get("recommended_to_install") or []
        result["installed_models"] = [
            {
                "model_id": m.get("model_id", ""),
                "display_name": m.get("display_name", ""),
                "preferred_runner": m.get("preferred_runner", ""),
                "file_path": m.get("file_path", ""),
                "estimated_vram_mb": m.get("estimated_vram_mb"),
            }
            for m in installed[:8]
            if isinstance(m, dict)
        ]
        result["recommended_install"] = [
            {
                "curated_id": r.get("curated_id", ""),
                "display_name": r.get("display_name", ""),
                "preferred_runner": r.get("preferred_runner", ""),
                "source_uri": r.get("source_uri", ""),
                "estimated_vram_mb": r.get("estimated_vram_mb"),
                "disk_gb": r.get("disk_gb"),
                "fits_current_free_vram": r.get("fits_current_free_vram"),
                "notes": r.get("notes", ""),
            }
            for r in recommended[:4]
            if isinstance(r, dict)
        ]

        if running_managed:
            m0 = running_managed[0]
            result.update(
                {
                    "available": True,
                    "ready_now": True,
                    "provider": "model_manager",
                    "runner_id": str(m0.get("runner_id") or m0.get("preferred_runner") or ""),
                    "model_name": str(m0.get("display_name") or m0.get("model_id") or "Local Image Model"),
                    "endpoint_url": str(m0.get("endpoint_url") or ""),
                }
            )
            return result
        if running_ext:
            e0 = running_ext[0]
            result.update(
                {
                    "available": True,
                    "ready_now": True,
                    "provider": str(e0.get("kind") or e0.get("runner_id") or "openai_compatible"),
                    "runner_id": str(e0.get("runner_id") or e0.get("kind") or ""),
                    "model_name": str(e0.get("model_name") or e0.get("label") or "External Image Server"),
                    "endpoint_url": str(e0.get("endpoint_url") or ""),
                }
            )
            return result
        if installed:
            c0 = installed[0]
            result.update(
                {
                    "available": True,
                    "ready_now": False,
                    "provider": "model_manager",
                    "runner_id": str(c0.get("preferred_runner") or ""),
                    "model_name": str(c0.get("display_name") or c0.get("model_id") or "Installed Image Model"),
                    "endpoint_url": "",
                }
            )
            return result

    # 3. Quick loopback scan for standard local image-gen servers if user started one manually
    for candidate_url in ("http://127.0.0.1:8082", "http://127.0.0.1:8188", "http://127.0.0.1:7860", "http://127.0.0.1:8087"):
        hit = _probe_direct_endpoint(candidate_url, timeout=0.4)
        if hit:
            result.update(
                {
                    "available": True,
                    "ready_now": True,
                    "provider": hit["provider"],
                    "runner_id": hit["runner_id"],
                    "model_name": hit["model_name"],
                    "endpoint_url": hit["endpoint_url"],
                    "availability": "running",
                }
            )
            _LOCAL_IMAGE_GEN_CACHE = (time.monotonic(), dict(result))
            return result

    _LOCAL_IMAGE_GEN_CACHE = (time.monotonic(), dict(result))
    return result


def build_avatar_prompt(agent: dict[str, Any], *, custom_prompt: str = "", style: str = "badge") -> str:
    """Build a crisp, transparent-friendly emblem prompt tailored to the agent's profile."""
    if custom_prompt and custom_prompt.strip():
        base = custom_prompt.strip()
    else:
        name = str(agent.get("display_name") or agent.get("alias") or "AI Agent").strip()
        role = str(agent.get("role") or "").strip()
        project = str(agent.get("project_name") or "").strip()
        bio = str(agent.get("bio") or agent.get("summary") or "").strip()[:140]
        parts = [f"Iconic minimal circular medallion emblem for '{name}'"]
        if project:
            parts.append(f"project {project}")
        if role:
            parts.append(f"role: {role}")
        elif bio:
            parts.append(bio)
        base = ", ".join(parts)

    style_key = (style or "badge").strip().lower()
    style_hints = {
        "badge": "modern minimalist circular brushed-gold and luminous cyan Zen enso medallion icon, centered symmetrical emblem filling 80 percent of the square frame, crisp vector-like clarity, soft studio glow, deep midnight-indigo background, no text, no letters, no watermark",
        "mascot": "stylized minimal futuristic guardian avatar portrait centered inside a circular brushed-gold and cyan Zen ring filling 80 percent of the square frame, crisp edges, balanced studio lighting, deep slate background, no text, no watermark",
        "emblem": "sleek geometric heraldic tech emblem, brushed gold and glowing teal linework, centered symmetrical icon filling 80 percent of the square frame on deep dark navy background, high contrast, crisp detail, no text",
        "minimal": "ultra-clean flat minimalist app icon symbol, warm gold and sky blue highlights, centered filling 78 percent of the square frame, crisp vector silhouette, deep slate background, no text",
    }
    hint = style_hints.get(style_key, style_hints["badge"])
    return f"{base}. {hint}."


def _sanitize_svg(raw_svg: bytes) -> bytes:
    text = raw_svg.decode("utf-8", errors="replace")
    if "<svg" not in text.lower():
        raise ValueError("Invalid SVG content: missing <svg> root element")
    text = _SVG_SCRIPT_RE.sub("", text)
    text = _SVG_EVENT_RE.sub("", text)
    text = _SVG_JS_HREF_RE.sub("", text)
    return text.encode("utf-8")


def _normalize_raster_png(raw_bytes: bytes, *, size: int = 256, circular_mask: bool = False) -> bytes:
    """Normalize PNG/WebP/JPG to crisp 256x256 RGBA PNG when Pillow is available."""
    try:
        from PIL import Image, ImageDraw  # type: ignore[import-untyped]

        with Image.open(io.BytesIO(raw_bytes)) as img:
            rgba = img.convert("RGBA")
            # Center-crop square
            w, h = rgba.size
            side = min(w, h)
            left = (w - side) // 2
            top = (h - side) // 2
            rgba = rgba.crop((left, top, left + side, top + side))
            if side != size:
                resample = getattr(Image, "Resampling", Image).LANCZOS
                rgba = rgba.resize((size, size), resample)
            if circular_mask:
                # Apply smooth circular alpha medallion mask so opaque AI backgrounds stay sleek on any theme
                mask = Image.new("L", (size * 2, size * 2), 0)
                draw = ImageDraw.Draw(mask)
                pad = 4
                draw.ellipse((pad, pad, size * 2 - pad, size * 2 - pad), fill=255)
                mask = mask.resize((size, size), getattr(Image, "Resampling", Image).LANCZOS)
                existing_alpha = rgba.getchannel("A")
                # Combine masks: min(existing_alpha, circle_mask)
                from PIL import ImageChops  # type: ignore[import-untyped]

                rgba.putalpha(ImageChops.darker(existing_alpha, mask))
            out = io.BytesIO()
            rgba.save(out, format="PNG", optimize=True)
            return out.getvalue()
    except Exception:
        return raw_bytes


def _write_avatar_file(agent_id: str, data: bytes, ext: str, *, avatars_dir: Path | None = None) -> Path:
    ext_clean = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
    if ext_clean not in ALLOWED_EXTENSIONS:
        raise ValueError(f"Unsupported avatar format '{ext}'")
    if len(data) > MAX_AVATAR_BYTES:
        raise ValueError(f"Avatar exceeds {MAX_AVATAR_BYTES // (1024 * 1024)} MB limit")
    if ext_clean == ".svg":
        data = _sanitize_svg(data)
    root = Path(avatars_dir) if avatars_dir else get_avatars_dir()
    root.mkdir(parents=True, exist_ok=True)
    slug = _safe_agent_slug(agent_id)
    # Remove any previous avatar file with a different extension for this agent
    for old_ext in ALLOWED_EXTENSIONS:
        old = root / f"{slug}{old_ext}"
        if old.exists() and old_ext != ext_clean:
            try:
                old.unlink()
            except OSError:
                pass
    dest = root / f"{slug}{ext_clean}"
    tmp = root / f".{slug}.{os.getpid()}.tmp"
    tmp.write_bytes(data)
    os.replace(tmp, dest)
    return dest


def save_avatar_from_path(
    agent_id: str,
    source_path: str | Path,
    *,
    avatars_dir: Path | None = None,
    normalize_png: bool = False,
) -> Path:
    src = Path(source_path).expanduser().resolve()
    if not src.exists() or not src.is_file():
        raise FileNotFoundError(f"Avatar source file not found: {src}")
    ext = src.suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        raise ValueError(f"Unsupported avatar file extension '{ext}'. Allowed: {sorted(ALLOWED_EXTENSIONS)}")
    raw = src.read_bytes()
    if ext == ".svg":
        return _write_avatar_file(agent_id, raw, ".svg", avatars_dir=avatars_dir)
    if normalize_png:
        raw = _normalize_raster_png(raw, size=256, circular_mask=False)
        return _write_avatar_file(agent_id, raw, ".png", avatars_dir=avatars_dir)
    return _write_avatar_file(agent_id, raw, ext, avatars_dir=avatars_dir)


def save_uploaded_avatar(
    agent_id: str,
    data_b64: str,
    *,
    mime_type: str = "image/png",
    filename: str = "",
    avatars_dir: Path | None = None,
) -> Path:
    payload = (data_b64 or "").strip()
    detected_mime = (mime_type or "").split(";")[0].strip().lower()
    if payload.startswith("data:"):
        header, _, payload = payload.partition(",")
        m = re.match(r"data:([^;]+)", header, re.IGNORECASE)
        if m:
            detected_mime = m.group(1).strip().lower()
    raw = base64.b64decode(payload, validate=False)
    if not raw:
        raise ValueError("Empty avatar payload")
    ext = EXT_BY_MIME.get(detected_mime, "")
    if not ext and filename:
        cand = Path(filename).suffix.lower()
        if cand in ALLOWED_EXTENSIONS:
            ext = cand
    if not ext:
        if raw[:8] == b"\x89PNG\r\n\x1a\n":
            ext = ".png"
        elif raw.lstrip()[:4].lower() in (b"<svg", b"<?xm"):
            ext = ".svg"
        elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            ext = ".webp"
        elif raw[:3] == b"\xff\xd8\xff":
            ext = ".jpg"
        else:
            raise ValueError("Could not detect supported image format (PNG, SVG, WebP, JPG)")
    if ext in (".png", ".jpg", ".jpeg", ".webp"):
        raw = _normalize_raster_png(raw, size=256, circular_mask=False)
        ext = ".png"
    return _write_avatar_file(agent_id, raw, ext, avatars_dir=avatars_dir)


def discover_project_logo(agent: dict[str, Any]) -> Path | None:
    """Discover a crisp transparent project/plugin logo matching this agent's workspace or project."""
    ws = str(agent.get("workspace_path") or "").strip()
    if ws:
        ws_path = Path(ws).expanduser()
        for rel in ("assets/logo.png", "assets/icon.png", "logo.png"):
            cand = ws_path / rel
            if cand.exists() and cand.is_file():
                return cand

    # Build normalized candidate names from project_name, alias, display_name
    raw_names = [
        str(agent.get("project_name") or ""),
        str(agent.get("alias") or ""),
        str(agent.get("display_name") or ""),
    ]
    needles = {_slug_norm(n) for n in raw_names if len(_slug_norm(n)) >= 5}
    if not needles:
        return None

    # Search installed Roshi plugins and scratch repos for an exact/strong slug match
    search_roots = [
        Path.home() / ".gemini" / "config" / "plugins",
        Path.home() / ".gemini" / "antigravity" / "scratch",
    ]
    for root in search_roots:
        if not root.exists() or not root.is_dir():
            continue
        try:
            for child in sorted(root.iterdir()):
                if not child.is_dir():
                    continue
                logo = child / "assets" / "logo.png"
                if not logo.exists() or not logo.is_file():
                    continue
                dir_slug = _slug_norm(child.name)
                short_slug = dir_slug.removeprefix("roshi").removesuffix("mcp")
                for needle in needles:
                    needle_short = needle.removeprefix("roshi").removesuffix("mcp")
                    if (
                        needle == dir_slug
                        or (short_slug and len(short_slug) >= 5 and (needle == short_slug or needle_short == short_slug))
                        or (dir_slug in needle and len(dir_slug) >= 8)
                    ):
                        return logo
        except OSError:
            continue
    return None


def _pick_emblem_motif(agent: dict[str, Any], prompt: str = "") -> tuple[str, str, str]:
    """Select (motif_key, primary_accent, secondary_accent) from agent role/project/client/prompt."""
    hay = " ".join(
        [
            str(agent.get("display_name") or ""),
            str(agent.get("alias") or ""),
            str(agent.get("role") or ""),
            str(agent.get("project_name") or ""),
            str(agent.get("bio") or ""),
            str(agent.get("client_type") or ""),
            prompt or "",
        ]
    ).lower()

    client = str(agent.get("client_type") or "").lower()
    # Accent palette tuned for high contrast on dark AND light backgrounds
    palettes = {
        "antigravity": ("#38bdf8", "#d4a853"),
        "codex": ("#34d399", "#d4a853"),
        "claude_code": ("#f59e0b", "#38bdf8"),
        "hermes": ("#c084fc", "#38bdf8"),
        "human": ("#22d3ee", "#f59e0b"),
        "subagent": ("#94a3b8", "#38bdf8"),
    }
    c1, c2 = palettes.get(client, ("#38bdf8", "#d4a853"))

    rules: list[tuple[tuple[str, ...], str, tuple[str, str] | None]] = [
        (("board", "dispatch", "kanban", "bus", "coordinator", "hub"), "board", ("#38bdf8", "#d4a853")),
        (("server", "port", "keisaku", "firewall", "security", "guardian", "proxy"), "shield", ("#34d399", "#d4a853")),
        (("model", "vram", "gpu", "llm", "neural", "inference", "diffusion", "quant"), "neural", ("#c084fc", "#38bdf8")),
        (("speech", "voice", "tts", "audio", "record", "transcri", "diariz", "mic"), "wave", ("#22d3ee", "#d4a853")),
        (("legal", "court", "filing", "tyler", "docket", "attorney", "law"), "scales", ("#d4a853", "#38bdf8")),
        (("chat", "message", "sms", "signal", "mail", "dm"), "chat", ("#38bdf8", "#34d399")),
        (("disk", "storage", "space", "bloat", "clean"), "disk", ("#f59e0b", "#38bdf8")),
        (("research", "search", "eval", "decision", "paper", "audit", "neon", "science"), "compass", ("#22d3ee", "#c084fc")),
        (("env", "plugin", "market", "install", "package"), "cube", ("#d4a853", "#34d399")),
        (("code", "codex", "dev", "build", "git", "debug", "test", "cli"), "terminal", ("#34d399", "#38bdf8")),
    ]
    for keywords, motif, pal in rules:
        if any(k in hay for k in keywords):
            if pal and client not in ("codex", "hermes", "claude_code"):
                c1, c2 = pal
            return (motif, c1, c2)
    return ("constellation", c1, c2)


def generate_svg_emblem(
    agent: dict[str, Any],
    *,
    prompt: str = "",
    avatars_dir: Path | None = None,
) -> Path:
    """Generate a crisp, transparent-background role-aware SVG medallion icon (100% offline, zero deps)."""
    aid = str(agent.get("agent_id") or agent.get("alias") or "agent")
    seed = int(hashlib.sha256(f"{aid}:{prompt}".encode("utf-8")).hexdigest()[:8], 16)
    motif, c1, c2 = _pick_emblem_motif(agent, prompt=prompt)
    rot = (seed % 7) * 18 - 54  # subtle unique Zen enso brush rotation per agent
    gid = f"g{seed & 0xffff:04x}"

    initials = re.sub(
        r"[^A-Za-z0-9]",
        "",
        str(agent.get("display_name") or agent.get("alias") or "AI"),
    )[:2].upper() or "AI"

    motif_svg = {
        "board": f"""
          <rect x="38" y="38" width="52" height="44" rx="7" fill="none" stroke="{c1}" stroke-width="3.2"/>
          <path d="M38 49 H90" stroke="{c2}" stroke-width="3.2"/>
          <rect x="44" y="55" width="16" height="9" rx="2.5" fill="{c1}" fill-opacity="0.28" stroke="{c1}" stroke-width="1.8"/>
          <rect x="44" y="68" width="16" height="8" rx="2.5" fill="{c1}" fill-opacity="0.2" stroke="{c1}" stroke-width="1.8"/>
          <rect x="66" y="55" width="18" height="21" rx="2.5" fill="{c2}" fill-opacity="0.22" stroke="{c2}" stroke-width="1.8"/>
          <circle cx="52" cy="59.5" r="2.6" fill="{c2}"/><circle cx="75" cy="61" r="2.6" fill="{c2}"/>
          <path d="M54 59.5 L73 61" stroke="{c2}" stroke-width="1.8" stroke-linecap="round"/>
        """,
        "shield": f"""
          <path d="M64 34 L88 43 V63 C88 78 77 89 64 95 C51 89 40 78 40 63 V43 Z" fill="{c1}" fill-opacity="0.14" stroke="{c1}" stroke-width="3.2" stroke-linejoin="round"/>
          <path d="M51 64 L59 64 L63 54 L68 73 L72 64 L78 64" fill="none" stroke="{c2}" stroke-width="3" stroke-linecap="round" stroke-linejoin="round"/>
        """,
        "neural": f"""
          <polygon points="64,34 89,49 89,79 64,94 39,79 39,49" fill="{c1}" fill-opacity="0.12" stroke="{c1}" stroke-width="3"/>
          <circle cx="64" cy="64" r="9" fill="{c2}" fill-opacity="0.28" stroke="{c2}" stroke-width="2.6"/>
          <circle cx="64" cy="42" r="3.5" fill="{c1}"/><circle cx="82" cy="53" r="3.5" fill="{c1}"/><circle cx="82" cy="75" r="3.5" fill="{c1}"/>
          <circle cx="64" cy="86" r="3.5" fill="{c1}"/><circle cx="46" cy="75" r="3.5" fill="{c1}"/><circle cx="46" cy="53" r="3.5" fill="{c1}"/>
          <path d="M64 46 V55 M64 73 V82 M49 55 L56 59 M72 69 L79 73 M79 55 L72 59 M56 69 L49 73" stroke="{c2}" stroke-width="2" stroke-linecap="round"/>
        """,
        "wave": f"""
          <path d="M40 64 V64 M48 53 V75 M56 44 V84 M64 38 V90 M72 46 V82 M80 54 V74 M88 61 V67" stroke="url(#{gid})" stroke-width="4.4" stroke-linecap="round"/>
        """,
        "scales": f"""
          <path d="M64 38 V86 M48 86 H80 M44 48 H84" stroke="{c2}" stroke-width="3.2" stroke-linecap="round"/>
          <path d="M46 48 L39 66 H53 Z M82 48 L75 66 H89 Z" fill="{c1}" fill-opacity="0.18" stroke="{c1}" stroke-width="2.4" stroke-linejoin="round"/>
          <circle cx="64" cy="38" r="4" fill="{c2}"/>
        """,
        "chat": f"""
          <path d="M38 44 H80 A6 6 0 0 1 86 50 V70 A6 6 0 0 1 80 76 H56 L44 86 V76 H38 A6 6 0 0 1 32 70 V50 A6 6 0 0 1 38 44 Z" fill="{c1}" fill-opacity="0.14" stroke="{c1}" stroke-width="3" stroke-linejoin="round"/>
          <circle cx="49" cy="60" r="3.2" fill="{c2}"/><circle cx="60" cy="60" r="3.2" fill="{c2}"/><circle cx="71" cy="60" r="3.2" fill="{c2}"/>
        """,
        "disk": f"""
          <circle cx="64" cy="64" r="26" fill="{c1}" fill-opacity="0.12" stroke="{c1}" stroke-width="3"/>
          <circle cx="64" cy="64" r="15" fill="none" stroke="{c2}" stroke-width="2.6" stroke-dasharray="16 8"/>
          <circle cx="64" cy="64" r="5" fill="{c2}"/>
        """,
        "compass": f"""
          <circle cx="64" cy="64" r="25" fill="none" stroke="{c1}" stroke-width="2.6" stroke-dasharray="6 4"/>
          <polygon points="64,35 72,58 93,64 72,70 64,93 56,70 35,64 56,58" fill="{c2}" fill-opacity="0.22" stroke="{c2}" stroke-width="2.6" stroke-linejoin="round"/>
          <circle cx="64" cy="64" r="4" fill="{c1}"/>
        """,
        "cube": f"""
          <polygon points="64,35 89,49 89,78 64,92 39,78 39,49" fill="{c1}" fill-opacity="0.14" stroke="{c1}" stroke-width="3" stroke-linejoin="round"/>
          <path d="M39 49 L64 63 L89 49 M64 63 V92" fill="none" stroke="{c2}" stroke-width="2.8" stroke-linejoin="round"/>
        """,
        "terminal": f"""
          <rect x="36" y="40" width="56" height="48" rx="8" fill="{c1}" fill-opacity="0.12" stroke="{c1}" stroke-width="3"/>
          <path d="M46 56 L56 64 L46 72 M62 72 H78" fill="none" stroke="{c2}" stroke-width="3.4" stroke-linecap="round" stroke-linejoin="round"/>
        """,
        "constellation": f"""
          <path d="M44 50 L64 40 L84 54 L76 80 L48 76 Z" fill="{c1}" fill-opacity="0.12" stroke="{c1}" stroke-width="2.2"/>
          <circle cx="44" cy="50" r="3.4" fill="{c2}"/><circle cx="64" cy="40" r="3.8" fill="{c1}"/><circle cx="84" cy="54" r="3.4" fill="{c2}"/>
          <circle cx="76" cy="80" r="3.4" fill="{c1}"/><circle cx="48" cy="76" r="3.4" fill="{c2}"/>
          <text x="64" y="68" text-anchor="middle" font-family="ui-monospace,Consolas,monospace" font-weight="800" font-size="18" fill="#f8fafc">{html.escape(initials)}</text>
        """,
    }[motif]

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" width="256" height="256" role="img" aria-label="{html.escape(str(agent.get('display_name') or agent.get('alias') or 'Agent'))}">
  <defs>
    <linearGradient id="{gid}" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="{c1}"/>
      <stop offset="100%" stop-color="{c2}"/>
    </linearGradient>
    <radialGradient id="{gid}bg" cx="35%" cy="30%" r="70%">
      <stop offset="0%" stop-color="#15243b"/>
      <stop offset="100%" stop-color="#09111f"/>
    </radialGradient>
  </defs>
  <circle cx="64" cy="64" r="50" fill="url(#{gid}bg)" fill-opacity="0.94" stroke="{c1}" stroke-opacity="0.32" stroke-width="2"/>
  <g transform="rotate({rot} 64 64)">
    <circle cx="64" cy="64" r="57" fill="none" stroke="url(#{gid})" stroke-width="6.5" stroke-linecap="round" stroke-dasharray="298 62"/>
  </g>
  {motif_svg}
</svg>
"""
    return _write_avatar_file(aid, svg.encode("utf-8"), ".svg", avatars_dir=avatars_dir)


def _generate_via_openai_images(endpoint_url: str, prompt: str, *, model_name: str = "", size: int = 512) -> bytes:
    payload: dict[str, Any] = {
        "prompt": prompt,
        "n": 1,
        "size": f"{size}x{size}",
        "response_format": "b64_json",
    }
    if model_name:
        payload["model"] = model_name
    code, data = _http_json(
        f"{endpoint_url.rstrip('/')}/v1/images/generations",
        method="POST",
        payload=payload,
        timeout=180.0,
    )
    if code >= 400 or not isinstance(data, dict):
        raise RuntimeError(f"Local /v1/images/generations returned HTTP {code}: {data}")
    items = data.get("data") or []
    if not items or not isinstance(items[0], dict):
        raise RuntimeError(f"Local /v1/images/generations returned no image data: {data}")
    if items[0].get("b64_json"):
        return base64.b64decode(items[0]["b64_json"])
    if items[0].get("url"):
        return _http_bytes(str(items[0]["url"]))
    raise RuntimeError("Local /v1/images/generations response missing b64_json and url")


def _generate_via_automatic1111(endpoint_url: str, prompt: str, *, model_name: str = "", size: int = 512) -> bytes:
    low = (model_name or "").lower()
    is_schnell = "schnell" in low or "flux" in low
    is_fast = is_schnell or any(k in low for k in ("turbo", "lightning", "lcm"))
    payload = {
        "prompt": prompt,
        "negative_prompt": "" if is_schnell else "text, letters, watermark, blurry, deformed, ugly, low quality, signature",
        "width": size,
        "height": size,
        "steps": 4 if is_fast else 20,
        "cfg_scale": 1.0 if is_schnell else (1.5 if is_fast else 6.5),
    }
    code, data = _http_json(
        f"{endpoint_url.rstrip('/')}/sdapi/v1/txt2img",
        method="POST",
        payload=payload,
        timeout=180.0,
    )
    if code >= 400 or not isinstance(data, dict) or not data.get("images"):
        raise RuntimeError(f"Automatic1111 /sdapi/v1/txt2img failed (HTTP {code}): {data}")
    return base64.b64decode(str(data["images"][0]).split(",")[-1])


def _generate_via_comfyui(endpoint_url: str, prompt: str, *, model_name: str = "", size: int = 512) -> bytes:
    base = endpoint_url.rstrip("/")
    # Discover first available checkpoint from ComfyUI object_info
    ckpt = model_name
    code, info = _http_json(f"{base}/object_info/CheckpointLoaderSimple", timeout=5.0)
    if code == 200 and isinstance(info, dict):
        try:
            ckpts = info["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"][0]
            if ckpts and (not ckpt or ckpt not in ckpts):
                ckpt = ckpts[0]
        except Exception:
            pass
    if not ckpt:
        raise RuntimeError("ComfyUI is running, but no CheckpointLoaderSimple model was found.")
    workflow = {
        "3": {
            "class_type": "KSampler",
            "inputs": {
                "seed": int(time.time()) & 0x7FFFFFFF,
                "steps": 16,
                "cfg": 6.5,
                "sampler_name": "euler",
                "scheduler": "normal",
                "denoise": 1.0,
                "model": ["4", 0],
                "positive": ["6", 0],
                "negative": ["7", 0],
                "latent_image": ["5", 0],
            },
        },
        "4": {"class_type": "CheckpointLoaderSimple", "inputs": {"ckpt_name": ckpt}},
        "5": {"class_type": "EmptyLatentImage", "inputs": {"width": size, "height": size, "batch_size": 1}},
        "6": {"class_type": "CLIPTextEncode", "inputs": {"text": prompt, "clip": ["4", 1]}},
        "7": {"class_type": "CLIPTextEncode", "inputs": {"text": "text, letters, watermark, blurry", "clip": ["4", 1]}},
        "8": {"class_type": "VAEDecode", "inputs": {"samples": ["3", 0], "vae": ["4", 2]}},
        "9": {"class_type": "SaveImage", "inputs": {"filename_prefix": "roshi_agent_avatar", "images": ["8", 0]}},
    }
    code, queued = _http_json(f"{base}/prompt", method="POST", payload={"prompt": workflow}, timeout=15.0)
    if code >= 400 or not isinstance(queued, dict) or not queued.get("prompt_id"):
        raise RuntimeError(f"ComfyUI /prompt rejected request (HTTP {code}): {queued}")
    pid = queued["prompt_id"]
    deadline = time.monotonic() + 180.0
    while time.monotonic() < deadline:
        time.sleep(1.0)
        hcode, hist = _http_json(f"{base}/history/{pid}", timeout=5.0)
        if hcode == 200 and isinstance(hist, dict) and pid in hist:
            outputs = hist[pid].get("outputs") or {}
            for node_out in outputs.values():
                imgs = node_out.get("images") or []
                if imgs:
                    img0 = imgs[0]
                    qs = urllib.parse.urlencode(
                        {
                            "filename": img0["filename"],
                            "subfolder": img0.get("subfolder", ""),
                            "type": img0.get("type", "output"),
                        }
                    )
                    return _http_bytes(f"{base}/view?{qs}", timeout=15.0)
    raise RuntimeError("Timed out waiting for ComfyUI image generation")


def _generate_via_sd_cpp_cli(binary_path: str, model_path: str, prompt: str, *, out_png: Path, size: int = 512) -> bytes:
    out_png.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        binary_path,
        "-m",
        model_path,
        "-p",
        prompt,
        "-n",
        "text, letters, watermark, blurry, low quality",
        "-W",
        str(size),
        "-H",
        str(size),
        "--steps",
        "4" if "schnell" in model_path.lower() or "turbo" in model_path.lower() else "16",
        "-o",
        str(out_png),
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=240.0, creationflags=flags)
    if proc.returncode != 0 or not out_png.exists():
        raise RuntimeError(f"stable-diffusion.cpp CLI failed: {(proc.stderr or proc.stdout).strip()[:400]}")
    return out_png.read_bytes()


def generate_agent_avatar(
    agent: dict[str, Any],
    *,
    prompt: str = "",
    style: str = "badge",
    backend: str = "auto",
    settings: BoardSettings | None = None,
    avatars_dir: Path | None = None,
    size: int = 512,
    circular_mask: bool = True,
) -> dict[str, Any]:
    """Generate an icon for *agent* via Local AI (Model Manager), Project Logo, or Transparent SVG Emblem.

    Modes (backend):
      - "auto": Try local AI image gen (Model Manager / local endpoint) -> matching Project Logo -> Transparent SVG Emblem.
      - "local_ai": Use local AI image gen via Model Manager. If unavailable, queues request & returns fallback SVG + setup info.
      - "project_logo": Use matching workspace/Roshi plugin assets/logo.png (fallback SVG if none).
      - "svg_emblem": Always generate a crisp transparent-background role-aware SVG emblem (instant, 0 GPU).
    """
    aid = str(agent.get("agent_id") or "")
    alias = str(agent.get("alias") or aid[:8] or "agent")
    mode = (backend or (settings.image_gen_backend if settings else "auto") or "auto").strip().lower()
    full_prompt = build_avatar_prompt(agent, custom_prompt=prompt, style=style)

    # 1. Explicit SVG Emblem mode
    if mode == "svg_emblem":
        dest = generate_svg_emblem(agent, prompt=prompt, avatars_dir=avatars_dir)
        return {
            "status": "generated",
            "avatar_path": str(dest),
            "avatar_source": "svg_emblem",
            "avatar_status": "ready",
            "avatar_prompt": prompt.strip() or full_prompt,
            "backend_used": "svg_emblem",
        }

    # 2. Explicit Project Logo mode
    if mode == "project_logo":
        logo = discover_project_logo(agent)
        if logo is not None:
            dest = save_avatar_from_path(aid, logo, avatars_dir=avatars_dir, normalize_png=True)
            return {
                "status": "generated",
                "avatar_path": str(dest),
                "avatar_source": "project_logo",
                "avatar_status": "ready",
                "avatar_prompt": prompt.strip(),
                "backend_used": "project_logo",
                "source_logo": str(logo),
            }
        dest = generate_svg_emblem(agent, prompt=prompt, avatars_dir=avatars_dir)
        return {
            "status": "generated",
            "avatar_path": str(dest),
            "avatar_source": "svg_emblem",
            "avatar_status": "ready",
            "avatar_prompt": prompt.strip() or full_prompt,
            "backend_used": "svg_emblem",
            "note": "No matching project logo found; generated transparent SVG role emblem instead.",
        }

    # 3. Try Local AI Image Generation (coordinated via Roshi's Model Manager or local server)
    local_info = inspect_local_image_gen(settings)
    if local_info.get("available"):
        provider = str(local_info.get("provider") or "")
        endpoint = str(local_info.get("endpoint_url") or "")
        model_name = str(local_info.get("model_name") or "")
        runner_id = str(local_info.get("runner_id") or "")
        lease_id = ""
        mm_base: str | None = None

        try:
            if provider == "model_manager":
                mm_base, ecode, ensured = _mm_request(
                    "/api/v1/tasks/ensure",
                    method="POST",
                    payload={
                        "task": "image",
                        "owner": "roshi-agent-board-mcp",
                        "purpose": f"agent-avatar:{alias}",
                    },
                    timeout=90.0,
                )
                if isinstance(ensured, dict):
                    if ensured.get("status") == "insufficient_vram":
                        fallback = generate_svg_emblem(agent, prompt=prompt, avatars_dir=avatars_dir)
                        return {
                            "status": "queued_insufficient_vram",
                            "avatar_path": str(fallback),
                            "avatar_source": "svg_emblem",
                            "avatar_status": "requested",
                            "avatar_prompt": prompt.strip() or full_prompt,
                            "backend_used": "svg_emblem",
                            "memory_plan": ensured.get("memory_plan"),
                            "note": "GPU VRAM is tight; queued local AI icon request and applied transparent SVG emblem for now.",
                        }
                    lease_id = str(ensured.get("lease_id") or (ensured.get("lease") or {}).get("lease_id") or "")
                    inst = ensured.get("instance") or ensured
                    endpoint = str(inst.get("endpoint_url") or endpoint)
                    runner_id = str(inst.get("runner_id") or runner_id)
                    model_name = str(inst.get("display_name") or inst.get("model_name") or model_name)

            raw_img: bytes | None = None
            if endpoint:
                if runner_id == "comfyui" or provider == "comfyui":
                    raw_img = _generate_via_comfyui(endpoint, full_prompt, model_name=model_name, size=size)
                elif provider == "automatic1111" or runner_id in ("automatic1111", "stable-diffusion.cpp"):
                    try:
                        raw_img = _generate_via_automatic1111(endpoint, full_prompt, model_name=model_name, size=size)
                    except Exception:
                        if runner_id == "stable-diffusion.cpp":
                            raw_img = _generate_via_openai_images(endpoint, full_prompt, model_name=model_name, size=size)
                        else:
                            raise
                else:
                    raw_img = _generate_via_openai_images(endpoint, full_prompt, model_name=model_name, size=size)
            elif runner_id == "stable-diffusion.cpp":
                # Check if Model Manager knows the sd binary + model file for CLI oneshot
                _, rcode, rdata = _mm_request("/api/v1/runners", timeout=4.0)
                sd_bin = ""
                if rcode == 200 and isinstance(rdata, dict):
                    for r in rdata.get("runners") or []:
                        if r.get("runner_id") == "stable-diffusion.cpp" and r.get("binary_path"):
                            sd_bin = str(r["binary_path"])
                            break
                cands = local_info.get("installed_models") or []
                model_file = str(cands[0].get("file_path") or "") if cands else ""
                if sd_bin and model_file and Path(sd_bin).exists() and Path(model_file).exists():
                    tmp_out = (Path(avatars_dir) if avatars_dir else get_avatars_dir()) / f".sd_{_safe_agent_slug(aid)}.png"
                    try:
                        raw_img = _generate_via_sd_cpp_cli(sd_bin, model_file, full_prompt, out_png=tmp_out, size=size)
                    finally:
                        if tmp_out.exists():
                            try:
                                tmp_out.unlink()
                            except OSError:
                                pass

            if raw_img:
                final_png = _normalize_raster_png(raw_img, size=256, circular_mask=circular_mask)
                dest = _write_avatar_file(aid, final_png, ".png", avatars_dir=avatars_dir)
                return {
                    "status": "generated",
                    "avatar_path": str(dest),
                    "avatar_source": "local_ai",
                    "avatar_status": "ready",
                    "avatar_prompt": prompt.strip() or full_prompt,
                    "backend_used": runner_id or provider,
                    "model_name": model_name,
                }
        except Exception as exc:
            local_error = str(exc)
        else:
            local_error = "Local image runner did not return an image payload."
        finally:
            if lease_id and mm_base:
                try:
                    _http_json(
                        f"{mm_base}/api/v1/leases/release",
                        method="POST",
                        payload={"lease_id": lease_id},
                        timeout=3.0,
                    )
                except Exception:
                    pass
    else:
        local_error = ""

    # 4. Graceful offline fallback when no local diffusion model is installed (or failed)
    # In "auto" mode without a custom prompt, prefer matching Roshi project transparent logo first!
    if mode == "auto" and not prompt.strip():
        logo = discover_project_logo(agent)
        if logo is not None:
            dest = save_avatar_from_path(aid, logo, avatars_dir=avatars_dir, normalize_png=True)
            return {
                "status": "generated",
                "avatar_path": str(dest),
                "avatar_source": "project_logo",
                "avatar_status": "ready",
                "avatar_prompt": "",
                "backend_used": "project_logo",
                "source_logo": str(logo),
                "local_image_gen": local_info,
            }

    # Generate crisp transparent SVG emblem right away, and queue local_ai request if requested/custom prompt
    dest = generate_svg_emblem(agent, prompt=prompt, avatars_dir=avatars_dir)
    queue_request = mode == "local_ai" or bool(prompt.strip())
    return {
        "status": "queued_for_local_ai" if queue_request else "generated",
        "avatar_path": str(dest),
        "avatar_source": "svg_emblem",
        "avatar_status": "requested" if queue_request else "ready",
        "avatar_prompt": prompt.strip() or full_prompt,
        "backend_used": "svg_emblem",
        "local_image_gen": local_info,
        "local_ai_error": local_error,
        "note": (
            "Applied a crisp transparent SVG emblem now and queued your prompt for local AI generation "
            "once an image model (e.g. FLUX.1 Schnell via stable-diffusion.cpp) is installed in Roshi's Model Manager."
            if queue_request
            else "No local image generation model installed yet; applied crisp transparent SVG role emblem."
        ),
    }


def build_emissary_logo_prompt(emissary_name: str, human_partner: str = "", *, custom_prompt: str = "", style: str = "emblem") -> str:
    """Build a crisp, distinctive celestial emblem prompt for the user's Main AI Emissary."""
    if custom_prompt and custom_prompt.strip():
        base = custom_prompt.strip()
    else:
        name = (emissary_name or "Emissary").strip()
        base = (
            f"Iconic personal crest medallion emblem for '{name}', Main AI Emissary and voice bridge, "
            "a sculpted glowing celestial compass-star intertwined with a delicate brushed-gold Zen enso ring and luminous teal filament arcs"
        )
    style_key = (style or "emblem").strip().lower()
    style_hints = {
        "emblem": "centered symmetrical luxury app icon filling 82 percent of the square frame, brushed champagne gold and luminous cyan-teal glow on deep midnight-indigo slate background, crisp geometric studio clarity, balanced lighting, no text, no letters, no watermark",
        "badge": "modern minimalist circular brushed-gold and luminous cyan Zen enso medallion icon, centered symmetrical emblem filling 82 percent of the square frame, crisp vector-like clarity, deep midnight-indigo background, no text, no letters",
        "mascot": "stylized minimal celestial emissary guardian silhouette inside a circular brushed-gold Zen ring filling 82 percent of the square frame, luminous cyan accents, studio lighting, deep midnight slate background, no text, no watermark",
        "minimal": "ultra-clean flat minimalist heraldic star-and-ring emblem, warm champagne gold and glowing sky-cyan highlights, centered filling 80 percent of the square frame, deep slate background, no text",
    }
    hint = style_hints.get(style_key, style_hints["emblem"])
    return f"{base}. {hint}."


def generate_emissary_logo(
    emissary_name: str,
    human_partner: str = "",
    *,
    prompt: str = "",
    style: str = "emblem",
    backend: str = "auto",
    settings: BoardSettings | None = None,
    avatars_dir: Path | None = None,
) -> dict[str, Any]:
    """Generate a custom logo for the Main AI Emissary using Local AI (FLUX.1 Schnell) with crisp SVG fallback."""
    full_prompt = build_emissary_logo_prompt(emissary_name, human_partner, custom_prompt=prompt, style=style)
    synth_agent = {
        "agent_id": "emissary-main",
        "alias": "emissary-main",
        "display_name": emissary_name or "Emissary",
        "role": "Main AI Emissary",
        "project_name": "Agent Board",
        "client_type": "antigravity",
        "bio": f"Main AI Emissary{(' for ' + human_partner) if human_partner else ''}",
    }
    return generate_agent_avatar(
        synth_agent,
        prompt=full_prompt,
        style=style,
        backend=backend,
        settings=settings,
        avatars_dir=avatars_dir,
        circular_mask=True,
    )


def save_uploaded_emissary_logo(
    data_b64: str,
    *,
    mime_type: str = "image/png",
    filename: str = "",
    avatars_dir: Path | None = None,
) -> Path:
    return save_uploaded_avatar(
        "emissary-main",
        data_b64,
        mime_type=mime_type,
        filename=filename,
        avatars_dir=avatars_dir,
    )


def resolve_safe_avatar_file(avatar_path: str) -> tuple[Path, str] | None:
    """Validate and return (path, content_type) for an agent's avatar file."""
    if not avatar_path:
        return None
    try:
        p = Path(avatar_path).expanduser().resolve()
    except Exception:
        return None
    if not p.exists() or not p.is_file():
        return None
    ext = p.suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        return None
    # Restrict served files strictly to ~/RoshiAgentBoard/avatars, Roshi plugins, or scratch assets
    allowed_roots = [
        get_avatars_dir().resolve(),
        (Path.home() / ".gemini" / "config" / "plugins").resolve(),
        (Path.home() / ".gemini" / "antigravity" / "scratch").resolve(),
    ]
    # Also allow temp test directories when ROSHI_AGENT_BOARD_SHARED_DIR is overridden
    if not any(p == root or root in p.parents for root in allowed_roots):
        return None
    return (p, MIME_BY_EXT.get(ext, "application/octet-stream"))
