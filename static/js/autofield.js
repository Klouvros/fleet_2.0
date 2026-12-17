(function () {
    "use strict";

    const LOCKED_LOOKUP_CLASSES = ["af-locked-lookup"];
    const LOCKED_CALC_CLASSES = ["af-locked-calc"];
    const OVERRIDE_CLASSES = ["af-override"];
    const TRIGGER_CLASSES = ["af-trigger"];

    function resolveEl(elOrId) {
        if (!elOrId) return null;
        if (typeof elOrId === "string") {
            return document.getElementById(elOrId) || document.querySelector(elOrId);
        }
        return elOrId;
    }

    function isCheckbox(el) {
        return el.tagName === "INPUT" && (el.type || "").toLowerCase() === "checkbox";
    }

    function isSelect(el) {
        return el.tagName === "SELECT";
    }

    function getFieldValue(el) {
        if (isCheckbox(el)) {
            return el.checked ? "1" : "";
        }
        return el.value == null ? "" : String(el.value);
    }

    function setFieldValue(el, value, opts) {
        opts = opts || {};
        if (isCheckbox(el)) {
            el.checked = Boolean(value && value !== "0" && value !== "false");
            return true;
        }
        if (isSelect(el)) {
            const raw = value == null ? "" : String(value);
            if (!raw) {
                el.value = "";
                return true;
            }
            // Exact match first
            for (let i = 0; i < el.options.length; i++) {
                if (el.options[i].value === raw) {
                    el.value = raw;
                    return true;
                }
            }
            if (opts.matchSelectFuzzy) {
                const target = raw.toLowerCase();
                for (let i = 0; i < el.options.length; i++) {
                    const optVal = (el.options[i].value || "").toLowerCase();
                    if (optVal && (target.indexOf(optVal) !== -1 || optVal.indexOf(target) !== -1)) {
                        el.value = el.options[i].value;
                        return true;
                    }
                }
            }
            return false;
        }
        el.value = value == null ? "" : String(value);
        return true;
    }

    function dispatchChangeEvents(el) {
        el.dataset.afProgrammatic = "1";
        try {
            el.dispatchEvent(new Event("input", { bubbles: true }));
            el.dispatchEvent(new Event("change", { bubbles: true }));
        } finally {
            delete el.dataset.afProgrammatic;
        }
    }

    function findAssociatedLabel(el) {
        if (el.id) {
            const escId = window.CSS && CSS.escape ? CSS.escape(el.id) : el.id;
            const lbl = document.querySelector('label[for="' + escId + '"]');
            if (lbl) return lbl;
        }
        const closestLbl = el.closest("label");
        if (closestLbl) return closestLbl;
        return null;
    }

    function getOrCreateMetaContainer(el, role) {
        if (el._afMetaEl && el._afMetaEl.isConnected) {
            return el._afMetaEl;
        }
        const lbl = findAssociatedLabel(el);
        const container = document.createElement("span");
        container.className = "af-meta inline-flex items-center gap-1 ml-1.5 align-middle";
        container.dataset.afMetaRole = role || "field";

        if (lbl) {
            lbl.appendChild(container);
        } else if (el.parentNode) {
            el.insertAdjacentElement("afterend", container);
        }
        el._afMetaEl = container;
        return container;
    }

    function hasValidationError(el) {
        if (el.getAttribute("aria-invalid") === "true") return true;
        const container = el.parentElement;
        if (!container) return false;
        if (container.querySelector(".text-red-600, .errorlist")) return true;
        const outer = container.parentElement;
        if (outer && el.closest("div") && el.closest("div").querySelector(".text-red-600, .errorlist")) {
            return true;
        }
        return false;
    }

    function clearVisualClasses(el) {
        el.classList.remove(
            ...LOCKED_LOOKUP_CLASSES,
            ...LOCKED_CALC_CLASSES,
            ...OVERRIDE_CLASSES,
            "af-flash"
        );
    }

    function buildDefaultTitle(el) {
        const mode = el.dataset.autofield || "lookup";
        const source = el.dataset.autofieldSource || "";
        const formula = el.dataset.autofieldFormula || "";
        if (mode === "calc") {
            return "Auto-calculated" + (formula ? " (" + formula + ")" : "") + ". Click to override manually.";
        }
        return "Auto-filled" + (source ? " from " + source : "") + ". Click to edit manually.";
    }

    function renderFieldMeta(el) {
        const meta = getOrCreateMetaContainer(el, "autofield");
        if (!meta) return;
        meta.innerHTML = "";

        const state = el.dataset.afState || "locked";
        const mode = el.dataset.autofield || "lookup";
        const source = el.dataset.autofieldSource || "";
        const formula = el.dataset.autofieldFormula || "";
        const filledBy = el.dataset.afFilledSource || "";

        const pill = document.createElement("span");
        if (state === "override") {
            pill.className = "af-pill af-pill-override";
            pill.textContent = el.dataset.afOverrideLabel || "Manual Override";
            meta.appendChild(pill);

            const resetBtn = document.createElement("button");
            resetBtn.type = "button";
            resetBtn.className = "af-reset-btn";
            resetBtn.textContent = "↺ Auto";
            resetBtn.title = "Revert to automatic value";
            resetBtn.addEventListener("click", function (evt) {
                evt.preventDefault();
                evt.stopPropagation();
                resetToAuto(el);
            });
            meta.appendChild(resetBtn);
            return;
        }

        if (state === "manual") {
            pill.className = "af-pill af-pill-manual";
            pill.textContent = el.dataset.afManualLabel || "Manual";
            meta.appendChild(pill);
            return;
        }

        // Locked state
        if (mode === "calc") {
            pill.className = "af-pill af-pill-calc";
            pill.textContent = "ƒ Auto-Calc" + (formula ? " · " + formula : "");
        } else if (filledBy || el.dataset.afFilled === "true") {
            pill.className = "af-pill af-pill-filled";
            const srcLabel = filledBy || source || "Lookup";
            pill.textContent = "✓ From " + srcLabel;
        } else {
            pill.className = "af-pill af-pill-lookup";
            pill.textContent = source ? "Auto · " + source : "Auto-Filled";
        }
        meta.appendChild(pill);
    }

    function applyLockedState(el, opts) {
        opts = opts || {};
        if (el.disabled) return;

        const mode = el.dataset.autofield || "lookup";
        el.dataset.afState = "locked";
        if (opts.filledSource !== undefined) {
            el.dataset.afFilledSource = opts.filledSource;
        }
        if (opts.filled !== undefined) {
            el.dataset.afFilled = opts.filled ? "true" : "false";
        }

        clearVisualClasses(el);
        if (mode === "calc") {
            el.classList.add(...LOCKED_CALC_CLASSES);
        } else {
            el.classList.add(...LOCKED_LOOKUP_CLASSES);
        }

        el.tabIndex = -1;
        el.title = buildDefaultTitle(el);

        if (isSelect(el) || isCheckbox(el)) {
            el.dataset.afLocked = "1";
        } else {
            el.readOnly = true;
            el.dataset.afLocked = "1";
        }

        renderFieldMeta(el);
    }

    function applyUnlockedState(el, opts) {
        opts = opts || {};
        if (el.disabled) return;

        const asOverride = opts.asOverride !== false;
        el.dataset.afState = asOverride ? "override" : "manual";
        el.dataset.afLocked = "0";
        if (opts.label) {
            if (asOverride) {
                el.dataset.afOverrideLabel = opts.label;
            } else {
                el.dataset.afManualLabel = opts.label;
            }
        } else {
            delete el.dataset.afOverrideLabel;
            delete el.dataset.afManualLabel;
        }

        clearVisualClasses(el);
        if (asOverride) {
            el.classList.add(...OVERRIDE_CLASSES);
        }

        el.tabIndex = 0;
        if (!isSelect(el) && !isCheckbox(el)) {
            el.readOnly = false;
        }
        el.removeAttribute("title");

        renderFieldMeta(el);
    }

    function resetToAuto(el) {
        if (!el || el.disabled) return;
        const mode = el.dataset.autofield || "lookup";
        let restoreVal = el.dataset.afLastAutoValue;
        if (restoreVal === undefined) {
            restoreVal = mode === "calc" ? (el.dataset.afInitialValue || "") : "";
        }

        if (isCheckbox(el)) {
            setFieldValue(el, restoreVal === "1");
        } else {
            setFieldValue(el, restoreVal);
        }

        const wasFilled = Boolean(el.dataset.afFilledSource || (restoreVal !== "" && el.dataset.afFilled === "true"));
        applyLockedState(el, { filled: wasFilled });
        dispatchChangeEvents(el);
    }

    function attachSoftLockHandlers(el) {
        if (el.dataset.afHandlersBound === "1") return;
        el.dataset.afHandlersBound = "1";

        function unlockOnInteract() {
            if (el.disabled) return;
            if (el.dataset.afState === "locked") {
                applyUnlockedState(el, { asOverride: true });
            }
        }

        el.addEventListener("mousedown", unlockOnInteract);
        el.addEventListener("click", unlockOnInteract);

        el.addEventListener("keydown", function (evt) {
            if (el.disabled) return;
            if (el.dataset.afState === "locked" && evt.key !== "Tab" && evt.key !== "Escape") {
                applyUnlockedState(el, { asOverride: true });
            }
        });

        el.addEventListener("input", function () {
            if (el.dataset.afProgrammatic === "1" || el.disabled) return;
            if (el.dataset.afState === "locked") {
                applyUnlockedState(el, { asOverride: true });
            }
        });

        el.addEventListener("change", function () {
            if (el.dataset.afProgrammatic === "1" || el.disabled) return;
            if (el.dataset.afState === "locked") {
                applyUnlockedState(el, { asOverride: true });
            }
        });
    }

    function initTrigger(el) {
        if (el.disabled) return;
        if (!el.classList.contains("af-trigger")) {
            el.classList.add(...TRIGGER_CLASSES);
        }
        if (el.dataset.afTriggerInit === "1") return;
        el.dataset.afTriggerInit = "1";

        // Avoid overwriting autofield meta if same element also has data-autofield
        if (el.dataset.autofield) return;

        const labelText = (el.dataset.autofieldTrigger || "").trim() || "Lookup Key";
        const meta = getOrCreateMetaContainer(el, "trigger");
        if (!meta) return;
        meta.innerHTML = "";
        const pill = document.createElement("span");
        pill.className = "af-pill af-pill-trigger";
        pill.textContent = labelText;
        meta.appendChild(pill);
    }

    function initAutoField(el) {
        if (el.disabled) return;
        if (el.dataset.afInit === "1") return;
        el.dataset.afInit = "1";

        const initialVal = getFieldValue(el);
        el.dataset.afInitialValue = initialVal;
        el.dataset.afLastAutoValue = initialVal;

        attachSoftLockHandlers(el);

        const startUnlocked = el.dataset.autofieldStartUnlocked === "true";
        const hasErr = hasValidationError(el);
        if (hasErr || startUnlocked) {
            applyUnlockedState(el, {
                asOverride: Boolean(initialVal && startUnlocked && el.dataset.autofield === "calc"),
                label: hasErr ? "Fix Error" : (initialVal && el.dataset.autofield === "calc" ? "Manual Override" : "Manual"),
            });
            return;
        }

        const isPreFilled = el.dataset.autofieldFilled === "true" || (initialVal !== "" && el.dataset.autofield !== "calc");
        applyLockedState(el, {
            filled: isPreFilled,
            filledSource: isPreFilled ? (el.dataset.autofieldSource || "") : "",
        });
    }

    function init(root) {
        const scope = root || document;
        scope.querySelectorAll("[data-autofield-trigger]").forEach(initTrigger);
        scope.querySelectorAll("[data-autofield]").forEach(initAutoField);
    }

    function isManual(elOrId) {
        const el = resolveEl(elOrId);
        if (!el) return false;
        return el.dataset.afState === "override";
    }

    function fill(elOrId, value, opts) {
        const el = resolveEl(elOrId);
        if (!el || el.disabled) return false;
        opts = opts || {};

        if (!el.dataset.afInit) {
            initAutoField(el);
        }

        if (isManual(el) && !opts.force) {
            return false;
        }

        if (value === undefined || value === null || value === "") {
            return false;
        }

        const applied = setFieldValue(el, value, opts);
        if (!applied) return false;

        el.dataset.afLastAutoValue = getFieldValue(el);
        const src = opts.sourceLabel || el.dataset.autofieldSource || "Lookup";
        applyLockedState(el, { filled: true, filledSource: src });

        // Brief visual pulse
        el.classList.remove("af-flash");
        void el.offsetWidth;
        el.classList.add("af-flash");

        if (!opts.silent) {
            dispatchChangeEvents(el);
        }
        return true;
    }

    function unlock(elOrId, opts) {
        const el = resolveEl(elOrId);
        if (!el || el.disabled) return;
        if (!el.dataset.afInit) {
            initAutoField(el);
        }
        applyUnlockedState(el, opts || { asOverride: true });
    }

    function lock(elOrId, opts) {
        const el = resolveEl(elOrId);
        if (!el || el.disabled) return;
        opts = opts || {};
        if (!el.dataset.afInit) {
            initAutoField(el);
        }
        if ("value" in opts) {
            setFieldValue(el, opts.value, opts);
            el.dataset.afLastAutoValue = getFieldValue(el);
            if (!opts.silent) {
                dispatchChangeEvents(el);
            }
        }
        applyLockedState(el, {
            filled: Boolean(opts.filled),
            filledSource: opts.sourceLabel || "",
        });
    }

    function unlockGroup(groupName, opts) {
        if (!groupName) return;
        document.querySelectorAll('[data-autofield-group="' + groupName + '"]').forEach(function (el) {
            if (!isManual(el)) {
                unlock(el, opts || { asOverride: false });
            }
        });
    }

    function lockGroup(groupName, opts) {
        if (!groupName) return;
        document.querySelectorAll('[data-autofield-group="' + groupName + '"]').forEach(function (el) {
            if (!isManual(el)) {
                lock(el, opts || {});
            }
        });
    }

    window.FleetAutoField = {
        init: init,
        isManual: isManual,
        fill: fill,
        unlock: unlock,
        lock: lock,
        unlockGroup: unlockGroup,
        lockGroup: lockGroup,
    };

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", function () {
            init(document);
        });
    } else {
        init(document);
    }

    document.body.addEventListener("htmx:afterSwap", function (evt) {
        init((evt && evt.detail && evt.detail.target) || document);
    });
})();
