/* Flash toasts: one shared implementation for server-rendered Django
   messages (partials/messages.html) and client-side notices via
   window.showToast(message, level). Durations live here only; keep the
   CSS transition in app.css (.toast) in sync with FADE_MS. */
(function () {
  "use strict";

  var DURATIONS = { success: 2500, info: 2500, warning: 4000, error: 6000 };
  var FADE_MS = 200;
  var MAX_VISIBLE = 3;
  var ICONS = { success: "✓", info: "i", warning: "!", error: "!" };
  var LABELS = { success: "Success: ", info: "", warning: "Warning: ", error: "Error: " };

  var reduced = !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  var recent = {}; // dedupe identical notices within the same second

  function normLevel(level) {
    level = String(level || "info").toLowerCase();
    if (level === "debug") return "info";
    if (level === "warn") return "warning";
    if (level === "err" || level === "danger") return "error";
    return DURATIONS.hasOwnProperty(level) ? level : "info";
  }

  function root() {
    var el = document.getElementById("toast-root");
    if (!el) {
      el = document.createElement("div");
      el.id = "toast-root";
      el.className = "toast-root";
      el.setAttribute("role", "status");
      el.setAttribute("aria-live", "polite");
      document.body.appendChild(el);
    }
    return el;
  }

  function visibleToasts() {
    return Array.prototype.filter.call(
      root().querySelectorAll(".toast"),
      function (el) { return !el.classList.contains("is-leaving"); }
    );
  }

  function state(el) {
    if (!el._toastState) el._toastState = { timer: null, started: 0, remaining: 0, level: "info" };
    return el._toastState;
  }

  function dismiss(el, instant) {
    if (!el || !el.parentNode || el.dataset.dismissed === "true") return;
    el.dataset.dismissed = "true";
    var st = state(el);
    if (st.timer) window.clearTimeout(st.timer);
    if (instant || reduced || !el.classList.contains("toast")) {
      el.remove();
      return;
    }
    el.classList.add("is-leaving");
    window.setTimeout(function () { el.remove(); }, FADE_MS + 30);
  }

  function arm(el) {
    var st = state(el);
    if (!isFinite(st.remaining)) return; // persistent toasts (announcements)
    if (st.timer) window.clearTimeout(st.timer);
    st.started = Date.now();
    st.timer = window.setTimeout(function () { dismiss(el); }, st.remaining);
  }

  function pause(el) {
    var st = state(el);
    if (!st.timer) return;
    window.clearTimeout(st.timer);
    st.timer = null;
    st.remaining = Math.max(0, st.remaining - (Date.now() - st.started));
  }

  function wire(el, level) {
    var st = state(el);
    st.level = level;
    // Announcement toasts stay until dismissed by the user; dismissing a
    // dismissible one also records the dismissal on the server.
    st.remaining = el.classList.contains("toast--announcement") ? Infinity : DURATIONS[level];
    el.addEventListener("mouseenter", function () { pause(el); });
    el.addEventListener("mouseleave", function () { arm(el); });
    el.addEventListener("focusin", function () { pause(el); });
    el.addEventListener("focusout", function () { arm(el); });
    var close = el.querySelector(".toast__close");
    var dismissForm = el.querySelector("[data-announcement-dismiss-form]");
    if (dismissForm && el.dataset.dismissUrl) {
      dismissForm.addEventListener("submit", function (event) {
        event.preventDefault();
        fetch(dismissForm.action, {
          method: "POST",
          body: new FormData(dismissForm),
          credentials: "same-origin",
          headers: { "X-Requested-With": "XMLHttpRequest", "Accept": "application/json" }
        }).then(function (response) {
          if (response.ok) dismiss(el);
        }).catch(function () { /* keep the toast; the form still works without JS fetch */ });
      });
    } else if (close) {
      close.addEventListener("click", function () { dismiss(el); });
    }
    arm(el);
  }

  function build(message, level) {
    var el = document.createElement("div");
    el.className = "toast toast--" + level;
    if (level === "error") el.setAttribute("role", "alert");
    var icon = document.createElement("span");
    icon.className = "toast__icon";
    icon.setAttribute("aria-hidden", "true");
    icon.textContent = ICONS[level];
    var text = document.createElement("span");
    text.className = "toast__text";
    if (LABELS[level]) {
      var sr = document.createElement("span");
      sr.className = "sr-only";
      sr.textContent = LABELS[level];
      text.appendChild(sr);
    }
    text.appendChild(document.createTextNode(message));
    var close = document.createElement("button");
    close.type = "button";
    close.className = "toast__close";
    close.setAttribute("aria-label", "Dismiss message");
    close.innerHTML = "&times;";
    el.appendChild(icon);
    el.appendChild(text);
    el.appendChild(close);
    return el;
  }

  function showToast(message, level) {
    level = normLevel(level);
    message = String(message == null ? "" : message).trim();
    if (!message) return;
    var now = Date.now();
    var key = level + "|" + message;
    if (recent[key] && now - recent[key] < 1000) return;
    recent[key] = now;
    if (Object.keys(recent).length > 50) {
      Object.keys(recent).forEach(function (k) { if (now - recent[k] >= 1000) delete recent[k]; });
    }
    var host = root();
    var visible = visibleToasts();
    while (visible.length >= MAX_VISIBLE) {
      dismiss(visible.shift(), true);
    }
    var el = build(message, level);
    host.appendChild(el);
    wire(el, level);
  }

  window.showToast = showToast;

  // Server-rendered toasts: dedupe identical ones, keep the newest three,
  // then arm their timers.
  function init() {
    var host = document.getElementById("toast-root");
    if (!host) return;
    var seen = {};
    Array.prototype.slice.call(host.querySelectorAll(".toast")).forEach(function (el) {
      var level = "info";
      ["success", "info", "warning", "error"].forEach(function (name) {
        if (el.classList.contains("toast--" + name)) level = name;
      });
      var textEl = el.querySelector(".toast__text");
      var key = level + "|" + (textEl ? textEl.textContent.trim() : "");
      if (seen[key]) {
        el.remove();
        return;
      }
      seen[key] = true;
      wire(el, level);
    });
    var visible = visibleToasts();
    while (visible.length > MAX_VISIBLE) {
      dismiss(visible.shift(), true);
    }
  }

  // Restored from the back/forward cache: flashes were already consumed,
  // so clear any survivors instead of showing them again.
  window.addEventListener("pageshow", function (event) {
    if (!event.persisted) return;
    document.querySelectorAll(".toast").forEach(function (el) { dismiss(el, true); });
  });

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
