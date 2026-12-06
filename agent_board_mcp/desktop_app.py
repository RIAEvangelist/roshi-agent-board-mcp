"""Native chromeless desktop app launcher, PWA manifest/SW, and local app installer.

100% Python stdlib (zero third-party pip dependencies). Implements Roshi Rule 12:
- Prefers launching any already-installed local PWA or Roshi Desktop App shortcut first.
- Falls back to launching Edge/Chrome/Brave/Chromium in chromeless ``--app=<url>`` mode
  (``1120x840`` centered, briefly promoted then released via ``HWND_NOTOPMOST`` on Windows).
- Delegates cleanly via loopback ``POST /api/v1/app/open`` when invoked from an isolated
  Windows desktop session (e.g. ``exebox-*``) so windows still open on the real desktop.
- Provides Web App Manifest (``/manifest.webmanifest``), Service Worker (``/sw.js``),
  OS-native Start Menu / Desktop / Applications / ``.desktop`` shortcut creation with
  pure-stdlib PNG-to-ICO conversion, and the sleek Roshi-themed install modal widget.
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

APP_INSTALL_FILENAME = "app_install.json"

SERVICE_WORKER_JS = """/* Roshi Local Desktop App Service Worker (zero-dependency offline-capable PWA shell; never caches SSE/POST). */
const CACHE_NAME = 'roshi-local-app-v2';
const SHELL_ASSETS = ['/', '/manifest.webmanifest', '/assets/logo.png'];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME)
      .then((cache) => Promise.all(SHELL_ASSETS.map((u) => cache.add(u).catch(() => {}))))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.pathname.startsWith('/api/')) {
    return;
  }
  event.respondWith(
    fetch(event.request)
      .then((resp) => {
        if (resp && resp.ok && url.origin === self.location.origin) {
          const clone = resp.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(event.request, clone)).catch(() => {});
        }
        return resp;
      })
      .catch(() => caches.match(event.request).then((hit) => hit || caches.match('/')))
  );
});
"""

_STATE_LOCK = threading.RLock()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sanitize_filename(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', " ", (name or "").strip())
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned or "Roshi App"


def _normalize_match_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (value or "").lower())


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    return slug or "roshi-app"


def _hostname_resolves(hostname: str) -> bool:
    try:
        socket.getaddrinfo(hostname, None)
        return True
    except OSError:
        return False


def _ps_single_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _app_install_path(state_dir: Path) -> Path:
    return Path(state_dir).expanduser() / APP_INSTALL_FILENAME


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2) + "\n"
    with _STATE_LOCK:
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


def load_app_install_state(state_dir: Path) -> dict[str, Any]:
    """Load ``app_install.json`` safely with clean defaults."""
    path = _app_install_path(state_dir)
    default: dict[str, Any] = {
        "installed": False,
        "dismissed": False,
        "dismissed_at": "",
        "app_name": "",
        "short_name": "",
        "canonical_hostname": "",
        "canonical_url": "",
        "launch_type": "",
        "shortcut_path": "",
        "start_menu_path": "",
        "desktop_shortcut_path": "",
        "icon_path": "",
        "browser_exe": "",
        "browser_name": "",
        "profile_dir": "",
        "installed_at": "",
    }
    with _STATE_LOCK:
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    default.update(raw)
            except Exception:
                pass
    return default


def save_app_install_state(state_dir: Path, data: dict[str, Any]) -> Path:
    """Persist ``app_install.json`` atomically with ``0600`` permissions on POSIX."""
    existing = load_app_install_state(state_dir)
    merged = {**existing, **data}
    return _write_json_atomic(_app_install_path(state_dir), merged)


def dismiss_app_install_prompt(state_dir: Path) -> dict[str, Any]:
    """Persist that the user dismissed the local desktop app install popup."""
    now = _utc_now_iso()
    save_app_install_state(state_dir, {"dismissed": True, "dismissed_at": now})
    return {"status": "ok", "dismissed": True, "dismissed_at": now}


def convert_png_to_ico(logo_path: Path | None, dest_ico: Path) -> Path | None:
    """Convert a PNG logo to a Windows ``.ico`` file with zero required third-party deps.

    Uses Pillow multi-size ICO export if opportunistically installed, otherwise builds a
    standards-compliant PNG-in-ICO container using only Python's ``struct`` stdlib module.
    """
    if logo_path is None:
        return None
    src = Path(logo_path)
    if not src.exists() or not src.is_file():
        return None
    png_bytes = src.read_bytes()
    if len(png_bytes) < 24 or png_bytes[:8] != b"\x89PNG\r\n\x1a\n":
        return None

    dest_ico.parent.mkdir(parents=True, exist_ok=True)
    try:
        from PIL import Image  # type: ignore[import-untyped]

        with Image.open(src) as img:
            rgba = img.convert("RGBA")
            rgba.save(
                dest_ico,
                format="ICO",
                sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)],
            )
        return dest_ico
    except Exception:
        pass

    width, height = struct.unpack(">II", png_bytes[16:24])
    w_byte = 0 if width >= 256 else max(1, width)
    h_byte = 0 if height >= 256 else max(1, height)
    icondir = struct.pack("<HHH", 0, 1, 1)
    entry = struct.pack("<BBBBHHII", w_byte, h_byte, 0, 0, 1, 32, len(png_bytes), 22)
    dest_ico.write_bytes(icondir + entry + png_bytes)
    return dest_ico


def get_desktop_session_info() -> dict[str, Any]:
    """Detect whether the current process runs on the interactive Windows Default desktop."""
    info: dict[str, Any] = {
        "os": sys.platform,
        "desktop_name": "Default",
        "is_interactive_default": True,
        "warning": "",
    }
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            u = ctypes.windll.user32
            k = ctypes.windll.kernel32
            hdesk = u.GetThreadDesktop(k.GetCurrentThreadId())
            buf = ctypes.create_unicode_buffer(256)
            needed = wintypes.DWORD()
            if u.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
                dname = buf.value or "Default"
                info["desktop_name"] = dname
                if dname.lower() != "default":
                    info["is_interactive_default"] = False
                    info["warning"] = (
                        f"Process is running inside an isolated Windows desktop ('{dname}'), "
                        "so GUI windows spawned here cannot appear on your main Default desktop."
                    )
        except Exception:
            pass
    elif sys.platform.startswith("linux") and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        info["desktop_name"] = "headless"
        info["is_interactive_default"] = False
        info["warning"] = "No DISPLAY/WAYLAND_DISPLAY detected (headless Linux session)."
    return info


def find_app_mode_browser() -> tuple[str | None, str]:
    """Locate Edge/Chrome/Brave/Chromium supporting chromeless ``--app=<url>`` windows."""
    if sys.platform == "win32":
        local_app_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
        candidates = [
            (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe", "Microsoft Edge"),
            (r"C:\Program Files\Microsoft\Edge\Application\msedge.exe", "Microsoft Edge"),
            (str(local_app_data / r"Microsoft\Edge\Application\msedge.exe"), "Microsoft Edge"),
            (r"C:\Program Files\Google\Chrome\Application\chrome.exe", "Google Chrome"),
            (r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe", "Google Chrome"),
            (str(local_app_data / r"Google\Chrome\Application\chrome.exe"), "Google Chrome"),
            (r"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe", "Brave"),
            (r"C:\Program Files (x86)\BraveSoftware\Brave-Browser\Application\brave.exe", "Brave"),
            (str(local_app_data / r"BraveSoftware\Brave-Browser\Application\brave.exe"), "Brave"),
        ]
        for exe, label in candidates:
            if Path(exe).exists():
                return (exe, label)
    elif sys.platform == "darwin":
        candidates = [
            ("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "Google Chrome"),
            ("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge", "Microsoft Edge"),
            ("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser", "Brave"),
        ]
        for exe, label in candidates:
            if Path(exe).exists():
                return (exe, label)
    else:
        for bin_name, label in (
            ("google-chrome", "Google Chrome"),
            ("google-chrome-stable", "Google Chrome"),
            ("chromium", "Chromium"),
            ("chromium-browser", "Chromium"),
            ("microsoft-edge", "Microsoft Edge"),
            ("brave-browser", "Brave"),
        ):
            found = shutil.which(bin_name)
            if found:
                return (found, label)
    return (None, "")


def _lnk_contains_hostname(lnk_path: Path, canonical_hostname: str) -> bool:
    """Check whether a Windows ``.lnk`` shortcut references *canonical_hostname* (UTF-8 or UTF-16LE)."""
    host = (canonical_hostname or "").strip().lower()
    if not host:
        return False
    try:
        if lnk_path.stat().st_size > 128 * 1024:
            return False
        raw = lnk_path.read_bytes()
    except OSError:
        return False
    ascii_needle = host.encode("ascii", errors="ignore")
    utf16_needle = host.encode("utf-16le", errors="ignore")
    if ascii_needle and ascii_needle in raw.lower():
        return True
    if utf16_needle and utf16_needle in raw:
        return True
    try:
        if host in raw.decode("utf-16le", errors="ignore").lower():
            return True
    except Exception:
        pass
    return False


def _windows_search_dirs() -> list[tuple[Path, str]]:
    appdata = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
    userprofile = Path(os.environ.get("USERPROFILE", str(Path.home())))
    programs = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    dirs: list[tuple[Path, str]] = [
        (programs / "Roshi Apps", "windows_roshi_apps"),
        (programs / "Chrome Apps", "windows_chrome_apps"),
        (programs, "windows_start_menu"),
        (userprofile / "Desktop", "windows_desktop"),
    ]
    onedrive_desktop = userprofile / "OneDrive" / "Desktop"
    if onedrive_desktop.exists():
        dirs.append((onedrive_desktop, "windows_desktop"))
    return dirs


def find_installed_pwa_or_app(
    app_name: str,
    short_name: str,
    canonical_hostname: str,
    state_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Detect an already-installed local PWA or Roshi Desktop App shortcut on this OS."""
    canonical_url = f"https://{canonical_hostname}/"
    match_keys = {
        k
        for k in (
            _normalize_match_key(app_name),
            _normalize_match_key(short_name),
            _normalize_match_key(canonical_hostname),
        )
        if k
    }

    # 1. Check persisted app_install.json first (verifying recorded shortcut still exists)
    if state_dir is not None:
        rec = load_app_install_state(state_dir)
        if rec.get("installed"):
            for key in ("shortcut_path", "start_menu_path", "desktop_shortcut_path"):
                candidate = str(rec.get(key) or "").strip()
                if candidate and Path(candidate).exists():
                    return {
                        "installed": True,
                        "source": "app_install_json",
                        "path": candidate,
                        "launch_type": rec.get("launch_type") or _infer_launch_type(Path(candidate)),
                        "app_name": rec.get("app_name") or app_name,
                        "short_name": rec.get("short_name") or short_name,
                        "canonical_url": canonical_url,
                        "browser_exe": rec.get("browser_exe") or "",
                        "browser_name": rec.get("browser_name") or "",
                    }

    # 2. Scan platform-native PWA & shortcut directories
    if sys.platform == "win32":
        for directory, source in _windows_search_dirs():
            if not directory.exists() or not directory.is_dir():
                continue
            try:
                entries = sorted(directory.glob("*.lnk"))
            except OSError:
                continue
            for lnk in entries:
                stem_key = _normalize_match_key(lnk.stem)
                name_match = any(mk and (mk == stem_key or mk in stem_key) for mk in match_keys)
                if name_match or _lnk_contains_hostname(lnk, canonical_hostname):
                    return {
                        "installed": True,
                        "source": source,
                        "path": str(lnk),
                        "launch_type": "lnk",
                        "app_name": app_name,
                        "short_name": short_name,
                        "canonical_url": canonical_url,
                    }
    elif sys.platform == "darwin":
        app_dirs = [
            (Path.home() / "Applications", "macos_applications"),
            (Path.home() / "Applications" / "Chrome Apps.localized", "macos_chrome_apps"),
            (Path.home() / "Applications" / "Edge Apps.localized", "macos_edge_apps"),
            (Path("/Applications"), "macos_applications"),
        ]
        for directory, source in app_dirs:
            if not directory.exists() or not directory.is_dir():
                continue
            try:
                bundles = sorted(directory.glob("*.app"))
            except OSError:
                continue
            for bundle in bundles:
                stem_key = _normalize_match_key(bundle.stem)
                name_match = any(mk and (mk == stem_key or mk in stem_key) for mk in match_keys)
                plist = bundle / "Contents" / "Info.plist"
                plist_match = False
                if not name_match and plist.exists():
                    try:
                        plist_match = canonical_hostname.lower() in plist.read_text(encoding="utf-8", errors="ignore").lower()
                    except OSError:
                        plist_match = False
                if name_match or plist_match:
                    return {
                        "installed": True,
                        "source": source,
                        "path": str(bundle),
                        "launch_type": "app_bundle",
                        "app_name": app_name,
                        "short_name": short_name,
                        "canonical_url": canonical_url,
                    }
    else:
        xdg_data = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
        linux_dirs = [
            (xdg_data / "applications", "linux_applications"),
            (Path.home() / "Desktop", "linux_desktop"),
        ]
        for directory, source in linux_dirs:
            if not directory.exists() or not directory.is_dir():
                continue
            try:
                files = sorted(directory.glob("*.desktop"))
            except OSError:
                continue
            for df in files:
                stem_key = _normalize_match_key(df.stem)
                name_match = any(mk and (mk == stem_key or mk in stem_key) for mk in match_keys)
                body_match = False
                if not name_match:
                    try:
                        txt = df.read_text(encoding="utf-8", errors="ignore").lower()
                        body_match = (
                            canonical_hostname.lower() in txt
                            or f"name={app_name.lower()}" in txt
                            or f"name={short_name.lower()}" in txt
                        )
                    except OSError:
                        body_match = False
                if name_match or body_match:
                    return {
                        "installed": True,
                        "source": source,
                        "path": str(df),
                        "launch_type": "desktop_entry",
                        "app_name": app_name,
                        "short_name": short_name,
                        "canonical_url": canonical_url,
                    }
    return None


def _infer_launch_type(path: Path) -> str:
    suf = path.suffix.lower()
    if suf == ".lnk":
        return "lnk"
    if suf == ".app":
        return "app_bundle"
    if suf == ".desktop":
        return "desktop_entry"
    return "shortcut"


def get_app_install_status(
    app_name: str,
    short_name: str,
    canonical_hostname: str,
    state_dir: Path,
) -> dict[str, Any]:
    """Return install & popup-prompt state for ``GET /api/v1/app/status``."""
    canonical_url = f"https://{canonical_hostname}/"
    rec = load_app_install_state(state_dir)
    detected = find_installed_pwa_or_app(app_name, short_name, canonical_hostname, state_dir=state_dir)
    installed = bool(detected)
    dismissed = bool(rec.get("dismissed", False))
    exe, browser_name = find_app_mode_browser()
    return {
        "status": "ok",
        "app_name": app_name,
        "short_name": short_name,
        "canonical_url": canonical_url,
        "installed": installed,
        "dismissed": dismissed,
        "should_prompt": (not installed) and (not dismissed),
        "detected": detected,
        "browser_available": bool(exe),
        "browser_name": browser_name,
        "desktop_session": get_desktop_session_info(),
        "installed_at": rec.get("installed_at") or "",
    }


def _create_windows_shortcut(
    *,
    shortcut_path: Path,
    target_exe: str,
    arguments: str,
    description: str,
    icon_path: Path | None,
    working_dir: str,
) -> None:
    shortcut_path.parent.mkdir(parents=True, exist_ok=True)
    icon_line = f"$s.IconLocation = {_ps_single_quote(f'{icon_path},0')}; " if icon_path and icon_path.exists() else ""
    ps_script = (
        "$ws = New-Object -ComObject WScript.Shell; "
        f"$s = $ws.CreateShortcut({_ps_single_quote(str(shortcut_path))}); "
        f"$s.TargetPath = {_ps_single_quote(target_exe)}; "
        f"$s.Arguments = {_ps_single_quote(arguments)}; "
        f"$s.WorkingDirectory = {_ps_single_quote(working_dir)}; "
        f"$s.Description = {_ps_single_quote(description)}; "
        f"{icon_line}"
        "$s.Save()"
    )
    proc = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", ps_script],
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    if proc.returncode != 0 or not shortcut_path.exists():
        raise RuntimeError(f"Failed to create Windows shortcut at {shortcut_path}: {proc.stderr.strip() or proc.stdout.strip()}")


def install_local_desktop_app(
    app_name: str,
    short_name: str,
    canonical_hostname: str,
    port: int,
    logo_path: Path | None,
    state_dir: Path,
    create_desktop_shortcut: bool = True,
) -> dict[str, Any]:
    """Install OS-native Start Menu / Desktop / Applications / ``.desktop`` local app shortcuts."""
    state_root = Path(state_dir).expanduser()
    state_root.mkdir(parents=True, exist_ok=True)
    canonical_url = f"https://{canonical_hostname}/"
    safe_name = _sanitize_filename(app_name)
    profile_dir = state_root / "desktop_app_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    browser_exe, browser_name = find_app_mode_browser()
    if not browser_exe:
        return {
            "status": "error",
            "installed": False,
            "canonical_url": canonical_url,
            "error": "No Chromium-based browser (Edge, Chrome, Brave, or Chromium) was found for chromeless --app mode.",
        }

    start_menu_path = ""
    desktop_shortcut_path = ""
    shortcut_path = ""
    icon_path_str = ""
    launch_type = ""

    if sys.platform == "win32":
        ico_file = convert_png_to_ico(logo_path, state_root / "app_icon.ico")
        icon_path_str = str(ico_file) if ico_file else ""
        appdata = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
        userprofile = Path(os.environ.get("USERPROFILE", str(Path.home())))
        roshi_programs = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Roshi Apps"
        sm_lnk = roshi_programs / f"{safe_name}.lnk"
        args = (
            f'--app={canonical_url} --user-data-dir="{profile_dir}" '
            "--window-size=1120,840 --new-window --no-first-run --no-default-browser-check"
        )
        _create_windows_shortcut(
            shortcut_path=sm_lnk,
            target_exe=browser_exe,
            arguments=args,
            description=f"{app_name} — Local Desktop App ({canonical_url})",
            icon_path=ico_file,
            working_dir=str(state_root),
        )
        start_menu_path = str(sm_lnk)
        shortcut_path = start_menu_path
        launch_type = "lnk"

        if create_desktop_shortcut:
            desk_dir = userprofile / "Desktop"
            desk_lnk = desk_dir / f"{safe_name}.lnk"
            _create_windows_shortcut(
                shortcut_path=desk_lnk,
                target_exe=browser_exe,
                arguments=args,
                description=f"{app_name} — Local Desktop App ({canonical_url})",
                icon_path=ico_file,
                working_dir=str(state_root),
            )
            desktop_shortcut_path = str(desk_lnk)

    elif sys.platform == "darwin":
        apps_dir = Path.home() / "Applications"
        bundle = apps_dir / f"{safe_name}.app"
        macos_dir = bundle / "Contents" / "MacOS"
        res_dir = bundle / "Contents" / "Resources"
        macos_dir.mkdir(parents=True, exist_ok=True)
        res_dir.mkdir(parents=True, exist_ok=True)
        if logo_path and Path(logo_path).exists():
            dest_png = res_dir / "icon.png"
            shutil.copy2(logo_path, dest_png)
            icon_path_str = str(dest_png)

        launcher = macos_dir / "launch"
        launcher.write_text(
            "#!/bin/sh\n"
            f'exec "{browser_exe}" "--app={canonical_url}" "--user-data-dir={profile_dir}" '
            '"--window-size=1120,840" "--new-window" "--no-first-run" "--no-default-browser-check"\n',
            encoding="utf-8",
        )
        os.chmod(launcher, 0o755)

        bundle_id = f"local.roshi.{_slugify(short_name)}"
        plist = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
            '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0"><dict>\n'
            f"  <key>CFBundleName</key><string>{html.escape(app_name)}</string>\n"
            f"  <key>CFBundleDisplayName</key><string>{html.escape(short_name)}</string>\n"
            f"  <key>CFBundleIdentifier</key><string>{html.escape(bundle_id)}</string>\n"
            "  <key>CFBundleExecutable</key><string>launch</string>\n"
            "  <key>CFBundlePackageType</key><string>APPL</string>\n"
            f"  <key>RoshiCanonicalURL</key><string>{html.escape(canonical_url)}</string>\n"
            "</dict></plist>\n"
        )
        (bundle / "Contents" / "Info.plist").write_text(plist, encoding="utf-8")
        start_menu_path = str(bundle)
        shortcut_path = start_menu_path
        launch_type = "app_bundle"

    else:
        xdg_data = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
        apps_dir = xdg_data / "applications"
        apps_dir.mkdir(parents=True, exist_ok=True)
        if logo_path and Path(logo_path).exists():
            dest_png = state_root / "app_icon.png"
            shutil.copy2(logo_path, dest_png)
            icon_path_str = str(dest_png)

        slug = _slugify(short_name or app_name)
        desktop_file = apps_dir / f"roshi-{slug}.desktop"
        exec_cmd = (
            f'"{browser_exe}" "--app={canonical_url}" "--user-data-dir={profile_dir}" '
            "--window-size=1120,840 --new-window --no-first-run --no-default-browser-check"
        )
        content = (
            "[Desktop Entry]\n"
            "Version=1.0\n"
            "Type=Application\n"
            f"Name={app_name}\n"
            f"GenericName={short_name}\n"
            f"Comment={app_name} — Local Desktop App ({canonical_url})\n"
            f"Exec={exec_cmd}\n"
            f"Icon={icon_path_str}\n"
            "Terminal=false\n"
            "Categories=Development;Utility;\n"
            f"StartupWMClass={canonical_hostname}\n"
        )
        desktop_file.write_text(content, encoding="utf-8")
        os.chmod(desktop_file, 0o755)
        start_menu_path = str(desktop_file)
        shortcut_path = start_menu_path
        launch_type = "desktop_entry"

        if create_desktop_shortcut:
            desk_dir = Path.home() / "Desktop"
            if desk_dir.exists() and desk_dir.is_dir():
                desk_file = desk_dir / f"{safe_name}.desktop"
                desk_file.write_text(content, encoding="utf-8")
                os.chmod(desk_file, 0o755)
                desktop_shortcut_path = str(desk_file)

    now = _utc_now_iso()
    record = {
        "installed": True,
        "dismissed": False,
        "dismissed_at": "",
        "app_name": app_name,
        "short_name": short_name,
        "canonical_hostname": canonical_hostname,
        "canonical_url": canonical_url,
        "port": int(port),
        "launch_type": launch_type,
        "shortcut_path": shortcut_path,
        "start_menu_path": start_menu_path,
        "desktop_shortcut_path": desktop_shortcut_path,
        "icon_path": icon_path_str,
        "browser_exe": browser_exe,
        "browser_name": browser_name,
        "profile_dir": str(profile_dir),
        "installed_at": now,
    }
    state_file = save_app_install_state(state_root, record)
    return {
        "status": "installed",
        **record,
        "state_file": str(state_file),
    }


def _win32_promote_window(title_markers: tuple[str, ...]) -> None:
    """Center the desktop app window (1120x840) and briefly bring to foreground on Windows."""
    if sys.platform != "win32":
        return
    upper_markers = tuple(m.upper() for m in title_markers if m)
    if not upper_markers:
        return
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        for _ in range(32):
            time.sleep(0.25)
            found: list[int] = []

            def _cb(hwnd: int, _lparam: int) -> bool:
                if not user32.IsWindowVisible(hwnd):
                    return True
                n = user32.GetWindowTextLengthW(hwnd)
                if n <= 0:
                    return True
                buf = ctypes.create_unicode_buffer(n + 1)
                user32.GetWindowTextW(hwnd, buf, n + 1)
                upper = buf.value.upper()
                if any(marker in upper for marker in upper_markers):
                    found.append(hwnd)
                return True

            user32.EnumWindows(EnumWindowsProc(_cb), 0)
            if found:
                hwnd = found[0]
                sw = user32.GetSystemMetrics(0)
                sh = user32.GetSystemMetrics(1)
                w = min(1120, max(760, sw - 80))
                h = min(840, max(680, sh - 80))
                x = max(20, (sw - w) // 2)
                y = max(20, (sh - h) // 2)
                fg = user32.GetForegroundWindow()
                fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
                cur_tid = ctypes.windll.kernel32.GetCurrentThreadId()
                attached = False
                if fg_tid and fg_tid != cur_tid:
                    attached = bool(user32.AttachThreadInput(fg_tid, cur_tid, True))
                try:
                    user32.ShowWindow(hwnd, 9)  # SW_RESTORE
                    # Briefly promote to top so Windows brings the app window to foreground,
                    # then release HWND_NOTOPMOST so it behaves like a normal desktop window.
                    user32.SetWindowPos(hwnd, -1, x, y, w, h, 0x0040)  # HWND_TOPMOST | SWP_SHOWWINDOW
                    user32.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0043)  # HWND_NOTOPMOST | SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW
                    user32.BringWindowToTop(hwnd)
                    user32.SetForegroundWindow(hwnd)
                finally:
                    if attached:
                        user32.AttachThreadInput(fg_tid, cur_tid, False)
                return
    except Exception:
        pass


def _promote_window(proc_pid: int | None, title_markers: tuple[str, ...]) -> None:
    if sys.platform == "win32":
        _win32_promote_window(title_markers)
        return
    if sys.platform == "darwin" and proc_pid and shutil.which("osascript"):
        for _ in range(12):
            time.sleep(0.3)
            try:
                res = subprocess.run(
                    [
                        "osascript",
                        "-e",
                        f'tell application "System Events" to set frontmost of first process whose unix id is {int(proc_pid)} to true',
                    ],
                    capture_output=True,
                    timeout=2.0,
                )
                if res.returncode == 0:
                    return
            except Exception:
                return
    elif sys.platform.startswith("linux") and title_markers:
        wmctrl = shutil.which("wmctrl")
        xdotool = shutil.which("xdotool")
        marker = title_markers[0]
        for _ in range(15):
            time.sleep(0.3)
            try:
                if wmctrl:
                    r = subprocess.run([wmctrl, "-a", marker], capture_output=True, timeout=2.0)
                    if r.returncode == 0:
                        return
                elif xdotool:
                    r = subprocess.run([xdotool, "search", "--name", marker, "windowactivate"], capture_output=True, timeout=2.0)
                    if r.returncode == 0:
                        return
            except Exception:
                return


def _launch_installed_app(installed: dict[str, Any]) -> int | None:
    """Launch an installed local PWA or OS-native Roshi desktop shortcut."""
    target = str(installed.get("path") or "")
    ltype = str(installed.get("launch_type") or "")
    if not target:
        raise ValueError("Installed app record is missing path.")
    if sys.platform == "win32":
        os.startfile(target)  # type: ignore[attr-defined]
        return None
    if sys.platform == "darwin" and ltype == "app_bundle":
        proc = subprocess.Popen(
            ["open", "-a", target],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        return proc.pid
    if ltype == "desktop_entry":
        stem = Path(target).stem
        if shutil.which("gtk-launch"):
            proc = subprocess.Popen(
                ["gtk-launch", stem],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            return proc.pid
        if shutil.which("xdg-open"):
            proc = subprocess.Popen(
                ["xdg-open", target],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            return proc.pid
    raise RuntimeError(f"Unsupported installed app launch target: {target}")


def _delegate_open_via_daemon(port: int, *, start_path: str, prefer_installed: bool) -> dict[str, Any] | None:
    """Delegate desktop window open to the daemon running on the interactive desktop via loopback."""
    url = f"http://127.0.0.1:{int(port)}/api/v1/app/open"
    body = json.dumps({"start_path": start_path, "prefer_installed": bool(prefer_installed)}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=5.0) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw)
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def open_dashboard_window(
    *,
    app_name: str,
    short_name: str,
    canonical_hostname: str,
    port: int,
    state_dir: Path,
    ensure_daemon: Callable[[], Any] | None = None,
    start_path: str = "/",
    prefer_installed: bool = True,
    wait_for_promote: bool = False,
    allow_daemon_delegation: bool = True,
) -> dict[str, Any]:
    """Open the Roshi dashboard as a native chromeless desktop app window.

    1. Ensures the local daemon is running (via *ensure_daemon* if supplied).
    2. If called inside an isolated Windows desktop (e.g. ``exebox-*``), delegates to the
       local daemon via loopback ``POST /api/v1/app/open``.
    3. Prefers launching any installed local PWA / Desktop App shortcut directly.
    4. Otherwise launches Edge/Chrome/Brave/Chromium in chromeless ``--app=<url>`` mode
       (``1120x840`` centered, briefly promoted then released with ``HWND_NOTOPMOST``).
    """
    daemon_info: Any = None
    if ensure_daemon is not None:
        try:
            daemon_info = ensure_daemon()
        except Exception:
            daemon_info = None

    clean_path = "/" + (start_path or "/").lstrip("/")
    canonical_url = f"https://{canonical_hostname}{clean_path}"
    desk = get_desktop_session_info()

    if not desk.get("is_interactive_default", True):
        if allow_daemon_delegation and int(port or 0) > 0:
            delegated = _delegate_open_via_daemon(
                int(port),
                start_path=clean_path,
                prefer_installed=prefer_installed,
            )
            if delegated and delegated.get("opened"):
                out = dict(delegated)
                out["delegated_via_daemon"] = True
                out["dashboard_url"] = canonical_url
                return out
        return {
            "status": "isolated_desktop",
            "opened": False,
            "dashboard_url": canonical_url,
            "desktop_session": desk,
            "delegated_via_daemon": False,
            "message": (
                f"Process is running inside an isolated desktop ('{desk.get('desktop_name', 'unknown')}'). "
                f"Open {canonical_url} directly on your desktop or run `hosting open-dashboard` from a local terminal."
            ),
        }

    title_markers = (app_name, short_name, canonical_hostname)

    # Prefer launching the installed local PWA / Desktop App directly
    if prefer_installed:
        installed = find_installed_pwa_or_app(app_name, short_name, canonical_hostname, state_dir=state_dir)
        if installed:
            try:
                pid = _launch_installed_app(installed)
                t = threading.Thread(target=_promote_window, args=(pid, title_markers), daemon=True)
                t.start()
                if wait_for_promote:
                    t.join(timeout=2.5)
                return {
                    "status": "opened",
                    "opened": True,
                    "launch_mode": "installed_app",
                    "installed_app": installed,
                    "dashboard_url": canonical_url,
                    "desktop_session": desk,
                    "daemon": daemon_info,
                }
            except Exception:
                pass

    exe, browser_name = find_app_mode_browser()
    if not exe:
        return {
            "status": "no_app_browser_found",
            "opened": False,
            "dashboard_url": canonical_url,
            "desktop_session": desk,
            "message": f"No Chromium-based app-mode browser found. Open {canonical_url} in your preferred browser.",
        }

    launch_url = canonical_url if _hostname_resolves(canonical_hostname) else f"http://127.0.0.1:{int(port)}{clean_path}"
    profile_dir = Path(state_dir).expanduser() / "desktop_app_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        exe,
        f"--app={launch_url}",
        f"--user-data-dir={profile_dir}",
        "--window-size=1120,840",
        "--new-window",
        "--no-first-run",
        "--no-default-browser-check",
        "--no-proxy-server",
        "--disable-extensions",
    ]
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")
    }
    kwargs: dict[str, Any] = {
        "env": env,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 1  # SW_SHOWNORMAL
        kwargs["startupinfo"] = si
        kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )
    else:
        kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(cmd, **kwargs)
        t = threading.Thread(target=_promote_window, args=(proc.pid, title_markers), daemon=True)
        t.start()
        if wait_for_promote:
            t.join(timeout=2.5)
        return {
            "status": "opened",
            "opened": True,
            "launch_mode": "app_mode_browser",
            "browser_name": browser_name,
            "dashboard_url": canonical_url,
            "desktop_session": desk,
            "daemon": daemon_info,
        }
    except Exception as exc:
        return {
            "status": "error",
            "opened": False,
            "error": str(exc),
            "dashboard_url": canonical_url,
            "desktop_session": desk,
        }


def build_manifest_json(
    app_name: str,
    short_name: str,
    description: str,
    canonical_url: str = "/",
) -> dict[str, Any]:
    """Build a valid PWA Web App Manifest for ``GET /manifest.webmanifest``."""
    return {
        "id": canonical_url or "/",
        "name": app_name,
        "short_name": short_name,
        "description": description,
        "start_url": "/",
        "scope": "/",
        "display": "standalone",
        "display_override": ["window-controls-overlay", "standalone"],
        "background_color": "#08101c",
        "theme_color": "#08101c",
        "orientation": "any",
        "categories": ["developer", "productivity", "utilities"],
        "icons": [
            {"src": "/assets/logo.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/assets/logo.png", "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
        ],
    }


def render_app_install_widget(app_name: str, canonical_url: str) -> str:
    """Render the sleek Roshi-themed local desktop app install modal, pill, and SW bootstrap."""
    esc_name = html.escape(app_name)
    esc_url = html.escape(canonical_url)
    js_name = json.dumps(app_name)
    js_url = json.dumps(canonical_url)
    return f"""
<style>
  #roshiAppInstallBackdrop {{
    position: fixed; inset: 0; z-index: 9998;
    background: rgba(5, 10, 20, 0.76); backdrop-filter: blur(6px);
    display: none; align-items: center; justify-content: center; padding: 18px;
  }}
  #roshiAppInstallBackdrop.show {{ display: flex; }}
  .roshi-app-modal {{
    width: 100%; max-width: 480px; background: #0e1726;
    border: 1px solid rgba(212, 168, 83, 0.45); border-radius: 16px;
    padding: 22px 24px 20px; color: #e6eef8;
    box-shadow: 0 24px 60px rgba(0, 0, 0, 0.65), 0 0 0 1px rgba(56, 189, 248, 0.14);
    font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  }}
  .roshi-app-modal-head {{ display: flex; align-items: flex-start; gap: 14px; }}
  .roshi-app-modal-head img {{ width: 46px; height: 46px; object-fit: contain; flex: 0 0 auto; }}
  .roshi-app-badge {{
    display: inline-block; padding: 2px 9px; border-radius: 999px; font-size: 10.5px;
    font-weight: 700; letter-spacing: 0.08em; text-transform: uppercase;
    color: #d4a853; background: rgba(212, 168, 83, 0.14);
    border: 1px solid rgba(212, 168, 83, 0.38); margin-bottom: 6px;
  }}
  .roshi-app-modal h3 {{ margin: 0; font-size: 18px; line-height: 1.3; color: #e6eef8; }}
  .roshi-app-modal p {{ margin: 8px 0 0; font-size: 13px; line-height: 1.5; color: #9aa9be; }}
  .roshi-app-modal code {{
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 11.5px; color: #38bdf8;
  }}
  .roshi-app-points {{
    margin: 14px 0 16px; padding: 11px 14px; border-radius: 10px;
    background: #08101c; border: 1px solid #253449; font-size: 12.5px; color: #cbd5e1;
    display: grid; gap: 6px;
  }}
  .roshi-app-actions {{ display: flex; gap: 10px; justify-content: flex-end; flex-wrap: wrap; }}
  .roshi-app-btn-primary {{
    background: linear-gradient(135deg, #d4a853, #38bdf8); color: #08101c;
    border: none; border-radius: 9px; padding: 9px 16px; font-size: 13px;
    font-weight: 700; cursor: pointer;
  }}
  .roshi-app-btn-primary:hover {{ filter: brightness(1.06); }}
  .roshi-app-btn-primary:disabled {{ opacity: 0.65; cursor: wait; }}
  .roshi-app-btn-ghost {{
    background: #162235; color: #cbd5e1; border: 1px solid #253449;
    border-radius: 9px; padding: 9px 14px; font-size: 13px; font-weight: 600; cursor: pointer;
  }}
  .roshi-app-btn-ghost:hover {{ border-color: #38bdf8; color: #e6eef8; }}
  #roshiAppInstallMsg {{
    margin-top: 10px; font-size: 12.5px; min-height: 16px; color: #34d399;
  }}
  #roshiAppInstallPill {{
    position: fixed; right: 18px; bottom: 18px; z-index: 9990;
    display: none; align-items: center; gap: 8px;
    padding: 8px 14px; border-radius: 999px;
    background: rgba(14, 23, 38, 0.94); color: #e6eef8;
    border: 1px solid rgba(212, 168, 83, 0.45);
    box-shadow: 0 10px 28px rgba(0, 0, 0, 0.45);
    font-size: 12.5px; font-weight: 600; cursor: pointer;
    backdrop-filter: blur(8px);
  }}
  #roshiAppInstallPill.show {{ display: inline-flex; }}
  #roshiAppInstallPill:hover {{ border-color: #38bdf8; color: #d4a853; }}
  #roshiAppInstallPill img {{ width: 18px; height: 18px; object-fit: contain; }}
</style>

<button id="roshiAppInstallPill" type="button" title="Install {esc_name} as a Local Desktop App">
  <img src="/assets/logo.png" alt="" />
  <span>Install App</span>
</button>

<div id="roshiAppInstallBackdrop" role="dialog" aria-modal="true" aria-labelledby="roshiAppInstallTitle">
  <div class="roshi-app-modal">
    <div class="roshi-app-modal-head">
      <img src="/assets/logo.png" alt="{esc_name}" />
      <div>
        <span class="roshi-app-badge">Local Desktop App</span>
        <h3 id="roshiAppInstallTitle">Install {esc_name} as a Local Desktop App</h3>
        <p>Launch <strong>{esc_name}</strong> in its own clean, chromeless desktop window directly from your Start Menu, Desktop, or <code>open_dashboard()</code>.</p>
      </div>
    </div>
    <div class="roshi-app-points">
      <div>&bull; 100% local on your machine &mdash; connects to <code>{esc_url}</code></div>
      <div>&bull; Creates OS-native Start Menu &amp; Desktop app shortcuts with custom icon</div>
      <div>&bull; Automatically preferred whenever agents or CLI open your dashboard</div>
    </div>
    <div class="roshi-app-actions">
      <button id="roshiAppDismissBtn" class="roshi-app-btn-ghost" type="button">Not now</button>
      <button id="roshiAppInstallBtn" class="roshi-app-btn-primary" type="button">Install Local Desktop App</button>
    </div>
    <div id="roshiAppInstallMsg"></div>
  </div>
</div>

<script>
(function() {{
  const APP_NAME = {js_name};
  const CANONICAL_URL = {js_url};
  let deferredInstallPrompt = null;

  if ('serviceWorker' in navigator) {{
    navigator.serviceWorker.register('/sw.js').catch(() => {{}});
  }}

  window.addEventListener('beforeinstallprompt', (ev) => {{
    ev.preventDefault();
    deferredInstallPrompt = ev;
  }});

  const backdrop = document.getElementById('roshiAppInstallBackdrop');
  const pill = document.getElementById('roshiAppInstallPill');
  const installBtn = document.getElementById('roshiAppInstallBtn');
  const dismissBtn = document.getElementById('roshiAppDismissBtn');
  const msgEl = document.getElementById('roshiAppInstallMsg');

  function isStandaloneMode() {{
    try {{
      return window.matchMedia('(display-mode: standalone)').matches || window.navigator.standalone === true;
    }} catch (_) {{ return false; }}
  }}

  function openModal() {{
    if (backdrop) backdrop.classList.add('show');
  }}
  function closeModal() {{
    if (backdrop) backdrop.classList.remove('show');
  }}

  if (pill) pill.addEventListener('click', openModal);
  if (backdrop) {{
    backdrop.addEventListener('click', (ev) => {{
      if (ev.target === backdrop) dismissInstall();
    }});
  }}

  async function dismissInstall() {{
    closeModal();
    try {{
      await fetch('/api/v1/app/dismiss-install', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: '{{}}'
      }});
    }} catch (_) {{}}
  }}

  async function runInstall() {{
    if (installBtn) installBtn.disabled = true;
    if (msgEl) {{
      msgEl.style.color = '#38bdf8';
      msgEl.textContent = 'Installing ' + APP_NAME + ' local desktop app...';
    }}
    try {{
      const res = await fetch('/api/v1/app/install', {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json' }},
        body: JSON.stringify({{ create_desktop_shortcut: true }})
      }});
      const data = await res.json().catch(() => ({{}}));
      if (!res.ok || !data.installed) {{
        throw new Error(data.error || ('HTTP ' + res.status));
      }}
      if (deferredInstallPrompt) {{
        try {{
          deferredInstallPrompt.prompt();
          await deferredInstallPrompt.userChoice.catch(() => ({{}}));
        }} catch (_) {{}}
        deferredInstallPrompt = null;
      }}
      if (msgEl) {{
        msgEl.style.color = '#34d399';
        msgEl.textContent = 'Installed! Shortcut created for ' + CANONICAL_URL;
      }}
      if (pill) pill.classList.remove('show');
      setTimeout(closeModal, 1400);
    }} catch (err) {{
      if (msgEl) {{
        msgEl.style.color = '#f87171';
        msgEl.textContent = 'Install error: ' + (err && err.message ? err.message : String(err));
      }}
    }} finally {{
      if (installBtn) installBtn.disabled = false;
    }}
  }}

  if (dismissBtn) dismissBtn.addEventListener('click', dismissInstall);
  if (installBtn) installBtn.addEventListener('click', runInstall);

  window.addEventListener('appinstalled', () => {{
    if (pill) pill.classList.remove('show');
    closeModal();
  }});

  async function checkInstallStatus() {{
    try {{
      const res = await fetch('/api/v1/app/status');
      if (!res.ok) return;
      const st = await res.json();
      if (st.installed || isStandaloneMode()) {{
        if (pill) pill.classList.remove('show');
        closeModal();
        return;
      }}
      if (pill) pill.classList.add('show');
      if (st.should_prompt) {{
        setTimeout(openModal, 450);
      }}
    }} catch (_) {{}}
  }}

  if (document.readyState === 'loading') {{
    document.addEventListener('DOMContentLoaded', checkInstallStatus);
  }} else {{
    checkInstallStatus();
  }}
}})();
</script>
"""
