(function () {
  function getWidgetShell(root) {
    return root && root.closest ? root.closest(".js-gia-widget-shell") : null;
  }

  function readChartPayload(root) {
    var scriptId = root && root.getAttribute("data-gather-chart-payload-id");
    if (!scriptId) {
      return null;
    }
    var payloadNode = document.getElementById(scriptId);
    if (!payloadNode) {
      return null;
    }
    try {
      return JSON.parse(payloadNode.textContent || "{}");
    } catch (_error) {
      return null;
    }
  }

  function setChartLoading(root, loading) {
    if (!root) {
      return;
    }
    root.classList.toggle("is-loading", !!loading);
    root.setAttribute("aria-busy", loading ? "true" : "false");
    root.querySelectorAll("[data-gather-chart-definition], [data-gather-chart-type], [data-gather-chart-range], [data-gather-chart-field]").forEach(function (node) {
      node.disabled = !!loading;
    });
    var overlay = root.querySelector("[data-gather-chart-loading]");
    if (overlay) {
      overlay.setAttribute("aria-hidden", loading ? "false" : "true");
    }
  }

  function bindLoadingReset(control, root) {
    if (!control || !root) {
      return;
    }
    var clear = function () {
      setChartLoading(root, false);
      control.removeEventListener("htmx:afterSwap", clear);
      control.removeEventListener("htmx:responseError", clear);
      control.removeEventListener("htmx:sendError", clear);
      control.removeEventListener("htmx:timeout", clear);
    };
    control.addEventListener("htmx:afterSwap", clear, { once: true });
    control.addEventListener("htmx:responseError", clear, { once: true });
    control.addEventListener("htmx:sendError", clear, { once: true });
    control.addEventListener("htmx:timeout", clear, { once: true });
  }

  function finalizeRequest(requestResult, root) {
    if (requestResult && typeof requestResult.finally === "function") {
      requestResult.finally(function () {
        setChartLoading(root, false);
      });
      return;
    }
    window.setTimeout(function () {
      setChartLoading(root, false);
    }, 15000);
  }

  function getCsrfToken() {
    var input = document.querySelector('[name=csrfmiddlewaretoken]');
    if (input && input.value) {
      return input.value;
    }
    var match = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/);
    return match ? decodeURIComponent(match[1]) : "";
  }

  function formatTimeLabel(raw, chartData) {
    if (chartData.chart_kind === "bar") {
      return raw;
    }
    var date = new Date(raw);
    if (Number.isNaN(date.getTime())) {
      return raw;
    }
    var labels = Array.isArray(chartData.labels) ? chartData.labels : [];
    var sameDay = labels.length > 1 && labels.every(function (label) {
      var candidate = new Date(label);
      return !Number.isNaN(candidate.getTime())
        && candidate.getUTCFullYear() === date.getUTCFullYear()
        && candidate.getUTCMonth() === date.getUTCMonth()
        && candidate.getUTCDate() === date.getUTCDate();
    });
    if (sameDay) {
      return date.toLocaleTimeString([], {
        hour: "2-digit",
        minute: "2-digit",
      });
    }
    return date.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  }

  function chartReloadUrl(root, chartData, kind) {
    var definitionSelect = root.querySelector("[data-gather-chart-definition]");
    var fieldSelect = root.querySelector("[data-gather-chart-field]");
    var rangeSelect = root.querySelector("[data-gather-chart-range]");
    var definition = definitionSelect ? definitionSelect.value : chartData.definition_id;
    var field = fieldSelect ? fieldSelect.value : (chartData.field_key || "");
    var rangeKey = rangeSelect ? rangeSelect.value : (chartData.range_key || "90d");
    if (!definition) {
      return "";
    }
    var url = "/gather/graphs/widget/chart/?definition="
      + encodeURIComponent(definition)
      + "&chart=" + encodeURIComponent(kind || chartData.graph_type || "line")
      + "&range=" + encodeURIComponent(rangeKey || "90d");
    if (field) {
      url += "&field=" + encodeURIComponent(field);
    }
    return url;
  }

  function chartRequestBody(root, chartData, kind) {
    var definitionSelect = root.querySelector("[data-gather-chart-definition]");
    var fieldSelect = root.querySelector("[data-gather-chart-field]");
    var rangeSelect = root.querySelector("[data-gather-chart-range]");
    var definition = definitionSelect ? definitionSelect.value : chartData.definition_id;
    var field = fieldSelect ? fieldSelect.value : (chartData.field_key || "");
    var rangeKey = rangeSelect ? rangeSelect.value : (chartData.range_key || "90d");
    var params = new URLSearchParams();
    params.set("definition", definition || "");
    params.set("chart", kind || chartData.graph_type || "line");
    params.set("range", rangeKey || "90d");
    if (field) {
      params.set("field", field);
    }
    if (chartData.from_iso) {
      params.set("from", chartData.from_iso);
    }
    if (chartData.to_iso) {
      params.set("to", chartData.to_iso);
    }
    return params;
  }

  function updateChartSummary(root, chartData, chart) {
    var summary = root.querySelector("[data-gather-chart-summary]");
    if (!summary) {
      return;
    }
    var count = Array.isArray(chartData.values)
      ? chartData.values.length
      : (chart && chart.data && chart.data.datasets && chart.data.datasets[0] && chart.data.datasets[0].data
        ? chart.data.datasets[0].data.length
        : 0);
    if (!count) {
      summary.textContent = "No captures in this range yet.";
      return;
    }
    var parts = [count + " point" + (count === 1 ? "" : "s") + " in view"];
    if (chartData.range_label) {
      parts.push(chartData.range_label);
    }
    if (chartData.earliest_label && chartData.latest_label) {
      parts.push(chartData.earliest_label + " -> " + chartData.latest_label);
    }
    summary.textContent = parts.join(" · ") + ".";
  }

  function updateChartFromLiveEntry(root, chartData, chart, entry) {
    if (String(entry.definition_id || "") !== String(chartData.definition_id || "")) {
      return;
    }

    function reload() {
      var url = chartReloadUrl(root, chartData, chartData.graph_type);
      var shell = getWidgetShell(root);
      if (url && shell && window.htmx) {
        window.htmx.ajax("GET", url, { target: shell, swap: "outerHTML" });
      }
    }

    if (
      chartData.graph_type === "weekly_bars"
      || chartData.graph_type === "hourly_bars"
      || chartData.graph_type === "weekday_bars"
      || chartData.graph_type === "daily_average"
      || chartData.graph_type === "daily_max"
      || chartData.graph_type === "rolling_average"
    ) {
      reload();
      return;
    }

    if (chartData.graph_type === "monthly_bars") {
      var month = new Date(entry.created_at || "");
      var monthLabel = Number.isNaN(month.getTime())
        ? ""
        : month.toLocaleDateString(undefined, { month: "short", year: "numeric" });
      if (!monthLabel) {
        return;
      }
      var monthIndex = chart.data.labels.indexOf(monthLabel);
      if (monthIndex >= 0) {
        chart.data.datasets[0].data[monthIndex] = Number(chart.data.datasets[0].data[monthIndex] || 0) + Number(entry.value || 0);
      } else {
        chart.data.labels.push(monthLabel);
        chart.data.datasets[0].data.push(Number(entry.value || 0));
        chartData.labels = chart.data.labels.slice();
      }
    } else if (chartData.graph_type === "daily_bars") {
      var day = new Date(entry.created_at || "");
      var dayLabel = Number.isNaN(day.getTime())
        ? ""
        : day.toLocaleDateString(undefined, { month: "short", day: "numeric" });
      if (!dayLabel) {
        return;
      }
      var dayIndex = chart.data.labels.indexOf(dayLabel);
      if (dayIndex >= 0) {
        chart.data.datasets[0].data[dayIndex] = Number(chart.data.datasets[0].data[dayIndex] || 0) + Number(entry.value || 0);
      } else {
        chart.data.labels.push(dayLabel);
        chart.data.datasets[0].data.push(Number(entry.value || 0));
        chartData.labels = chart.data.labels.slice();
      }
    } else if (chartData.graph_type === "cumulative") {
      chart.data.labels.push(entry.created_at || "");
      var previous = Number(chart.data.datasets[0].data[chart.data.datasets[0].data.length - 1] || 0);
      chart.data.datasets[0].data.push(previous + Number(entry.value || 0));
      chartData.labels = chart.data.labels.slice();
    } else {
      chart.data.labels.push(entry.created_at || "");
      chart.data.datasets[0].data.push(Number(entry.value || 0));
      chartData.labels = chart.data.labels.slice();
    }

    chartData.values = chart.data.datasets[0].data.slice();
    chart.update();
    updateChartSummary(root, chartData, chart);
  }

  function bindChartWidget(root) {
    if (!root || root.dataset.gatherChartBound === "1") {
      return;
    }
    var chartData = readChartPayload(root);
    var canvas = root.querySelector("[data-gather-chart-canvas]");
    if (!canvas || !window.Chart || !chartData) {
      return;
    }
    root.dataset.gatherChartBound = "1";

    var panel = root.closest(".gia-widget-panel");
    if (panel && chartData.title) {
      var titleEl = panel.querySelector(".gia-widget-title");
      if (titleEl) {
        titleEl.textContent = chartData.title;
      }
    }

    var definitionSelect = root.querySelector("[data-gather-chart-definition]");
    var typeSelect = root.querySelector("[data-gather-chart-type]");
    var rangeSelect = root.querySelector("[data-gather-chart-range]");
    var fieldSelect = root.querySelector("[data-gather-chart-field]");
    var loadMoreButton = root.querySelector("[data-gather-chart-load-more]");
    var css = window.getComputedStyle(document.documentElement);
    var axisText = (css.getPropertyValue("--gia-text-soft") || "").trim() || "#748399";
    var axisTextStrong = (css.getPropertyValue("--gia-text") || "").trim() || "#0f172a";
    var axisGrid = (css.getPropertyValue("--gia-border") || "").trim() || "rgba(15, 23, 42, 0.12)";
    var axisBorder = (css.getPropertyValue("--gia-border-strong") || "").trim() || "rgba(15, 23, 42, 0.2)";

    var chart = new window.Chart(canvas.getContext("2d"), {
      type: chartData.chart_kind === "bar" ? "bar" : "line",
      data: {
        labels: chartData.labels || [],
        datasets: [{
          label: chartData.title || "Gather",
          data: chartData.values || [],
          borderColor: "rgb(27, 99, 214)",
          backgroundColor: chartData.chart_kind === "bar"
            ? "rgba(27, 99, 214, 0.24)"
            : "rgba(27, 99, 214, 0.12)",
          tension: 0.28,
          pointRadius: chartData.chart_kind === "bar" ? 0 : 2,
          fill: !!chartData.fill,
        }]
      },
      options: {
        animation: false,
        responsive: true,
        maintainAspectRatio: false,
        layout: {
          padding: {
            bottom: 30,
            left: 8,
            right: 10
          }
        },
        plugins: {
          legend: { display: false }
        },
        scales: {
          x: {
            grid: {
              color: chartData.chart_kind === "bar" ? axisGrid : "transparent",
              borderColor: axisBorder,
              drawTicks: false
            },
            ticks: {
              autoSkip: true,
              maxTicksLimit: 8,
              color: axisTextStrong,
              padding: 14,
              font: {
                size: 13,
                weight: "500"
              },
              maxRotation: 0,
              minRotation: 0,
              callback: function (value, index) {
                var raw = (chartData.labels || [])[index] || "";
                return formatTimeLabel(raw, chartData);
              }
            }
          },
          y: {
            beginAtZero: chartData.chart_kind === "bar",
            grid: {
              color: axisGrid,
              borderColor: axisBorder,
              drawTicks: false
            },
            ticks: {
              color: axisText,
              padding: 6,
              font: {
                size: 11,
                weight: "500"
              }
            }
          }
        }
      }
    });
    root._gatherChart = chart;
    function refreshAfterLayout() {
      if (!root.isConnected || root._gatherChart !== chart) {
        return;
      }
      chart.resize();
      chart.update("none");
      updateChartSummary(root, chartData, chart);
    }
    window.requestAnimationFrame(function () {
      window.requestAnimationFrame(refreshAfterLayout);
    });
    updateChartSummary(root, chartData, chart);

    function reload(kind) {
      var url = chartReloadUrl(root, chartData, kind);
      if (!url || !window.htmx) {
        return;
      }
      var control = root.closest(".gia-widget-control");
      if (!control) {
        return;
      }
      setChartLoading(root, true);
      bindLoadingReset(control, root);
      finalizeRequest(
        window.htmx.ajax("GET", url + "&fragment=1", { target: control, swap: "innerHTML" }),
        root
      );
    }

    if (definitionSelect) {
      definitionSelect.addEventListener("change", function () {
        reload(typeSelect ? typeSelect.value : chartData.graph_type || "line");
      });
    }
    if (typeSelect) {
      typeSelect.addEventListener("change", function () {
        reload(typeSelect.value || "line");
      });
    }
    if (rangeSelect) {
      rangeSelect.addEventListener("change", function () {
        reload(typeSelect ? typeSelect.value : chartData.graph_type || "line");
      });
    }
    if (fieldSelect) {
      fieldSelect.addEventListener("change", function () {
        reload(typeSelect ? typeSelect.value : chartData.graph_type || "line");
      });
    }
    if (loadMoreButton) {
      loadMoreButton.addEventListener("click", function () {
        var control = root.closest(".gia-widget-control");
        var url = loadMoreButton.getAttribute("data-load-more-url") || "";
        if (!control || !url || !window.htmx) {
          return;
        }
        setChartLoading(root, true);
        bindLoadingReset(control, root);
        var body = chartRequestBody(root, chartData, typeSelect ? typeSelect.value : chartData.graph_type || "line");
        finalizeRequest(
          window.htmx.ajax("POST", url, {
            target: control,
            swap: "innerHTML",
            values: Object.fromEntries(body.entries()),
            headers: {
              "X-CSRFToken": getCsrfToken(),
            },
          }),
          root
        );
      });
    }

    root._gatherLiveHandler = function (event) {
      updateChartFromLiveEntry(root, chartData, chart, (event && event.detail) || {});
    };
    document.addEventListener("gather-live-entry", root._gatherLiveHandler);
  }

  function bindLauncherWidget(root) {
    if (!root || root.dataset.gatherGraphsLauncherBound === "1") {
      return;
    }
    root.dataset.gatherGraphsLauncherBound = "1";
    var definitionSelect = root.querySelector("[data-gather-graphs-definition]");
    var rangeSelect = root.querySelector("[data-gather-graphs-range]");
    var endpoint = root.getAttribute("data-gather-chart-endpoint") || "/gather/graphs/widget/chart/";

    function getChartUrl(kind) {
      var definition = definitionSelect ? definitionSelect.value : "";
      var rangeKey = rangeSelect ? rangeSelect.value : "90d";
      if (!definition) {
        return "";
      }
      return endpoint
        + "?definition="
        + encodeURIComponent(definition)
        + "&chart=" + encodeURIComponent(kind)
        + "&range=" + encodeURIComponent(rangeKey);
    }

    function withSpawnFlag(url) {
      if (!url) {
        return "";
      }
      var separator = url.indexOf("?") === -1 ? "?" : "&";
      return url + separator + "spawn=1";
    }

    root.addEventListener("click", function (event) {
      var spawnButton = event.target.closest(".js-widget-spawn-trigger[data-widget-url]");
      if (spawnButton && !spawnButton.hasAttribute("data-gather-chart-kind")) {
        var target = document.getElementById("widgets-here");
        var widgetUrl = String(spawnButton.getAttribute("data-widget-url") || spawnButton.getAttribute("hx-get") || "").trim();
        if (!widgetUrl || !target || !window.htmx) {
          return;
        }
        event.preventDefault();
        event.stopPropagation();
        window.htmx.ajax("GET", withSpawnFlag(widgetUrl), { target: target, swap: "beforeend" });
        return;
      }

      var button = event.target.closest("[data-gather-chart-kind]");
      if (!button) {
        return;
      }
      var url = getChartUrl(button.getAttribute("data-gather-chart-kind") || "line");
      if (!url || !window.htmx) {
        return;
      }
      var target = document.getElementById("widgets-here");
      if (!target) {
        return;
      }
      event.stopPropagation();
      window.htmx.ajax("GET", url, { target: target, swap: "beforeend" });
    });

    function syncLauncherButtons() {
      root.querySelectorAll("[data-gather-chart-kind]").forEach(function (button) {
        var url = getChartUrl(button.getAttribute("data-gather-chart-kind") || "line");
        if (url) {
          button.setAttribute("data-widget-url", url);
          button.setAttribute("hx-get", url);
        } else {
          button.removeAttribute("data-widget-url");
          button.removeAttribute("hx-get");
        }
      });
      if (window.giaEnableWidgetSpawnButtons) {
        window.giaEnableWidgetSpawnButtons(root);
      }
    }

    if (definitionSelect) {
      definitionSelect.addEventListener("change", syncLauncherButtons);
    }
    if (rangeSelect) {
      rangeSelect.addEventListener("change", syncLauncherButtons);
    }
    syncLauncherButtons();
  }

  function bindSetupWidget(root) {
    if (!root || root.dataset.gatherGraphsSetupBound === "1") {
      return;
    }
    root.dataset.gatherGraphsSetupBound = "1";

    function withSpawnFlag(url) {
      if (!url) {
        return "";
      }
      var separator = url.indexOf("?") === -1 ? "?" : "&";
      return url + separator + "spawn=1";
    }

    root.addEventListener("click", function (event) {
      var button = event.target.closest(".js-widget-spawn-trigger[data-widget-url]");
      var target = document.getElementById("widgets-here");
      var widgetUrl = String(button && (button.getAttribute("data-widget-url") || button.getAttribute("hx-get") || "") || "").trim();
      if (!button || !widgetUrl || !target || !window.htmx) {
        return;
      }
      event.preventDefault();
      event.stopPropagation();
      window.htmx.ajax("GET", withSpawnFlag(widgetUrl), { target: target, swap: "beforeend" });
    });
  }

  function scan(scope) {
    var root = scope && scope.querySelectorAll ? scope : document;
    root.querySelectorAll("[data-gather-chart-widget]").forEach(bindChartWidget);
    root.querySelectorAll("[data-gather-graphs-launcher]").forEach(bindLauncherWidget);
    root.querySelectorAll("[data-gather-graphs-setup]").forEach(bindSetupWidget);
    if (root.matches && root.matches("[data-gather-chart-widget]")) {
      bindChartWidget(root);
    }
    if (root.matches && root.matches("[data-gather-graphs-launcher]")) {
      bindLauncherWidget(root);
    }
    if (root.matches && root.matches("[data-gather-graphs-setup]")) {
      bindSetupWidget(root);
    }
  }

  document.addEventListener("DOMContentLoaded", function () {
    scan(document);
  });

  document.addEventListener("gia:widget-ready", function (event) {
    scan((event && event.detail && event.detail.root) || document);
  });

  document.addEventListener("htmx:afterSwap", function (event) {
    var target = event && event.detail ? event.detail.target : null;
    if (!target || !target.querySelector) {
      return;
    }
    // Only bind chart widgets that are NOT inside a pending widget shell.
    // Widgets inside .js-gia-widget-shell are about to be cloned by processWidgetShell;
    // binding them now would set gatherChartBound on the original, which gets copied
    // to the clone and prevents bindChartWidget from running after gia:widget-ready.
    target.querySelectorAll("[data-gather-chart-widget]").forEach(function (el) {
      if (!el.closest(".js-gia-widget-shell")) {
        bindChartWidget(el);
      }
    });
  });

  document.addEventListener("htmx:beforeSwap", function (event) {
    var target = event && event.detail ? event.detail.target : null;
    var outgoing = target && target.querySelector ? target.querySelector("[data-gather-chart-widget]") : null;
    if (!outgoing) {
      return;
    }
    if (outgoing._gatherLiveHandler) {
      document.removeEventListener("gather-live-entry", outgoing._gatherLiveHandler);
      delete outgoing._gatherLiveHandler;
    }
    if (outgoing._gatherChart) {
      outgoing._gatherChart.destroy();
      delete outgoing._gatherChart;
    }
  });
})();
