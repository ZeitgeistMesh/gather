(function () {
  if (window.GIAComposePanelTyping) {
    return;
  }

  const createController = function (config) {
    const textarea = config.textarea;
    const csrfToken = config.csrfToken;
    const queryParams = config.queryParams;
    const panel = config.panel;

    const typingEventUrl = String(panel.dataset.typingEventUrl || "").trim();
    if (!typingEventUrl) {
      return { init: function () {}, onMessageSent: function () {}, resetForContextSwitch: function () {} };
    }

    let typingTimer = null;
    let isTyping = false;
    let revision = 0;

    const STOP_DELAY_MS = 4000;

    const postTypingEvent = function (eventType, reason) {
      const params = queryParams({
        event_type: eventType,
        revision: String(revision),
      });
      if (reason) {
        params.set("reason", reason);
      }
      fetch(typingEventUrl, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "X-CSRFToken": csrfToken,
          "Content-Type": "application/x-www-form-urlencoded",
        },
        body: params.toString(),
      }).catch(function () {
        // Typing events are best-effort; ignore failures.
      });
    };

    const clearTimer = function () {
      if (typingTimer !== null) {
        clearTimeout(typingTimer);
        typingTimer = null;
      }
    };

    const onTypingTimeout = function () {
      typingTimer = null;
      if (!isTyping) {
        return;
      }
      isTyping = false;
      postTypingEvent("typing_stopped", "timeout");
    };

    const onInput = function () {
      if (textarea.value.length === 0) {
        // Textarea cleared — treat as stopped without sending.
        if (isTyping) {
          clearTimer();
          isTyping = false;
          postTypingEvent("typing_stopped", "cleared");
        }
        return;
      }
      if (!isTyping) {
        isTyping = true;
        revision += 1;
        postTypingEvent("typing_started", "");
      }
      clearTimer();
      typingTimer = setTimeout(onTypingTimeout, STOP_DELAY_MS);
    };

    const onMessageSent = function () {
      clearTimer();
      if (isTyping) {
        isTyping = false;
        postTypingEvent("typing_stopped", "message_sent");
      }
      revision = 0;
    };

    const resetForContextSwitch = function () {
      clearTimer();
      if (isTyping) {
        isTyping = false;
        postTypingEvent("typing_stopped", "context_switch");
      }
      revision = 0;
    };

    const onPageUnload = function () {
      if (!isTyping) {
        return;
      }
      isTyping = false;
      // Use sendBeacon so the POST survives page unload.
      const params = queryParams({
        event_type: "typing_stopped",
        revision: String(revision),
      });
      params.set("reason", "page_unload");
      navigator.sendBeacon(typingEventUrl, params.toString());
    };

    const init = function () {
      // Fire conversation_opened so the operator-presence state machine (J/K/L)
      // can compute offline-duration gaps between consecutive opens.
      postTypingEvent("conversation_opened", "");
      textarea.addEventListener("input", onInput);
      window.addEventListener("beforeunload", onPageUnload);
    };

    return {
      init: init,
      onMessageSent: onMessageSent,
      resetForContextSwitch: resetForContextSwitch,
    };
  };

  window.GIAComposePanelTyping = {
    createController: createController,
  };
})();
