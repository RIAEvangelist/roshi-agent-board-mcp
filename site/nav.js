(() => {
  const header = document.querySelector(".site-header");
  const inner = header && header.querySelector(".header-inner");
  const menu = document.getElementById("site-menu");
  if (!header || !inner || !menu) return;

  if (!Object.hasOwn(HTMLElement.prototype, "popover")) {
    import("https://unpkg.com/@oddbird/popover-polyfill@latest/dist/popover.min.js").catch(() => {});
  }

  let lastCollapsedWidth = 0;

  function syncNav(force) {
    const isWide = header.classList.contains("is-wide");
    const headerW = header.clientWidth;
    if (!force && !isWide && headerW <= lastCollapsedWidth) return;

    const wasOpen = !isWide && typeof menu.matches === "function" && (() => {
      try { return menu.matches(":popover-open"); } catch { return false; }
    })();

    header.classList.add("is-measuring");
    header.classList.add("is-wide");
    menu.removeAttribute("popover");
    const fits = inner.scrollWidth <= inner.clientWidth + 1;

    if (fits) {
      lastCollapsedWidth = 0;
    } else {
      header.classList.remove("is-wide");
      menu.setAttribute("popover", "auto");
      lastCollapsedWidth = headerW;
      if (wasOpen && typeof menu.showPopover === "function") {
        try { menu.showPopover(); } catch {}
      }
    }
    requestAnimationFrame(() => header.classList.remove("is-measuring"));
  }

  const ro = new ResizeObserver(() => syncNav(false));
  ro.observe(header);
  ro.observe(menu);
  if (document.fonts && document.fonts.ready) {
    document.fonts.ready.then(() => syncNav(true));
  }
  syncNav(true);
})();
