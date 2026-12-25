"""WAI-ARIA accessibility & 10-language auto-locale checks for roshi-agent-board-mcp."""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import tempfile

import pytest

from agent_board_mcp.daemon import DASHBOARD_HTML
from agent_board_mcp.lan_share import render_lan_signin_gate_html

ROOT = pathlib.Path(__file__).resolve().parent.parent
SITE_DIR = ROOT / "site"
HTML_PAGES = ["index.html", "capabilities.html", "tools.html", "cli.html"]


def test_site_pages_have_skip_links_landmarks_and_i18n_hooks() -> None:
    for name in HTML_PAGES:
        raw = (SITE_DIR / name).read_text(encoding="utf-8")
        assert 'class="skip-link"' in raw, name
        assert 'href="#main"' in raw, name
        assert '<main id="main" tabindex="-1">' in raw, name
        assert '<script src="nav.js" defer></script>' in raw, name
        assert '<script src="app.js" defer></script>' in raw, name
        assert 'aria-current="page"' in raw, name
        assert "data-i18n=" in raw, name


def test_site_css_has_skip_link_focus_overflow_and_mobile_rules() -> None:
    css = (SITE_DIR / "styles.css").read_text(encoding="utf-8")
    for token in (
        ".sr-only",
        ".skip-link",
        ":focus-visible",
        ".site-lang-select",
        ".table-wrap",
        "@media (max-width: 640px)",
    ):
        assert token in css


def test_site_app_js_uses_no_innerhtml_and_supports_10_locales() -> None:
    app_js = (SITE_DIR / "app.js").read_text(encoding="utf-8")
    assert "innerHTML" not in app_js
    assert "navigator.languages" in app_js
    assert "Intl.Locale" in app_js

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    chk = subprocess.run([node, "--check", str(SITE_DIR / "app.js")], capture_output=True, text=True)
    assert chk.returncode == 0, chk.stderr

    probe = """
const fs = require('fs');
const vm = require('vm');
const code = fs.readFileSync(process.argv[1], 'utf8');
function runCase(search, langs) {
  const attrs = { lang: 'en', dir: 'ltr' };
  const els = [];
  const win = {
    location: { search },
    localStorage: { getItem: () => null, setItem: () => {} },
    navigator: { languages: langs, language: langs[0] || 'en' },
    document: {
      readyState: 'complete',
      documentElement: attrs,
      addEventListener: () => {},
      querySelectorAll: () => [],
      getElementById: (id) => id === 'site-menu' ? { appendChild: (c) => els.push(c) } : null,
      createElement: (tag) => ({ tag, className: '', setAttribute: () => {}, appendChild: () => {}, addEventListener: () => {} }),
    },
    Intl, URLSearchParams,
  };
  win.window = win;
  vm.runInNewContext(code, Object.assign({ window: win, document: win.document, navigator: win.navigator, Intl, URLSearchParams }, win));
  return { lang: attrs.lang, dir: attrs.dir, supported: win.RoshiAgentBoardSiteI18n.supported.length };
}
console.log(JSON.stringify({
  es: runCase('', ['es-MX']),
  zh: runCase('', ['zh-TW']),
  ar: runCase('?lang=ar', ['en-US']),
  ja: runCase('?lang=ja', ['en-US']),
  de: runCase('?lang=de', ['en-US']),
}));
"""
    res = subprocess.run([node, "-e", probe, str(SITE_DIR / "app.js")], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    parsed = json.loads(res.stdout)
    assert parsed["es"] == {"lang": "es", "dir": "ltr", "supported": 10}
    assert parsed["zh"] == {"lang": "zh-Hans", "dir": "ltr", "supported": 10}
    assert parsed["ar"] == {"lang": "ar", "dir": "rtl", "supported": 10}
    assert parsed["ja"] == {"lang": "ja", "dir": "ltr", "supported": 10}
    assert parsed["de"] == {"lang": "de", "dir": "ltr", "supported": 10}


def test_dashboard_and_pairing_templates_have_landmarks_locale_init_and_valid_scripts() -> None:
    assert 'class="skip-link"' in DASHBOARD_HTML
    assert '<main id="main-content" tabindex="-1">' in DASHBOARD_HTML
    assert 'role="tablist"' in DASHBOARD_HTML
    assert 'role="tab"' in DASHBOARD_HTML
    assert 'role="tabpanel"' in DASHBOARD_HTML
    assert 'role="dialog"' in DASHBOARD_HTML
    assert "syncAgentBoardLocale" in DASHBOARD_HTML
    assert "closeLifecycleModal();" in DASHBOARD_HTML

    lan_raw = render_lan_signin_gate_html("Roshi's Agent Board", canonical_hostname="https://roshi.board.local/")
    lan_html = lan_raw.decode("utf-8") if isinstance(lan_raw, bytes) else lan_raw
    assert 'class="skip-link"' in lan_html
    assert '<main id="main-content" tabindex="-1" class="card">' in lan_html
    assert 'role="status" aria-live="polite"' in lan_html
    assert 'role="alert" aria-live="assertive"' in lan_html
    assert "navigator.languages" in lan_html

    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")

    with tempfile.TemporaryDirectory() as td:
        idx = 0
        for name, html_doc in (("dashboard", DASHBOARD_HTML), ("lan_gate", lan_html)):
            for match in re.finditer(r"<script(?:\s+[^>]*)?>(.*?)</script>", html_doc, re.S | re.I):
                idx += 1
                js_path = pathlib.Path(td) / f"{name}_{idx}.js"
                js_path.write_text(match.group(1), encoding="utf-8")
                chk = subprocess.run([node, "--check", str(js_path)], capture_output=True, text=True)
                assert chk.returncode == 0, f"{name}_{idx}: {chk.stderr}"
        assert idx >= 2
