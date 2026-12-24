(function () {
  const MAX_RECONNECT_ATTEMPTS = 8;
  document.documentElement.dataset.realtimeConnected = "false";
  const SUPPORTED_TYPES = new Set([
    "assess.changed",
    "scheduler.changed",
    "collectors.changed",
    "task.changed",
    "report.item.changed",
    "product.rendered",
    "story.bot.finished",
    "osint_source.preview.finished",
    "notification.broadcast",
    "chat.turn.updated",
  ]);

  let eventSource;
  let opened = false;
  let disconnected = false;
  let reconnectAllowed = true;
  let reconnectAttempt = 0;
  let suppressNextResync = false;
  let reconnectTimer;
  let resyncTimer;
  let outageTimer;
  let outageNotified = false;

  const PAGE_TARGETS = {
    "assess.changed": "#assess",
    "report.item.changed": "#report",
    "product.rendered": "#publish, #product",
  };

  function scheduleResync(reason) {
    self.clearTimeout(resyncTimer);
    resyncTimer = self.setTimeout(() => {
      document.dispatchEvent(
        new CustomEvent("realtime:resync", { detail: { reason } }),
      );
    }, 300);
  }

  function handleMessage(message) {
    let payload;
    try {
      payload = JSON.parse(message.data);
    } catch {
      return;
    }

    if (typeof payload?.connect?.client === "string") {
      const shouldResync = opened && disconnected && !suppressNextResync;
      document.documentElement.dataset.realtimeConnected = "true";
      self.clearTimeout(outageTimer);
      outageTimer = undefined;
      outageNotified = false;
      reconnectAttempt = 0;
      suppressNextResync = false;
      hideStatusNotification();
      if (shouldResync) {
        scheduleResync("reconnected");
      } else {
        document.dispatchEvent(new CustomEvent("realtime:connected"));
      }
      opened = true;
      disconnected = false;
      return;
    }

    const disconnectCode = payload?.disconnect?.code;
    if (
      Number.isInteger(disconnectCode) && disconnectCode >= 4500 &&
      disconnectCode < 5000
    ) {
      close(true);
      return;
    }
    if (Number.isInteger(disconnectCode)) {
      document.documentElement.dataset.realtimeConnected = "false";
      suppressNextResync = true;
      return;
    }

    const event = payload?.pub?.data;
    if (!event) {
      return;
    }
    if (event.v !== 1 || typeof event.type !== "string") {
      scheduleResync("unsupported-event");
      return;
    }
    if (!SUPPORTED_TYPES.has(event.type)) {
      console.warn("Ignoring unknown realtime event type", event.type);
      return;
    }

    document.dispatchEvent(
      new CustomEvent(`realtime:${event.type}`, { detail: event }),
    );
    if (event.type === "chat.turn.updated") {
      self.taranisChat?.update(event);
    } else if (event.type === "notification.broadcast") {
      showBroadcastNotification(
        event.data?.message,
        event.data?.persistent === true,
      );
    } else {
      showDataNotification(event.type);
    }
  }

  function hideStatusNotification() {
    document.getElementById("realtime-status-notification")?.classList.add(
      "hidden",
    );
  }

  function showStatusNotification() {
    outageTimer = undefined;
    outageNotified = true;
    document.getElementById("realtime-status-notification")?.classList.remove(
      "hidden",
    );
    self.taranisNotifications?.add({
      message: document.querySelector(
        "#realtime-status-notification .alert span",
      )?.textContent,
      level: "warning",
    });
  }

  function scheduleOutageNotification() {
    if (outageTimer || outageNotified) {
      return;
    }
    outageTimer = self.setTimeout(showStatusNotification, 15000);
  }

  function hideDataNotification() {
    document.getElementById("realtime-data-notification")?.classList.add(
      "hidden",
    );
  }

  function showDataNotification(eventType) {
    const target = PAGE_TARGETS[eventType];
    const notice = document.getElementById("realtime-data-notification");
    const targetElement = target && document.querySelector(target);
    if (!notice || !targetElement) {
      return;
    }

    const assessEvent = eventType === "assess.changed";
    notice.dataset.refreshTarget = `#${targetElement.id}`;
    notice.querySelector("[data-realtime-data-message]").textContent =
      assessEvent
        ? notice.dataset.assessMessage
        : notice.dataset.defaultMessage;
    const refresh = notice.querySelector("[data-realtime-refresh]");
    refresh.textContent = assessEvent
      ? notice.dataset.assessAction
      : notice.dataset.defaultAction;
    refresh.href = `${self.location.pathname}${self.location.search}`;
    notice.classList.remove("hidden");
    self.taranisNotifications?.add({
      message: notice.querySelector("[data-realtime-data-message]")
        ?.textContent,
      level: "info",
    });
  }

  function showBroadcastNotification(message, persistent) {
    if (typeof message !== "string" || !message.trim()) {
      return;
    }
    const container = document.getElementById(
      "realtime-broadcast-notifications",
    );
    const template = document.getElementById(
      "realtime-broadcast-notification-template",
    );
    const notification = template?.content.firstElementChild?.cloneNode(true);
    if (!container || !(notification instanceof Element)) {
      return;
    }
    notification.querySelector("[data-realtime-broadcast-message]")
      .textContent = message;
    container.append(notification);
    if (!persistent) {
      self.setTimeout(() => notification.remove(), 10000);
    }
    self.taranisNotifications?.add({ message, level: "info" });
  }

  function scheduleReconnect() {
    self.clearTimeout(reconnectTimer);
    if (reconnectAttempt >= MAX_RECONNECT_ATTEMPTS) {
      return;
    }
    const delay = Math.min(1000 * 2 ** reconnectAttempt, 60000);
    reconnectAttempt += 1;
    reconnectTimer = self.setTimeout(connect, delay + Math.random() * 1000);
  }

  function close(permanent = false) {
    document.documentElement.dataset.realtimeConnected = "false";
    reconnectAllowed = permanent ? false : reconnectAllowed;
    self.clearTimeout(reconnectTimer);
    self.clearTimeout(resyncTimer);
    self.clearTimeout(outageTimer);
    outageTimer = undefined;
    outageNotified = false;
    reconnectAttempt = 0;
    suppressNextResync = false;
    hideStatusNotification();
    disconnected = opened;
    eventSource?.close();
    eventSource = undefined;
  }

  function connect() {
    if (
      document.body.dataset.realtimeEnabled !== "true" ||
      !reconnectAllowed ||
      eventSource ||
      typeof EventSource === "undefined"
    ) {
      return;
    }

    eventSource = new EventSource(document.body.dataset.realtimeUrl);
    eventSource.addEventListener("message", handleMessage);
    eventSource.addEventListener("error", () => {
      document.documentElement.dataset.realtimeConnected = "false";
      if (!reconnectAllowed) {
        return;
      }
      disconnected = true;
      eventSource?.close();
      eventSource = undefined;
      scheduleOutageNotification();
      scheduleReconnect();
    });
  }

  document.addEventListener("click", (event) => {
    if (
      event.target instanceof Element &&
      event.target.closest("[data-realtime-close-on-logout]")
    ) {
      close(true);
      return;
    }
    if (
      event.target instanceof Element &&
      event.target.closest("[data-realtime-dismiss-status]")
    ) {
      hideStatusNotification();
      return;
    }
    if (
      event.target instanceof Element &&
      event.target.closest("[data-realtime-dismiss-data]")
    ) {
      hideDataNotification();
      return;
    }
    if (
      event.target instanceof Element &&
      event.target.closest("[data-realtime-dismiss-broadcast]")
    ) {
      event.target.closest("[data-realtime-broadcast-notification]")?.remove();
      return;
    }
    const refresh = event.target instanceof Element &&
      event.target.closest("[data-realtime-refresh]");
    const notice = document.getElementById("realtime-data-notification");
    // A native navigation lets an open Report editor guard its unsaved draft.
    if (refresh && document.getElementById("report_form")) return;
    if (refresh && notice?.dataset.refreshTarget && self.htmx?.ajax) {
      event.preventDefault();
      Promise.resolve(
        self.htmx.ajax("GET", refresh.href, {
          target: notice.dataset.refreshTarget,
          select: notice.dataset.refreshTarget,
          swap: "outerHTML",
        }),
      ).then(hideDataNotification).catch(() => {});
    }
  });

  document.addEventListener("realtime:resync", () => {
    const eventType = Object.entries(PAGE_TARGETS).find(([, selector]) =>
      document.querySelector(selector)
    )?.[0];
    if (eventType) {
      showDataNotification(eventType);
    }
  });
  self.addEventListener("pagehide", () => close());
  self.addEventListener("pageshow", connect);

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", connect, { once: true });
  } else {
    connect();
  }
})();
