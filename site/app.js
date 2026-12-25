(() => {
  const SUPPORTED = ["en", "es", "zh-Hans", "hi", "ar", "pt", "fr", "ja", "ko", "de"];
  const RTL = new Set(["ar"]);
  const STORAGE_KEY = "roshi_agent_board_site_lang";
  const LABELS = {
    en: "English",
    es: "Espa\u00f1ol",
    "zh-Hans": "\u7b80\u4f53\u4e2d\u6587",
    hi: "\u0939\u093f\u0928\u094d\u0926\u0940",
    ar: "\u0627\u0644\u0639\u0631\u0628\u064a\u0629",
    pt: "Portugu\u00eas",
    fr: "Fran\u00e7ais",
    ja: "\u65e5\u672c\u8a9e",
    ko: "\ud55c\uad6d\uc5b4",
    de: "Deutsch",
  };
  const COPY = {
    en: {
      skip: "Skip to content",
      "nav.menu": "Menu",
      "nav.overview": "Overview",
      "nav.capabilities": "Capabilities",
      "nav.tools": "MCP Tools",
      "nav.cli": "CLI & Hosts",
      "nav.github": "GitHub",
      "lang.label": "Language",
      "home.title": "Roshi's Agent Board MCP",
      "cap.title": "Core Capabilities",
      "tools.title": "MCP Tool Reference",
      "cli.title": "CLI & Multi-Host Integration",
    },
    es: {
      skip: "Ir al contenido",
      "nav.menu": "Men\u00fa",
      "nav.overview": "Resumen",
      "nav.capabilities": "Capacidades",
      "nav.tools": "Herramientas MCP",
      "nav.cli": "CLI y Hosts",
      "nav.github": "GitHub",
      "lang.label": "Idioma",
      "home.title": "Roshi's Agent Board MCP",
      "cap.title": "Capacidades principales",
      "tools.title": "Referencia de herramientas MCP",
      "cli.title": "CLI e integraci\u00f3n multi-host",
    },
    "zh-Hans": {
      skip: "\u8df3\u8f6c\u5230\u6b63\u6587",
      "nav.menu": "\u83dc\u5355",
      "nav.overview": "\u6982\u89c8",
      "nav.capabilities": "\u6838\u5fc3\u80fd\u529b",
      "nav.tools": "MCP \u5de5\u5177",
      "nav.cli": "CLI \u4e0e\u5bbf\u4e3b",
      "nav.github": "GitHub",
      "lang.label": "\u8bed\u8a00",
      "home.title": "Roshi's Agent Board MCP",
      "cap.title": "\u6838\u5fc3\u80fd\u529b",
      "tools.title": "MCP \u5de5\u5177\u53c2\u8003",
      "cli.title": "CLI \u4e0e\u591a\u5bbf\u4e3b\u96c6\u6210",
    },
    hi: {
      skip: "\u092e\u0941\u0916\u094d\u092f \u0938\u093e\u092e\u0917\u094d\u0930\u0940 \u092a\u0930 \u091c\u093e\u090f\u0901",
      "nav.menu": "\u092e\u0947\u0928\u0942",
      "nav.overview": "\u0938\u093e\u0930\u093e\u0902\u0936",
      "nav.capabilities": "\u0915\u094d\u0937\u092e\u0924\u093e\u090f\u0901",
      "nav.tools": "MCP \u091f\u0942\u0932\u094d\u0938",
      "nav.cli": "CLI \u0914\u0930 \u0939\u094b\u0938\u094d\u091f",
      "nav.github": "GitHub",
      "lang.label": "\u092d\u093e\u0937\u093e",
      "home.title": "Roshi's Agent Board MCP",
      "cap.title": "\u092e\u0941\u0916\u094d\u092f \u0915\u094d\u0937\u092e\u0924\u093e\u090f\u0901",
      "tools.title": "MCP \u091f\u0942\u0932 \u0938\u0902\u0926\u0930\u094d\u092d",
      "cli.title": "CLI \u0914\u0930 \u092e\u0932\u094d\u091f\u0940-\u0939\u094b\u0938\u094d\u091f \u090f\u0915\u0940\u0915\u0930\u0923",
    },
    ar: {
      skip: "\u0627\u0644\u0627\u0646\u062a\u0642\u0627\u0644 \u0625\u0644\u0649 \u0627\u0644\u0645\u062d\u062a\u0648\u0649",
      "nav.menu": "\u0627\u0644\u0642\u0627\u0626\u0645\u0629",
      "nav.overview": "\u0646\u0638\u0631\u0629 \u0639\u0627\u0645\u0629",
      "nav.capabilities": "\u0627\u0644\u0642\u062f\u0631\u0627\u062a",
      "nav.tools": "\u0623\u062f\u0648\u0627\u062a MCP",
      "nav.cli": "\u0633\u0637\u0631 \u0627\u0644\u0623\u0648\u0627\u0645\u0631 \u0648\u0627\u0644\u0645\u0636\u064a\u0641\u0627\u062a",
      "nav.github": "GitHub",
      "lang.label": "\u0627\u0644\u0644\u063a\u0629",
      "home.title": "Roshi's Agent Board MCP",
      "cap.title": "\u0627\u0644\u0642\u062f\u0631\u0627\u062a \u0627\u0644\u0623\u0633\u0627\u0633\u064a\u0629",
      "tools.title": "\u0645\u0631\u062c\u0639 \u0623\u062f\u0648\u0627\u062a MCP",
      "cli.title": "\u0633\u0637\u0631 \u0627\u0644\u0623\u0648\u0627\u0645\u0631 \u0648\u062a\u0643\u0627\u0645\u0644 \u0627\u0644\u0645\u0636\u064a\u0641\u0627\u062a",
    },
    pt: {
      skip: "Ir para o conte\u00fado",
      "nav.menu": "Menu",
      "nav.overview": "Vis\u00e3o geral",
      "nav.capabilities": "Capacidades",
      "nav.tools": "Ferramentas MCP",
      "nav.cli": "CLI e Hosts",
      "nav.github": "GitHub",
      "lang.label": "Idioma",
      "home.title": "Roshi's Agent Board MCP",
      "cap.title": "Capacidades principais",
      "tools.title": "Refer\u00eancia de ferramentas MCP",
      "cli.title": "CLI e integra\u00e7\u00e3o multi-host",
    },
    fr: {
      skip: "Aller au contenu",
      "nav.menu": "Menu",
      "nav.overview": "Aper\u00e7u",
      "nav.capabilities": "Capacit\u00e9s",
      "nav.tools": "Outils MCP",
      "nav.cli": "CLI et h\u00f4tes",
      "nav.github": "GitHub",
      "lang.label": "Langue",
      "home.title": "Roshi's Agent Board MCP",
      "cap.title": "Capacit\u00e9s principales",
      "tools.title": "R\u00e9f\u00e9rence des outils MCP",
      "cli.title": "CLI et int\u00e9gration multi-h\u00f4te",
    },
    ja: {
      skip: "\u30b3\u30f3\u30c6\u30f3\u30c4\u3078\u79fb\u52d5",
      "nav.menu": "\u30e1\u30cb\u30e5\u30fc",
      "nav.overview": "\u6982\u8981",
      "nav.capabilities": "\u4e3b\u8981\u6a5f\u80fd",
      "nav.tools": "MCP \u30c4\u30fc\u30eb",
      "nav.cli": "CLI \u3068\u30db\u30b9\u30c8",
      "nav.github": "GitHub",
      "lang.label": "\u8a00\u8a9e",
      "home.title": "Roshi's Agent Board MCP",
      "cap.title": "\u4e3b\u8981\u6a5f\u80fd",
      "tools.title": "MCP \u30c4\u30fc\u30eb\u30ea\u30d5\u30a1\u30ec\u30f3\u30b9",
      "cli.title": "CLI \u3068\u30de\u30eb\u30c1\u30db\u30b9\u30c8\u9023\u643a",
    },
    ko: {
      skip: "\ubcf8\ubb38\uc73c\ub85c \uac74\ub108\ub6f0\uae30",
      "nav.menu": "\uba54\ub274",
      "nav.overview": "\uac1c\uc694",
      "nav.capabilities": "\ud575\uc2ec \uae30\ub2a5",
      "nav.tools": "MCP \ub3c4\uad6c",
      "nav.cli": "CLI \ubc0f \ud638\uc2a4\ud2b8",
      "nav.github": "GitHub",
      "lang.label": "\uc5b8\uc5b4",
      "home.title": "Roshi's Agent Board MCP",
      "cap.title": "\ud575\uc2ec \uae30\ub2a5",
      "tools.title": "MCP \ub3c4\uad6c \ucc38\uc870",
      "cli.title": "CLI \ubc0f \ub2e4\uc911 \ud638\uc2a4\ud2b8 \uc5f0\ub3d9",
    },
    de: {
      skip: "Zum Inhalt springen",
      "nav.menu": "Men\u00fc",
      "nav.overview": "\u00dcbersicht",
      "nav.capabilities": "Funktionen",
      "nav.tools": "MCP-Tools",
      "nav.cli": "CLI & Hosts",
      "nav.github": "GitHub",
      "lang.label": "Sprache",
      "home.title": "Roshi's Agent Board MCP",
      "cap.title": "Kernfunktionen",
      "tools.title": "MCP-Tool-Referenz",
      "cli.title": "CLI & Multi-Host-Integration",
    },
  };

  function normalizeLocale(tag) {
    if (!tag || typeof tag !== "string") return null;
    const cleaned = tag.trim();
    if (!cleaned) return null;
    if (SUPPORTED.includes(cleaned)) return cleaned;
    try {
      const loc = new Intl.Locale(cleaned);
      let max = loc;
      try { max = loc.maximize(); } catch (_) {}
      const lang = (max.language || loc.language || "").toLowerCase();
      if (lang === "zh") return "zh-Hans";
      if (SUPPORTED.includes(lang)) return lang;
    } catch (_) {
      const base = cleaned.split(/[-_]/)[0].toLowerCase();
      if (base === "zh") return "zh-Hans";
      if (SUPPORTED.includes(base)) return base;
    }
    return null;
  }

  function detectLocale() {
    try {
      const qs = new URLSearchParams(window.location.search || "");
      const qp = normalizeLocale(qs.get("lang"));
      if (qp) return qp;
    } catch (_) {}
    try {
      const saved = normalizeLocale(window.localStorage.getItem(STORAGE_KEY));
      if (saved) return saved;
    } catch (_) {}
    const list = Array.isArray(navigator.languages) && navigator.languages.length
      ? navigator.languages
      : [navigator.language || "en"];
    for (const candidate of list) {
      const hit = normalizeLocale(candidate);
      if (hit) return hit;
    }
    return "en";
  }

  function applyLocale(locale, persist) {
    const code = normalizeLocale(locale) || "en";
    const strings = COPY[code] || COPY.en;
    document.documentElement.lang = code;
    document.documentElement.dir = RTL.has(code) ? "rtl" : "ltr";
    if (persist) {
      try { window.localStorage.setItem(STORAGE_KEY, code); } catch (_) {}
    }
    document.querySelectorAll("[data-i18n]").forEach((el) => {
      const key = el.getAttribute("data-i18n");
      if (key && Object.prototype.hasOwnProperty.call(strings, key)) {
        el.textContent = strings[key];
      }
    });
    const sel = document.getElementById("site-lang-select");
    if (sel) {
      sel.value = code;
      sel.setAttribute("aria-label", strings["lang.label"] || "Language");
    }
    return code;
  }

  function ensureSwitcher(current) {
    const menu = document.getElementById("site-menu");
    if (!menu || document.getElementById("site-lang-select")) return;
    const li = document.createElement("li");
    li.className = "lang-item";
    const lbl = document.createElement("label");
    lbl.className = "sr-only";
    lbl.setAttribute("for", "site-lang-select");
    lbl.setAttribute("data-i18n", "lang.label");
    lbl.textContent = "Language";
    const sel = document.createElement("select");
    sel.id = "site-lang-select";
    sel.className = "site-lang-select";
    sel.setAttribute("aria-label", "Language");
    SUPPORTED.forEach((code) => {
      const opt = document.createElement("option");
      opt.value = code;
      opt.textContent = LABELS[code] || code;
      sel.appendChild(opt);
    });
    sel.value = current;
    sel.addEventListener("change", () => applyLocale(sel.value, true));
    li.appendChild(lbl);
    li.appendChild(sel);
    menu.appendChild(li);
  }

  function init() {
    const active = detectLocale();
    ensureSwitcher(active);
    applyLocale(active, false);
  }

  window.RoshiAgentBoardSiteI18n = {
    supported: SUPPORTED,
    normalizeLocale,
    detectLocale,
    applyLocale,
  };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
