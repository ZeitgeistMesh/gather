(function () {
  function setStatus(root, text, className) {
    var status = root && root.querySelector("[data-gather-live-status]");
    if (!status) {
      return;
    }
    status.textContent = text;
    status.className = className;
  }

  function appendEntries(root, entries) {
    var rows = root && root.querySelector("[data-gather-live-rows]");
    if (!rows) {
      return;
    }
    entries.forEach(function (entry) {
      var existingEmpty = rows.querySelector("td[colspan='3']");
      if (existingEmpty) {
        existingEmpty.closest("tr").remove();
      }
      var tr = document.createElement("tr");
      tr.innerHTML = "<td></td><td></td><td></td>";
      tr.children[0].textContent = entry.definition_name || "";
      tr.children[1].textContent = String(entry.value ?? "");
      tr.children[2].textContent = entry.created_at_display || entry.created_at || "";
      rows.prepend(tr);
      document.dispatchEvent(new CustomEvent("gather-live-entry", { detail: entry }));
    });
  }

  function connectGatherLiveViewer(root) {
    if (!root || root.dataset.gatherLiveInitialized === "1") {
      return;
    }
    var token = root.getAttribute("data-gather-live-token") || "";
    var rows = root.querySelector("[data-gather-live-rows]");
    if (!token || !rows || !window.WebSocket) {
      setStatus(root, "Offline", "tag is-light");
      return;
    }

    root.dataset.gatherLiveInitialized = "1";
    root._gatherReconnectTimer = null;

    function clearReconnectTimer() {
      if (root._gatherReconnectTimer) {
        window.clearTimeout(root._gatherReconnectTimer);
        root._gatherReconnectTimer = null;
      }
    }

    function closeSocket() {
      clearReconnectTimer();
      if (root._gatherSocket) {
        try {
          root._gatherSocket.close();
        } catch (_error) {
          // Ignore close errors during teardown.
        }
        delete root._gatherSocket;
      }
    }

    function scheduleReconnect(delayMs) {
      clearReconnectTimer();
      root._gatherReconnectTimer = window.setTimeout(function () {
        root._gatherReconnectTimer = null;
        openSocket();
      }, delayMs);
    }

    function openSocket() {
      if (!root.isConnected) {
        return;
      }
      if (document.visibilityState === "hidden") {
        setStatus(root, "Paused", "tag is-light");
        return;
      }
      if (root._gatherSocket && root._gatherSocket.readyState <= 1) {
        return;
      }

      setStatus(root, "Connecting…", "tag is-light");
      var scheme = window.location.protocol === "https:" ? "wss://" : "ws://";
      var socket = new window.WebSocket(
        scheme + window.location.host + "/ws/gather/graphs/?token=" + encodeURIComponent(token)
      );
      root._gatherSocket = socket;

      socket.addEventListener("open", function () {
        if (root._gatherSocket !== socket) {
          return;
        }
        setStatus(root, "Live", "tag is-success is-light");
      });

      socket.addEventListener("message", function (event) {
        if (root._gatherSocket !== socket) {
          return;
        }
        var payload = {};
        try {
          payload = JSON.parse(event.data || "{}");
        } catch (_error) {
          return;
        }
        var entries = Array.isArray(payload.entries) ? payload.entries : [];
        if (entries.length) {
          setStatus(root, "Live", "tag is-success is-light");
          appendEntries(root, entries);
        }
      });

      socket.addEventListener("error", function () {
        if (root._gatherSocket !== socket) {
          return;
        }
        setStatus(root, "Unavailable", "tag is-warning is-light");
      });

      socket.addEventListener("close", function () {
        if (root._gatherSocket === socket) {
          delete root._gatherSocket;
        }
        if (!root.isConnected) {
          return;
        }
        if (document.visibilityState === "hidden") {
          setStatus(root, "Paused", "tag is-light");
          return;
        }
        setStatus(root, "Disconnected", "tag is-light");
        scheduleReconnect(2500);
      });
    }

    function handleVisibilityChange() {
      if (!root.isConnected) {
        return;
      }
      if (document.visibilityState === "hidden") {
        setStatus(root, "Paused", "tag is-light");
        closeSocket();
        return;
      }
      openSocket();
    }

    document.addEventListener("visibilitychange", handleVisibilityChange);
    root._gatherVisibilityHandler = handleVisibilityChange;
    openSocket();
  }

  function scan(scope) {
    var root = scope && scope.querySelectorAll ? scope : document;
    root.querySelectorAll("[data-gather-live-viewer]").forEach(connectGatherLiveViewer);
    if (root.matches && root.matches("[data-gather-live-viewer]")) {
      connectGatherLiveViewer(root);
    }
  }

  document.addEventListener("DOMContentLoaded", function () {
    scan(document);
  });

  document.addEventListener("gia:widget-ready", function (event) {
    scan((event && event.detail && event.detail.root) || document);
  });

  window.addEventListener("beforeunload", function () {
    document.querySelectorAll("[data-gather-live-viewer]").forEach(function (root) {
      if (root._gatherSocket) {
        root._gatherSocket.close();
        delete root._gatherSocket;
      }
      if (root._gatherReconnectTimer) {
        window.clearTimeout(root._gatherReconnectTimer);
        root._gatherReconnectTimer = null;
      }
      if (root._gatherVisibilityHandler) {
        document.removeEventListener("visibilitychange", root._gatherVisibilityHandler);
        delete root._gatherVisibilityHandler;
      }
    });
  });
})();
