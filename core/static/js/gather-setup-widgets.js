(function () {
  function updateIntervalPreview(panel) {
    var valueInput = panel.querySelector("[data-gia-interval-value]");
    var unitSelect = panel.querySelector("[data-gia-interval-unit]");
    var preview = panel.querySelector("[data-gia-interval-preview]");
    if (!valueInput || !unitSelect || !preview) return;
    var rawValue = String(valueInput.value || "").trim();
    var unitLabel = unitSelect.options[unitSelect.selectedIndex]
      ? unitSelect.options[unitSelect.selectedIndex].textContent.split("·")[0].trim().toLowerCase()
      : "";
    if (!rawValue) {
      preview.textContent = "Manual only";
      return;
    }
    var numeric = Number(rawValue);
    if (!Number.isFinite(numeric) || numeric <= 0) {
      preview.textContent = "Enter a valid interval.";
      return;
    }
    var whole = Math.abs(numeric - Math.round(numeric)) < 0.00001;
    preview.textContent = "Every " + (whole ? String(Math.round(numeric)) : String(numeric)) + " " + unitLabel;
  }

  function bindRoot(root) {
    if (!root || root.dataset.giaGatherSetupBound === "1") return;
    root.dataset.giaGatherSetupBound = "1";

    root.querySelectorAll("[data-gia-time-group]").forEach(function (group) {
      var fields = Array.from(group.querySelectorAll(".gia-time-input"));
      fields.forEach(function (field, index) {
        field.addEventListener("input", function () {
          var digits = String(field.value || "").replace(/\D+/g, "");
          field.value = digits.slice(0, 2);
          if (digits.length > 2 && fields[index + 1]) {
            fields[index + 1].value = digits.slice(2, 4);
            fields[index + 1].focus();
            fields[index + 1].setSelectionRange(fields[index + 1].value.length, fields[index + 1].value.length);
            return;
          }
          if (field.value.length === 2 && fields[index + 1]) {
            fields[index + 1].focus();
            fields[index + 1].setSelectionRange(0, fields[index + 1].value.length);
          }
        });
      });
    });

    root.querySelectorAll("[data-gia-repeat-mode]").forEach(function (control) {
      var hidden = control.querySelector("[data-gia-repeat-mode-value]");
      var buttons = Array.from(control.querySelectorAll("[data-gia-repeat-choice]"));
      var panels = Array.from(control.parentElement.querySelectorAll("[data-gia-repeat-panel]"));
      function applyMode(mode) {
        buttons.forEach(function (button) {
          button.classList.toggle("is-active", button.getAttribute("data-gia-repeat-choice") === mode);
        });
        panels.forEach(function (panel) {
          panel.classList.toggle("is-active", panel.getAttribute("data-gia-repeat-panel") === mode);
        });
        if (hidden) hidden.value = mode === "daily_time" ? "daily_time" : "custom";
      }
      buttons.forEach(function (button) {
        button.addEventListener("click", function () {
          applyMode(button.getAttribute("data-gia-repeat-choice"));
        });
      });
      applyMode(hidden && hidden.value === "daily_time" ? "daily_time" : "custom");
    });

    root.querySelectorAll("[data-gia-repeat-panel='custom']").forEach(function (panel) {
      var valueInput = panel.querySelector("[data-gia-interval-value]");
      var unitSelect = panel.querySelector("[data-gia-interval-unit]");
      var suggestionButtons = panel.querySelectorAll("[data-gia-custom-suggestion]");
      if (valueInput) {
        valueInput.addEventListener("input", function () {
          updateIntervalPreview(panel);
        });
      }
      if (unitSelect) {
        unitSelect.addEventListener("change", function () {
          updateIntervalPreview(panel);
        });
      }
      suggestionButtons.forEach(function (button) {
        button.addEventListener("click", function () {
          if (!valueInput || !unitSelect) return;
          valueInput.value = button.getAttribute("data-gia-custom-value") || "";
          unitSelect.value = button.getAttribute("data-gia-custom-unit") || unitSelect.value;
          updateIntervalPreview(panel);
        });
      });
      updateIntervalPreview(panel);
    });

    var typeSelect = root.querySelector("[data-gia-gather-type]");
    var aiToggle = root.querySelector("[data-gia-ai-toggle]");
    var aiUnavailable = root.querySelector("[data-gia-ai-unavailable]");
    var aiCheckbox = root.querySelector("[data-gia-ai-checkbox]");
    if (typeSelect && aiToggle && aiUnavailable && aiCheckbox) {
      var syncAiState = function () {
        var value = String(typeSelect.value || "");
        var numeric = value === "integer" || value === "float";
        aiToggle.classList.toggle("is-hidden", numeric);
        aiUnavailable.classList.toggle("is-hidden", !numeric);
        if (numeric) {
          aiCheckbox.checked = false;
        }
      };
      typeSelect.addEventListener("change", syncAiState);
      syncAiState();
    }
  }

  function bindAll(root) {
    (root || document).querySelectorAll("[data-gia-gather-create-widget]").forEach(bindRoot);
  }

  document.addEventListener("DOMContentLoaded", function () {
    bindAll(document);
  });
  document.body.addEventListener("htmx:afterSwap", function (event) {
    bindAll(event.detail && event.detail.target ? event.detail.target : document);
  });
  document.addEventListener("gia:widget-ready", function (event) {
    bindAll(event.detail && event.detail.root ? event.detail.root : document);
  });
})();
