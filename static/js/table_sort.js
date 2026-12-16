/**
 * Lightweight zero-dependency client-side table sorter for compact unpaginated
 * tables marked with `data-client-sort="true"`.
 * Skips headers marked `data-no-sort` or already containing server-side links.
 */
(function () {
    "use strict";

    function parseSortValue(rawText) {
        var text = (rawText || "").replace(/\s+/g, " ").trim();
        if (!text || text === "—" || text === "-" || text.toLowerCase() === "n/a") {
            return { isNull: true, kind: 3, val: "" };
        }
        // Strip leading $, commas, trailing %, /wk, /yr for numeric comparison
        var numCandidate = text
            .replace(/^\((.+)\)$/, "-$1")
            .replace(/\$/g, "")
            .replace(/,/g, "")
            .replace(/%.*$/, "")
            .replace(/\/(wk|mo|yr|day)$/i, "")
            .trim();
        if (/^-?\d+(?:\.\d+)?$/.test(numCandidate)) {
            return { isNull: false, kind: 0, val: parseFloat(numCandidate) };
        }
        // ISO date YYYY-MM-DD
        if (/^\d{4}-\d{2}-\d{2}/.test(text)) {
            var isoTs = Date.parse(text.slice(0, 10));
            if (!isNaN(isoTs)) {
                return { isNull: false, kind: 0, val: isoTs };
            }
        }
        // US date MM/DD/YYYY or Month D, YYYY
        if (/^(?:\d{1,2}\/\d{1,2}\/\d{2,4}|[A-Z][a-z]{2,8}\s+\d{1,2},\s*\d{4})/.test(text)) {
            var parsedTs = Date.parse(text);
            if (!isNaN(parsedTs)) {
                return { isNull: false, kind: 0, val: parsedTs };
            }
        }
        return { isNull: false, kind: 1, val: text.toLowerCase() };
    }

    function compareParsed(a, b, desc) {
        if (a.isNull && b.isNull) return 0;
        if (a.isNull) return 1;
        if (b.isNull) return -1;
        if (a.kind !== b.kind) {
            return a.kind - b.kind;
        }
        var cmp = 0;
        if (a.val < b.val) cmp = -1;
        else if (a.val > b.val) cmp = 1;
        return desc ? -cmp : cmp;
    }

    function initClientSortTable(table) {
        if (!table || table.dataset.clientSortBound === "1") return;
        var thead = table.querySelector("thead");
        var tbody = table.querySelector("tbody");
        if (!thead || !tbody) return;
        var headers = thead.querySelectorAll("th");
        if (!headers.length) return;
        table.dataset.clientSortBound = "1";

        headers.forEach(function (th, colIdx) {
            if (th.hasAttribute("data-no-sort")) return;
            if (th.querySelector("a[href]")) return;
            if (!th.textContent.trim()) return;

            th.classList.add("cursor-pointer", "select-none", "hover:text-slate-900");
            var indicator = document.createElement("span");
            indicator.className = "client-sort-ind ml-1 text-[10px] text-slate-300";
            indicator.textContent = "↕";
            th.appendChild(indicator);

            th.addEventListener("click", function () {
                var curDir = th.getAttribute("data-sort-dir") || "";
                var nextDir = curDir === "asc" ? "desc" : "asc";
                headers.forEach(function (other) {
                    other.removeAttribute("data-sort-dir");
                    var ind = other.querySelector(".client-sort-ind");
                    if (ind) {
                        ind.textContent = "↕";
                        ind.className = "client-sort-ind ml-1 text-[10px] text-slate-300";
                    }
                });
                th.setAttribute("data-sort-dir", nextDir);
                indicator.textContent = nextDir === "desc" ? "↓" : "↑";
                indicator.className = "client-sort-ind ml-1 text-[10px] text-slate-900 font-bold";

                var rows = Array.prototype.slice.call(tbody.querySelectorAll("tr"));
                if (rows.length <= 1) return;
                rows.sort(function (r1, r2) {
                    var c1 = r1.children[colIdx];
                    var c2 = r2.children[colIdx];
                    var v1 = parseSortValue(c1 ? (c1.getAttribute("data-sort-value") || c1.textContent) : "");
                    var v2 = parseSortValue(c2 ? (c2.getAttribute("data-sort-value") || c2.textContent) : "");
                    return compareParsed(v1, v2, nextDir === "desc");
                });
                rows.forEach(function (r) {
                    tbody.appendChild(r);
                });
            });
        });
    }

    function scanTables() {
        document.querySelectorAll('table[data-client-sort="true"]').forEach(initClientSortTable);
    }

    document.addEventListener("DOMContentLoaded", scanTables);
    document.addEventListener("htmx:afterSwap", scanTables);
})();
