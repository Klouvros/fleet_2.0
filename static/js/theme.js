/**
 * Fleet 2.0 Live Theme & Dark Mode Switcher Controller
 * - Zero DB writes, zero page reloads, works for READ_ONLY and crm_leads_setter
 * - Stores user overrides in first-party cookies (SSR source of truth) + localStorage
 * - Cleanly clears BOTH cookie & localStorage on "Reset to Org Default"
 */
(function () {
  "use strict";

  var THEME_COOKIE = "fleet2_theme";
  var MODE_COOKIE = "fleet2_mode";
  var MAX_AGE_SECONDS = 31536000; // 1 year

  var META_COLORS = {
    fleet_blue: ["#0f172a", "#090d16"],
    nyc_taxi: ["#1c1917", "#0c0a09"],
    emerald_ops: ["#062c22", "#041b15"],
    steel_slate: ["#18181b", "#09090b"],
    crimson_dispatch: ["#290d14", "#16070b"],
    ocean_teal: ["#0d2b2e", "#07181a"],
  };

  var VALID_THEMES = Object.keys(META_COLORS);
  var VALID_MODES = ["light", "dark", "system"];

  function isValidTheme(val) {
    return typeof val === "string" && VALID_THEMES.indexOf(val) !== -1;
  }

  function isValidMode(val) {
    return typeof val === "string" && VALID_MODES.indexOf(val) !== -1;
  }

  function setCookie(name, value, maxAge) {
    var secure = window.location && window.location.protocol === "https:" ? "; Secure" : "";
    document.cookie =
      name +
      "=" +
      encodeURIComponent(value) +
      "; Path=/; Max-Age=" +
      String(maxAge) +
      "; SameSite=Lax" +
      secure;
  }

  function clearCookie(name) {
    var secure = window.location && window.location.protocol === "https:" ? "; Secure" : "";
    document.cookie = name + "=; Path=/; Max-Age=0; SameSite=Lax" + secure;
  }

  function resolveMode(mode) {
    if (mode === "dark") return "dark";
    if (mode === "system") {
      try {
        return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
          ? "dark"
          : "light";
      } catch (e) {
        return "light";
      }
    }
    return "light";
  }

  function updateMetaThemeColor(themeKey, resolvedMode) {
    var pair = META_COLORS[themeKey] || META_COLORS.fleet_blue;
    var hex = resolvedMode === "dark" ? pair[1] : pair[0];
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) {
      meta.setAttribute("content", hex);
    }
  }

  function getOrgDefaultTheme() {
    var org = document.documentElement.getAttribute("data-org-theme") || "fleet_blue";
    return isValidTheme(org) ? org : "fleet_blue";
  }

  function hasCustomThemeOverride() {
    try {
      var cookies = document.cookie ? document.cookie.split(";") : [];
      for (var i = 0; i < cookies.length; i++) {
        var part = cookies[i].trim();
        if (part.indexOf(THEME_COOKIE + "=") === 0) {
          var v = decodeURIComponent(part.substring(THEME_COOKIE.length + 1)).trim().toLowerCase();
          if (isValidTheme(v)) return true;
        }
      }
    } catch (e) {}
    return false;
  }

  function syncPickerUI() {
    var html = document.documentElement;
    var activeTheme = html.getAttribute("data-theme") || getOrgDefaultTheme();
    var activeMode = html.getAttribute("data-mode") || "light";
    var resolvedMode = html.getAttribute("data-resolved-mode") || "light";
    var hasOverride = hasCustomThemeOverride();

    // Mode segmented buttons
    var modeBtns = document.querySelectorAll("[data-theme-mode-btn]");
    for (var i = 0; i < modeBtns.length; i++) {
      var btn = modeBtns[i];
      var isSelected = btn.getAttribute("data-theme-mode-btn") === activeMode;
      btn.setAttribute("aria-pressed", isSelected ? "true" : "false");
      if (isSelected) {
        btn.classList.add("f2-mode-seg-active");
      } else {
        btn.classList.remove("f2-mode-seg-active");
      }
    }

    // Swatch buttons
    var swatchBtns = document.querySelectorAll("[data-theme-swatch-btn]");
    for (var j = 0; j < swatchBtns.length; j++) {
      var sw = swatchBtns[j];
      var isActive = sw.getAttribute("data-theme-swatch-btn") === activeTheme;
      sw.setAttribute("aria-pressed", isActive ? "true" : "false");
      if (isActive) {
        sw.classList.add("f2-swatch-active");
      } else {
        sw.classList.remove("f2-swatch-active");
      }
      var check = sw.querySelector("[data-swatch-check]");
      if (check) {
        if (isActive) {
          check.classList.remove("hidden");
        } else {
          check.classList.add("hidden");
        }
      }
    }

    // Reset button visibility/hint
    var resetBtns = document.querySelectorAll("[data-theme-reset-btn]");
    for (var k = 0; k < resetBtns.length; k++) {
      resetBtns[k].setAttribute("data-has-override", hasOverride ? "true" : "false");
    }

    // Sun/Moon trigger icon sync
    var sunIcons = document.querySelectorAll("[data-theme-icon-sun]");
    var moonIcons = document.querySelectorAll("[data-theme-icon-moon]");
    for (var s = 0; s < sunIcons.length; s++) {
      sunIcons[s].classList.toggle("hidden", resolvedMode === "dark");
    }
    for (var m = 0; m < moonIcons.length; m++) {
      moonIcons[m].classList.toggle("hidden", resolvedMode !== "dark");
    }
  }

  function applyState(themeKey, mode) {
    var html = document.documentElement;
    var safeTheme = isValidTheme(themeKey) ? themeKey : getOrgDefaultTheme();
    var safeMode = isValidMode(mode) ? mode : "light";
    var resolved = resolveMode(safeMode);

    html.setAttribute("data-theme", safeTheme);
    html.setAttribute("data-mode", safeMode);
    html.setAttribute("data-resolved-mode", resolved);
    updateMetaThemeColor(safeTheme, resolved);
    syncPickerUI();

    try {
      window.dispatchEvent(
        new CustomEvent("fleet2:themechange", {
          detail: { theme: safeTheme, mode: safeMode, resolvedMode: resolved },
        })
      );
    } catch (e) {}
  }

  function setTheme(themeKey) {
    if (!isValidTheme(themeKey)) return;
    setCookie(THEME_COOKIE, themeKey, MAX_AGE_SECONDS);
    try {
      window.localStorage.setItem(THEME_COOKIE, themeKey);
    } catch (e) {}
    var currentMode = document.documentElement.getAttribute("data-mode") || "light";
    applyState(themeKey, currentMode);
  }

  function setMode(mode) {
    if (!isValidMode(mode)) return;
    setCookie(MODE_COOKIE, mode, MAX_AGE_SECONDS);
    try {
      window.localStorage.setItem(MODE_COOKIE, mode);
    } catch (e) {}
    var currentTheme = document.documentElement.getAttribute("data-theme") || getOrgDefaultTheme();
    applyState(currentTheme, mode);
  }

  function resetToOrgDefault() {
    // Clear BOTH cookie (Max-Age=0) and localStorage so <head> script never resurrects old preset
    clearCookie(THEME_COOKIE);
    try {
      window.localStorage.removeItem(THEME_COOKIE);
    } catch (e) {}
    var orgTheme = getOrgDefaultTheme();
    var currentMode = document.documentElement.getAttribute("data-mode") || "light";
    applyState(orgTheme, currentMode);
  }

  function closeAllPopovers(exceptPanel) {
    var panels = document.querySelectorAll("[data-theme-popover-panel]");
    for (var i = 0; i < panels.length; i++) {
      if (panels[i] !== exceptPanel) {
        panels[i].classList.add("hidden");
      }
    }
    var triggers = document.querySelectorAll("[data-theme-popover-trigger]");
    for (var j = 0; j < triggers.length; j++) {
      var targetId = triggers[j].getAttribute("aria-controls");
      var targetPanel = targetId ? document.getElementById(targetId) : null;
      triggers[j].setAttribute(
        "aria-expanded",
        targetPanel && !targetPanel.classList.contains("hidden") ? "true" : "false"
      );
    }
  }

  // Event delegation across desktop header, mobile hamburger drawer, and Call Mode top bar
  document.addEventListener("click", function (ev) {
    var target = ev.target;
    if (!target || !target.closest) return;

    var trigger = target.closest("[data-theme-popover-trigger]");
    if (trigger) {
      ev.preventDefault();
      ev.stopPropagation();
      var panelId = trigger.getAttribute("aria-controls");
      var panel = panelId ? document.getElementById(panelId) : null;
      if (!panel) return;
      var willOpen = panel.classList.contains("hidden");
      closeAllPopovers(willOpen ? panel : null);
      if (willOpen) {
        panel.classList.remove("hidden");
        trigger.setAttribute("aria-expanded", "true");
        syncPickerUI();
      } else {
        panel.classList.add("hidden");
        trigger.setAttribute("aria-expanded", "false");
      }
      return;
    }

    var modeBtn = target.closest("[data-theme-mode-btn]");
    if (modeBtn) {
      ev.preventDefault();
      setMode(modeBtn.getAttribute("data-theme-mode-btn"));
      return;
    }

    var swatchBtn = target.closest("[data-theme-swatch-btn]");
    if (swatchBtn) {
      ev.preventDefault();
      setTheme(swatchBtn.getAttribute("data-theme-swatch-btn"));
      return;
    }

    var resetBtn = target.closest("[data-theme-reset-btn]");
    if (resetBtn) {
      ev.preventDefault();
      resetToOrgDefault();
      return;
    }

    if (!target.closest("[data-theme-popover-panel]")) {
      closeAllPopovers(null);
    }
  });

  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape") {
      closeAllPopovers(null);
    }
  });

  // Live OS color-scheme listener when user is in "system" mode
  try {
    var mq = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)");
    if (mq) {
      var handleSystemChange = function () {
        var html = document.documentElement;
        if (html.getAttribute("data-mode") === "system") {
          applyState(html.getAttribute("data-theme") || getOrgDefaultTheme(), "system");
        }
      };
      if (mq.addEventListener) {
        mq.addEventListener("change", handleSystemChange);
      } else if (mq.addListener) {
        mq.addListener(handleSystemChange);
      }
    }
  } catch (e) {}

  // Expose tiny public API for debugging/testing
  window.Fleet2Theme = {
    setTheme: setTheme,
    setMode: setMode,
    resetToOrgDefault: resetToOrgDefault,
    syncPickerUI: syncPickerUI,
  };

  syncPickerUI();
})();
