(function () {
  "use strict";

  // Delegated on document (not #live-root) so it keeps working after
  // live-updates.js swaps page content via innerHTML, which never executes
  // inline <script> tags from the swapped-in markup.

  function getValuesByKey() {
    var el = document.getElementById("hypervisor-filter-values");
    if (!el) return {};
    try {
      return JSON.parse(el.textContent || "{}");
    } catch (_err) {
      return {};
    }
  }

  document.addEventListener("change", function (e) {
    if (!e.target || e.target.id !== "hypervisorFilterKey") return;
    var valuesSelect = document.getElementById("hypervisorFilterValues");
    if (!valuesSelect) return;
    var valuesByKey = getValuesByKey();
    valuesSelect.innerHTML = "";
    (valuesByKey[e.target.value] || []).forEach(function (value) {
      var opt = document.createElement("option");
      opt.value = value;
      opt.textContent = value;
      valuesSelect.appendChild(opt);
    });
  });

  document.addEventListener("click", function (e) {
    var btn = e.target.closest("#hypervisorFilterAddCustom");
    if (!btn) return;
    var customInput = document.getElementById("hypervisorFilterCustomValue");
    var valuesSelect = document.getElementById("hypervisorFilterValues");
    if (!customInput || !valuesSelect) return;
    var value = customInput.value.trim();
    if (!value) return;
    var opt = Array.from(valuesSelect.options).find(function (o) { return o.value === value; });
    if (!opt) {
      opt = document.createElement("option");
      opt.value = value;
      opt.textContent = value;
      valuesSelect.appendChild(opt);
    }
    opt.selected = true;
    customInput.value = "";
  });
})();
