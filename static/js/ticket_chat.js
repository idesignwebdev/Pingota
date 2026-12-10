/* Live ticket conversation: polling, typing, presence, optimistic sends.
   Server-rendered thread first; this file only appends new messages.
   Message bodies are always inserted as text nodes (URLs are linkified
   into anchors created with DOM APIs), never as HTML. */
(function () {
  "use strict";

  var root = document.querySelector("[data-ticket-chat-root]");
  var configEl = document.getElementById("ticket-chat-config");
  if (!root || !configEl) return;

  var config;
  try {
    config = JSON.parse(configEl.textContent || "{}");
  } catch (err) {
    return;
  }

  var form = root.querySelector("[data-ticket-chat]");
  var textarea = root.querySelector("[data-composer]");
  var thread = root.querySelector("[data-thread]");
  var skeleton = root.querySelector("[data-skeleton]");
  var typingEl = root.querySelector("[data-typing]");
  var typingText = root.querySelector("[data-typing-text]");
  var presenceEl = root.querySelector("[data-presence]");
  var presenceText = root.querySelector("[data-presence-text]");
  var reconnectEl = root.querySelector("[data-reconnect]");
  var newPill = root.querySelector("[data-new-pill]");
  var details = root.querySelector("[data-ticket-details]");
  var counter = root.querySelector("[data-counter]");
  var sendButtons = form ? form.querySelectorAll("[data-send], [data-outcome-button]") : [];
  var primarySend = form ? form.querySelector("[data-send]") : null;
  if (!form || !textarea || !thread) return;

  var role = config.role || "tenant";
  var myAuthorType = role === "platform" ? "platform" : "tenant";
  var lastMessageId = config.last_message_id || "";
  var ticketStatus = config.status || "open";
  var reducedMotion = !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  var maxLength = parseInt(textarea.getAttribute("maxlength") || "5000", 10) || 5000;
  var draftKey = "ticket-draft:" + role + ":" + (config.ticket_id || "");
  var alertsKey = "ticket-alerts:" + role + ":" + (config.ticket_id || "");
  var originalTitle = document.title;
  var failures = 0;
  var pollTimer = null;
  var firstPollDone = false;
  var lastInteraction = Date.now();
  var lastTypingPing = 0;
  var audioCtx = null;
  var alertsEnabled = false;
  try {
    alertsEnabled = window.localStorage.getItem(alertsKey) === "on";
  } catch (err) { /* storage unavailable: alerts stay off */ }

  var alertsToggle = root.querySelector("[data-alerts-toggle]");
  if (alertsToggle) {
    alertsToggle.checked = alertsEnabled;
    alertsToggle.addEventListener("change", function () {
      alertsEnabled = alertsToggle.checked;
      try {
        window.localStorage.setItem(alertsKey, alertsEnabled ? "on" : "off");
      } catch (err) { /* ignore */ }
      if (alertsEnabled) {
        try {
          var Ctx = window.AudioContext || window.webkitAudioContext;
          if (Ctx && !audioCtx) audioCtx = new Ctx();
          if (audioCtx && audioCtx.state === "suspended") audioCtx.resume();
        } catch (err) { audioCtx = null; }
      } else {
        document.title = originalTitle;
      }
    });
  }

  // ---- Mobile: context lives in a collapsed Details section. --------------
  if (details && window.matchMedia && window.matchMedia("(max-width: 900px)").matches) {
    details.removeAttribute("open");
  }

  // ---- Phone-access switch submits its form (ISP side). -------------------
  var phoneToggle = root.querySelector("[data-phone-toggle]");
  if (phoneToggle) {
    phoneToggle.addEventListener("change", function () {
      var phoneForm = phoneToggle.closest("form");
      if (phoneForm && typeof phoneForm.requestSubmit === "function") phoneForm.requestSubmit();
    });
  }

  // ---- Helpers -------------------------------------------------------------
  var csrfToken = function () {
    var input = form.querySelector('input[name="csrfmiddlewaretoken"]');
    return input ? input.value : "";
  };

  var MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  var pad = function (n) { return (n < 10 ? "0" : "") + n; };

  var fullStamp = function (d) {
    return d.getDate() + " " + MONTHS[d.getMonth()] + " " + d.getFullYear() + ", " + pad(d.getHours()) + ":" + pad(d.getMinutes());
  };

  var relative = function (value) {
    var d = value instanceof Date ? value : new Date(value);
    if (isNaN(d.getTime())) return "";
    var seconds = Math.floor((Date.now() - d.getTime()) / 1000);
    if (seconds < 45) return "just now";
    var minutes = Math.floor(seconds / 60);
    if (minutes < 60) return minutes + " min ago";
    var hours = Math.floor(minutes / 60);
    if (hours < 24) return hours + (hours === 1 ? " hr ago" : " hrs ago");
    var days = Math.floor(hours / 24);
    if (days < 7) return days + (days === 1 ? " day ago" : " days ago");
    return d.getDate() + " " + MONTHS[d.getMonth()];
  };

  var dayKeyOf = function (d) {
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate());
  };

  var dayLabel = function (d) {
    var today = new Date();
    var yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1);
    if (dayKeyOf(d) === dayKeyOf(today)) return "Today";
    if (dayKeyOf(d) === dayKeyOf(yesterday)) return "Yesterday";
    return d.getDate() + " " + MONTHS[d.getMonth()];
  };

  var initialsOf = function (name) {
    var words = String(name || "").replace(/[._]+/g, " ").split(/\s+/).filter(Boolean);
    return words.slice(0, 2).map(function (w) { return w.charAt(0).toUpperCase(); }).join("") || "P";
  };

  var renderBody = function (el, text) {
    el.textContent = "";
    var pattern = /(https?:\/\/[^\s<>"']+|www\.[^\s<>"']+)/g;
    var last = 0;
    var match;
    var putText = function (chunk) {
      if (chunk) el.appendChild(document.createTextNode(chunk));
    };
    while ((match = pattern.exec(text)) !== null) {
      putText(text.slice(last, match.index));
      var url = match[0];
      var trailing = "";
      while (url && /[.,;:!?)\]]$/.test(url) && !/\)$/.test(url.slice(0, -1))) {
        trailing = url.slice(-1) + trailing;
        url = url.slice(0, -1);
      }
      if (url.indexOf("www.") === 0) url = "https://" + url;
      var link = document.createElement("a");
      link.href = url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = match[0].slice(0, match[0].length - trailing.length);
      el.appendChild(link);
      putText(trailing);
      last = match.index + match[0].length;
    }
    putText(text.slice(last));
  };

  // Linkify the server-rendered bodies the same way (text stays text).
  thread.querySelectorAll(".tchat-body").forEach(function (bodyEl) {
    renderBody(bodyEl, bodyEl.textContent || "");
  });

  var isNearBottom = function () {
    return thread.scrollHeight - thread.scrollTop - thread.clientHeight < 90;
  };

  var scrollToBottom = function () {
    thread.scrollTop = thread.scrollHeight;
    if (newPill) newPill.hidden = true;
  };

  thread.addEventListener("scroll", function () {
    if (isNearBottom() && newPill) newPill.hidden = true;
  }, { passive: true });

  if (newPill) {
    newPill.addEventListener("click", scrollToBottom);
  }

  // Group/day tracking, seeded from the server-rendered rows.
  var lastGroupKey = "";
  var lastDay = "";
  var lastRow = null;
  thread.querySelectorAll("[data-message-id]").forEach(function (row) {
    if (row.dataset.authorType && row.dataset.authorType !== "system") {
      lastGroupKey = [row.dataset.authorType, row.dataset.authorId || "", row.dataset.isInternal || "", row.dataset.authorName || ""].join("|");
      lastRow = row;
    }
    if (row.dataset.day) lastDay = row.dataset.day;
  });
  var dayDivs = thread.querySelectorAll("[data-day]");
  if (dayDivs.length) {
    var lastDayDiv = dayDivs[dayDivs.length - 1];
    if (lastDayDiv.classList.contains("tchat-day")) lastDay = lastDayDiv.dataset.day;
  }

  var insertRow = function (node) {
    var empty = thread.querySelector("[data-empty-state]");
    if (empty) empty.remove();
    if (typingEl && typingEl.parentNode === thread) {
      thread.insertBefore(node, typingEl);
    } else {
      thread.appendChild(node);
    }
  };

  var appendDayIfNeeded = function (date) {
    var key = dayKeyOf(date);
    if (key === lastDay) return;
    lastDay = key;
    lastGroupKey = "";
    var div = document.createElement("div");
    div.className = "tchat-day";
    div.dataset.day = key;
    var span = document.createElement("span");
    span.textContent = dayLabel(date);
    div.appendChild(span);
    insertRow(div);
  };

  var makeAvatar = function (initials, spacer) {
    var avatar = document.createElement("div");
    avatar.className = "tchat-avatar" + (spacer ? " tchat-avatar--spacer" : "");
    avatar.setAttribute("aria-hidden", "true");
    if (!spacer) avatar.textContent = initials;
    return avatar;
  };

  var makeMeta = function (name, date) {
    var meta = document.createElement("div");
    meta.className = "tchat-meta";
    var strong = document.createElement("strong");
    strong.textContent = name;
    var time = document.createElement("time");
    time.dateTime = date.toISOString();
    time.title = fullStamp(date);
    time.textContent = relative(date);
    meta.appendChild(strong);
    meta.appendChild(time);
    return meta;
  };

  var makeFoot = function (date, mine, deliveryText, seenAt) {
    var foot = document.createElement("div");
    foot.className = "tchat-foot";
    if (mine) {
      var delivery = document.createElement("span");
      delivery.className = "tchat-delivery";
      delivery.dataset.delivery = "";
      delivery.textContent = deliveryText || "Sent";
      if (seenAt) {
        delivery.title = "Seen at " + fullStamp(seenAt instanceof Date ? seenAt : new Date(seenAt));
        delivery.dataset.seenAt = seenAt instanceof Date ? seenAt.toISOString() : String(seenAt);
      }
      foot.appendChild(delivery);
    }
    var time = document.createElement("time");
    time.className = "tchat-time";
    time.dateTime = date.toISOString();
    time.title = fullStamp(date);
    time.textContent = relative(date);
    foot.appendChild(time);
    return foot;
  };

  var appendMessage = function (msg, opts) {
    opts = opts || {};
    if (!opts.temp && msg.id && thread.querySelector('[data-message-id="' + msg.id + '"]')) return null;
    var date = new Date(msg.created_at || Date.now());
    appendDayIfNeeded(date);

    if (msg.author_type === "system") {
      var sys = document.createElement("div");
      sys.className = "tchat-system";
      sys.dataset.messageId = msg.id || "";
      sys.dataset.authorType = "system";
      sys.dataset.createdAt = date.toISOString();
      sys.dataset.day = dayKeyOf(date);
      var sysText = document.createElement("span");
      sysText.textContent = msg.body || "";
      sys.appendChild(sysText);
      insertRow(sys);
      lastGroupKey = "";
      return sys;
    }

    var mine = typeof msg.mine === "boolean" ? msg.mine : msg.author_type === myAuthorType;
    var groupKey = [msg.author_type || "", msg.author_id || "", msg.is_internal ? "true" : "false", msg.author_name || ""].join("|");
    var showHead = groupKey !== lastGroupKey;
    lastGroupKey = groupKey;

    var row = document.createElement("article");
    row.className = "tchat-row " + (mine ? "tchat-row--mine" : "tchat-row--other") +
      (msg.is_internal ? " tchat-row--internal" : "") + (showHead ? "" : " tchat-row--grouped");
    row.dataset.messageId = msg.id || "";
    row.dataset.authorType = msg.author_type || "";
    row.dataset.authorId = msg.author_id || "";
    row.dataset.authorName = msg.author_name || "";
    row.dataset.isInternal = msg.is_internal ? "true" : "false";
    row.dataset.createdAt = date.toISOString();
    row.dataset.day = dayKeyOf(date);
    if (opts.temp) row.dataset.tempId = opts.temp;

    row.appendChild(makeAvatar(msg.initials || initialsOf(msg.author_name), !showHead));

    var wrap = document.createElement("div");
    wrap.className = "tchat-bubble-wrap";
    if (showHead) wrap.appendChild(makeMeta(msg.author_name || "Pingota support", date));
    if (msg.is_internal) {
      var note = document.createElement("p");
      note.className = "tchat-note-label";
      note.textContent = "Internal note — not visible to ISP";
      wrap.appendChild(note);
    }
    var bubble = document.createElement("div");
    bubble.className = "tchat-bubble";
    var body = document.createElement("div");
    body.className = "tchat-body";
    renderBody(body, msg.body || "");
    bubble.appendChild(body);

    if (msg.attachment_name || msg.attachment_message_id) {
      var attach = document.createElement(opts.temp ? "span" : "a");
      attach.className = "tchat-attach";
      if (!opts.temp) {
        var template = config.attachment_url_template || "";
        attach.href = msg.attachment_message_id
          ? template.replace("__ID__", encodeURIComponent(msg.attachment_message_id))
          : "#";
      }
      attach.textContent = msg.attachment_name || "Screenshot";
      bubble.appendChild(attach);
    }

    bubble.appendChild(makeFoot(date, mine, opts.delivery || (msg.seen ? "Seen" : "Sent"), msg.seen_at || null));
    wrap.appendChild(bubble);
    row.appendChild(wrap);
    insertRow(row);
    lastRow = row;
    return row;
  };

  var updateSeen = function (otherViewedAt) {
    if (!otherViewedAt) return;
    var viewed = new Date(otherViewedAt instanceof Date ? otherViewedAt : otherViewedAt);
    if (isNaN(viewed.getTime())) return;
    thread.querySelectorAll(".tchat-row--mine[data-message-id]").forEach(function (row) {
      if (row.dataset.tempId || row.dataset.isInternal === "true") return;
      var created = new Date(row.dataset.createdAt || "");
      var delivery = row.querySelector("[data-delivery]");
      if (!delivery || isNaN(created.getTime())) return;
      if (viewed >= created) {
        delivery.textContent = "Seen";
        delivery.title = "Seen at " + fullStamp(viewed);
        delivery.dataset.seenAt = viewed.toISOString();
      }
    });
  };

  // ---- Composer: grow, draft, counter, typing ------------------------------
  var grow = function () {
    textarea.style.height = "auto";
    textarea.style.height = Math.min(textarea.scrollHeight, 160) + "px";
  };

  var saveDraft = function () {
    try {
      if (textarea.value.trim()) sessionStorage.setItem(draftKey, textarea.value);
      else sessionStorage.removeItem(draftKey);
    } catch (err) { /* storage unavailable */ }
  };

  var clearDraft = function () {
    try { sessionStorage.removeItem(draftKey); } catch (err) { /* ignore */ }
  };

  var updateCounter = function () {
    if (!counter) return;
    var remaining = maxLength - textarea.value.length;
    if (remaining <= 200) {
      counter.textContent = remaining + " characters left";
      counter.hidden = false;
    } else {
      counter.hidden = true;
    }
  };

  var pingTyping = function () {
    if (ticketStatus === "closed") return;
    var now = Date.now();
    if (now - lastTypingPing < 2000) return;
    lastTypingPing = now;
    var data = new FormData();
    data.append("csrfmiddlewaretoken", csrfToken());
    fetch(config.typing_url, {
      method: "POST",
      body: data,
      credentials: "same-origin",
      headers: { "X-Requested-With": "XMLHttpRequest", "Accept": "application/json" },
      keepalive: true
    }).catch(function () { /* typing is best-effort */ });
  };

  var cannedPicker = root.querySelector("[data-canned-picker]");
  var cannedToggle = root.querySelector("[data-canned-toggle]");

  var openCanned = function (query) {
    if (!cannedPicker) return;
    var q = (query || "").trim().toLowerCase();
    cannedPicker.querySelectorAll(".js-canned").forEach(function (item) {
      var matches = !q || (item.dataset.title || "").toLowerCase().indexOf(q) !== -1 || (item.dataset.body || "").toLowerCase().indexOf(q) !== -1;
      item.style.display = matches ? "" : "none";
    });
    cannedPicker.hidden = false;
    if (cannedToggle) cannedToggle.setAttribute("aria-expanded", "true");
  };

  var closeCanned = function () {
    if (!cannedPicker) return;
    cannedPicker.hidden = true;
    if (cannedToggle) cannedToggle.setAttribute("aria-expanded", "false");
  };

  if (cannedToggle) {
    cannedToggle.addEventListener("click", function () {
      if (cannedPicker && cannedPicker.hidden) openCanned(""); else closeCanned();
    });
  }

  if (cannedPicker) {
    cannedPicker.querySelectorAll(".js-canned").forEach(function (item) {
      item.addEventListener("click", function () {
        textarea.value = item.dataset.body || "";
        textarea.dispatchEvent(new Event("input", { bubbles: true }));
        closeCanned();
        textarea.focus();
      });
    });
  }

  textarea.addEventListener("input", function () {
    lastInteraction = Date.now();
    grow();
    saveDraft();
    updateCounter();
    pingTyping();
    if (cannedPicker && textarea.value.indexOf("/") === 0) {
      openCanned(textarea.value.slice(1).split(/\s/)[0]);
    } else if (cannedPicker && !cannedPicker.hidden && textarea.value.indexOf("/") !== 0) {
      closeCanned();
    }
  });

  textarea.addEventListener("keydown", function (event) {
    if (event.key === "Escape" && cannedPicker && !cannedPicker.hidden) {
      closeCanned();
      return;
    }
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      if (primarySend && !primarySend.disabled) {
        if (typeof form.requestSubmit === "function") form.requestSubmit(primarySend);
        else form.submit();
      }
    }
  });

  // Restore a saved draft after a refresh.
  try {
    var saved = window.sessionStorage.getItem(draftKey);
    if (saved && !textarea.value) textarea.value = saved;
  } catch (err) { /* ignore */ }
  grow();
  updateCounter();

  var attachInput = root.querySelector("[data-attach-input]");
  var attachName = root.querySelector("[data-attach-name]");
  if (attachInput) {
    attachInput.addEventListener("change", function () {
      if (attachName) attachName.textContent = attachInput.files && attachInput.files[0] ? attachInput.files[0].name : "";
    });
  }

  // ---- Platform mode switch -------------------------------------------------
  var internalRadio = root.querySelector("[data-mode-internal]");
  var replyRadio = root.querySelector("[data-mode-reply]");
  var modeNote = root.querySelector("[data-mode-note]");
  var internalHidden = form.querySelector("#internal-note");
  var sendMenuToggle = root.querySelector("[data-send-menu-toggle]");

  var isInternalMode = function () {
    return !!(internalRadio && internalRadio.checked);
  };

  var syncMode = function () {
    var internal = isInternalMode();
    if (internalHidden) internalHidden.value = internal ? "on" : "";
    if (modeNote) modeNote.hidden = !internal;
    var closed = ticketStatus === "closed";
    var composerDisabled = closed && !internal;
    textarea.disabled = composerDisabled;
    if (attachInput) attachInput.disabled = closed;
    sendButtons.forEach(function (btn) { btn.disabled = composerDisabled; });
    if (sendMenuToggle) {
      sendMenuToggle.style.opacity = internal ? "0.5" : "";
    }
    root.querySelectorAll("[data-outcome-button]").forEach(function (btn) {
      btn.disabled = composerDisabled || internal;
    });
  };

  [internalRadio, replyRadio].forEach(function (radio) {
    if (radio) radio.addEventListener("change", syncMode);
  });
  syncMode();

  // ---- Status / closed UI ----------------------------------------------------
  var statusPill = root.querySelector("[data-status-pill]");
  var setStatusPill = function (status) {
    if (!statusPill) return;
    statusPill.textContent = status.charAt(0).toUpperCase() + status.slice(1);
    statusPill.className = "badge " + (status === "closed" ? "badge--off" : status === "pending" ? "badge--info" : "badge--ok");
  };

  var ensureClosedNotice = function () {
    var notice = root.querySelector("[data-closed-notice]");
    if (!notice) {
      notice = document.createElement("div");
      notice.className = "tchat-closed";
      notice.dataset.closedNotice = "";
      var text = document.createElement("p");
      var strong = document.createElement("strong");
      strong.textContent = "This ticket is closed.";
      text.appendChild(strong);
      text.appendChild(document.createTextNode(role === "platform" ? " Reopen it to reply, or add an internal note." : " Reopen it to reply."));
      notice.appendChild(text);
      if (config.reopen_url) {
        var reopenForm = document.createElement("form");
        reopenForm.method = "post";
        reopenForm.action = config.reopen_url;
        var csrf = document.createElement("input");
        csrf.type = "hidden";
        csrf.name = "csrfmiddlewaretoken";
        csrf.value = csrfToken();
        var reopenBtn = document.createElement("button");
        reopenBtn.className = "btn btn--secondary btn--sm";
        reopenBtn.type = "submit";
        reopenBtn.textContent = "Reopen ticket";
        reopenForm.appendChild(csrf);
        reopenForm.appendChild(reopenBtn);
        notice.appendChild(reopenForm);
      }
      form.parentNode.insertBefore(notice, form);
    }
    notice.hidden = false;
  };

  var applyStatus = function (status) {
    if (!status || status === ticketStatus) {
      if (status) ticketStatus = status;
      setStatusPill(ticketStatus);
      syncMode();
      return;
    }
    ticketStatus = status;
    setStatusPill(status);
    if (status === "closed") ensureClosedNotice();
    syncMode();
  };
  setStatusPill(ticketStatus);

  var setSending = function (busy, submitter) {
    sendButtons.forEach(function (btn) {
      btn.disabled = busy || (ticketStatus === "closed" && !isInternalMode());
      if (busy && btn === submitter) {
        btn.setAttribute("aria-busy", "true");
        if (!btn.dataset.originalText) btn.dataset.originalText = btn.textContent;
        btn.textContent = "Sending…";
      } else if (!busy) {
        btn.removeAttribute("aria-busy");
        if (btn.dataset.originalText) {
          btn.textContent = btn.dataset.originalText;
          delete btn.dataset.originalText;
        }
      }
    });
    textarea.disabled = busy || (ticketStatus === "closed" && !isInternalMode());
    if (!busy) syncMode();
  };

  var toast = function (message, level) {
    if (typeof window.showToast === "function") window.showToast(message, level);
  };

  // ---- Sending (AJAX, with classic form fallback when JS/fetch fails) -------
  form.addEventListener("submit", function (event) {
    var submitter = event.submitter || primarySend;
    if (submitter && submitter.dataset && submitter.dataset.confirm) {
      if (!window.confirm(submitter.dataset.confirm)) {
        event.preventDefault();
        return;
      }
    }
    if (!window.fetch) return; // classic POST fallback
    event.preventDefault();

    var bodyText = textarea.value.trim();
    if (!bodyText) return;
    var internal = isInternalMode();
    var attachFileName = attachInput && attachInput.files && attachInput.files[0]
      ? attachInput.files[0].name : "";

    var tempId = "temp-" + Date.now() + "-" + Math.random().toString(36).slice(2, 8);
    var optimistic = appendMessage({
      id: tempId,
      author_type: myAuthorType,
      author_id: "",
      author_name: role === "platform" ? "Pingota support" : "You",
      body: bodyText,
      created_at: new Date().toISOString(),
      is_internal: internal,
      mine: true,
      attachment_name: attachFileName,
      attachment_message_id: ""
    }, { temp: tempId, delivery: "Sending…" });
    if (optimistic) {
      var deliveryEl = optimistic.querySelector("[data-delivery]");
      if (deliveryEl) deliveryEl.textContent = "Sending…";
    }
    scrollToBottom();
    // Build the payload BEFORE setSending disables the textarea/buttons:
    // disabled controls are excluded from FormData, which used to send an
    // empty body on every AJAX reply ("Write a reply before sending").
    var data = new FormData(form);
    if (submitter && submitter.name && submitter.value && !data.get(submitter.name)) {
      data.append(submitter.name, submitter.value);
    }
    if (typeof FormData !== "undefined" && event.submitter && form.requestSubmit) {
      try { data = new FormData(form, event.submitter); } catch (err) { /* keep manual data */ }
    }
    data.set("body", bodyText);

    setSending(true, submitter);

    fetch(form.action, {
      method: "POST",
      body: data,
      credentials: "same-origin",
      headers: { "X-Requested-With": "XMLHttpRequest", "Accept": "application/json" }
    }).then(function (response) {
      return response.json().then(function (payload) {
        return { okResponse: response.ok, payload: payload || {} };
      }).catch(function () {
        return { okResponse: false, payload: {} };
      });
    }).then(function (result) {
      setSending(false, submitter);
      if (optimistic) optimistic.remove();
      if (result.okResponse && result.payload.ok !== false) {
        textarea.value = "";
        if (attachInput) attachInput.value = "";
        if (attachName) attachName.textContent = "";
        clearDraft();
        grow();
        updateCounter();
        closeCanned();
        var menu = root.querySelector("[data-send-menu]");
        if (menu) menu.removeAttribute("open");
        (result.payload.messages || []).forEach(function (msg) {
          if (msg.id) lastMessageId = msg.id;
          appendMessage(msg);
        });
        if (result.payload.other_viewed_at) updateSeen(result.payload.other_viewed_at);
        applyStatus(result.payload.status || ticketStatus);
        scrollToBottom();
        textarea.focus();
      } else {
        var messageText = (result.payload && result.payload.error) || "Your reply did not send. Check your connection and try again.";
        toast(messageText, "error");
        if (optimistic) {
          // Re-insert so the failure stays visible next to the kept draft.
          lastGroupKey = "";
          appendMessage({
            id: tempId + "-failed",
            author_type: myAuthorType,
            author_name: role === "platform" ? "Pingota support" : "You",
            body: bodyText,
            created_at: new Date().toISOString(),
            is_internal: internal,
            mine: true,
            attachment_name: attachFileName,
            attachment_message_id: ""
          }, { delivery: "Failed to send" });
          var failedRow = thread.querySelector('[data-message-id="' + tempId + '-failed"]');
          if (failedRow) {
            var failedDelivery = failedRow.querySelector("[data-delivery]");
            if (failedDelivery) failedDelivery.textContent = "Failed to send";
          }
        }
        textarea.focus();
        lastTypingPing = 0;
      }
    }).catch(function () {
      setSending(false, submitter);
      if (optimistic) optimistic.remove();
      toast("Your reply did not send. Check your connection and try again.", "error");
      textarea.focus();
    });
  });

  // ---- Presence, typing, badges ----------------------------------------------
  var updatePresence = function (data) {
    if (!presenceEl || !presenceText) return;
    var online = data.other_online;
    presenceEl.dataset.online = online ? "true" : "false";
    presenceEl.dataset.lastSeen = data.other_last_seen_at || "";
    presenceEl.classList.toggle("is-online", !!online);
    if (online) {
      presenceText.textContent = "Online";
    } else if (data.other_last_seen_at) {
      presenceText.textContent = "Last seen " + relative(data.other_last_seen_at);
    } else if (role === "tenant") {
      presenceText.textContent = "Support is usually online " + (config.support_hours_label || "8am to 8pm EAT");
    } else {
      presenceText.textContent = "Not here right now";
    }
    if (data.other_online && typingText && config.other_name) {
      typingText.textContent = config.other_name + " is typing…";
    }
  };
  updatePresence({
    other_online: !!config.other_online,
    other_last_seen_at: config.other_last_seen_at || null
  });

  var updateBadges = function (count) {
    if (typeof count !== "number") return;
    document.querySelectorAll("[data-help-unread]").forEach(function (badge) {
      badge.textContent = String(count);
      badge.hidden = count === 0;
      badge.style.display = count === 0 ? "none" : "";
    });
    var platformBadges = document.querySelectorAll(".platform-badge");
    if (platformBadges.length) {
      platformBadges.forEach(function (badge) {
        badge.textContent = String(count);
        badge.hidden = count === 0;
        badge.style.display = count === 0 ? "none" : "";
      });
    } else if (count > 0) {
      var link = document.querySelector('.platform-nav a[href*="/platform/support"]');
      if (link) {
        var created = document.createElement("span");
        created.className = "platform-badge";
        created.textContent = String(count);
        link.appendChild(created);
      }
    }
  };

  var setTypingVisible = function (visible) {
    if (!typingEl) return;
    typingEl.hidden = !visible;
    var typingAvatar = typingEl.querySelector(".tchat-avatar");
    if (typingAvatar && config.other_name) typingAvatar.textContent = initialsOf(config.other_name);
    if (visible && config.other_name && typingText) {
      typingText.textContent = config.other_name + " is typing…";
    }
    if (visible && isNearBottom()) scrollToBottom();
  };

  var beep = function () {
    if (!alertsEnabled) return;
    try {
      if (!audioCtx) {
        var Ctx = window.AudioContext || window.webkitAudioContext;
        if (!Ctx) return;
        audioCtx = new Ctx();
      }
      var osc = audioCtx.createOscillator();
      var gain = audioCtx.createGain();
      osc.frequency.value = 880;
      gain.gain.setValueAtTime(0.08, audioCtx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.001, audioCtx.currentTime + 0.18);
      osc.connect(gain);
      gain.connect(audioCtx.destination);
      osc.start();
      osc.stop(audioCtx.currentTime + 0.2);
    } catch (err) { /* sound is optional */ }
  };

  // ---- Polling ---------------------------------------------------------------
  var hideSkeleton = function () {
    if (skeleton) skeleton.hidden = true;
  };

  var handleIncoming = function (messages) {
    var incoming = 0;
    messages.forEach(function (msg) {
      var exists = msg.id && thread.querySelector('[data-message-id="' + msg.id + '"]');
      if (msg.id) lastMessageId = msg.id;
      if (exists) return;
      var wasNearBottom = isNearBottom();
      var mine = typeof msg.mine === "boolean" ? msg.mine : msg.author_type === myAuthorType;
      appendMessage(msg);
      if (!mine && msg.author_type !== "system") incoming += 1;
      if (mine || wasNearBottom) {
        scrollToBottom();
      } else if (newPill) {
        newPill.hidden = false;
      }
    });
    if (incoming > 0 && alertsEnabled && document.hidden) {
      document.title = "(" + incoming + ") New reply - Pingota";
      beep();
    }
    return incoming;
  };

  var nextDelay = function () {
    if (ticketStatus === "closed") return null;
    if (document.hidden) return 15000;
    if (Date.now() - lastInteraction > 60000) return 15000;
    return 3000;
  };

  var schedule = function (delay) {
    if (pollTimer) window.clearTimeout(pollTimer);
    pollTimer = null;
    if (delay === null || delay === undefined) return;
    pollTimer = window.setTimeout(pollOnce, delay);
  };

  var pollOnce = function () {
    pollTimer = null;
    if (ticketStatus === "closed") return;
    var url = config.poll_url + "?after=" + encodeURIComponent(lastMessageId || "");
    fetch(url, {
      credentials: "same-origin",
      cache: "no-store",
      headers: { "X-Requested-With": "XMLHttpRequest", "Accept": "application/json" }
    }).then(function (response) {
      if (!response.ok) throw new Error("poll failed");
      return response.json();
    }).then(function (payload) {
      failures = 0;
      if (reconnectEl) reconnectEl.hidden = true;
      if (!firstPollDone) {
        firstPollDone = true;
        hideSkeleton();
      }
      handleIncoming(payload.messages || []);
      setTypingVisible(!!payload.typing);
      updatePresence(payload);
      updateBadges(payload.unread_count);
      if (payload.other_viewed_at) updateSeen(payload.other_viewed_at);
      if (payload.status && payload.status !== ticketStatus) applyStatus(payload.status);
      schedule(nextDelay());
    }).catch(function () {
      failures += 1;
      if (reconnectEl) reconnectEl.hidden = false;
      if (!firstPollDone) {
        firstPollDone = true;
        hideSkeleton();
      }
      var backoff = Math.min(3000 * Math.pow(2, failures - 1), 15000);
      schedule(backoff);
    });
  };

  if (reconnectEl) {
    var retryBtn = reconnectEl.querySelector("[data-reconnect-retry]");
    if (retryBtn) {
      retryBtn.addEventListener("click", function () {
        if (pollTimer) window.clearTimeout(pollTimer);
        pollOnce();
      });
    }
  }

  ["pointerdown", "keydown", "input"].forEach(function (evt) {
    document.addEventListener(evt, function () { lastInteraction = Date.now(); }, { passive: true });
  });
  thread.addEventListener("scroll", function () { lastInteraction = Date.now(); }, { passive: true });

  document.addEventListener("visibilitychange", function () {
    if (document.hidden) {
      if (pollTimer) window.clearTimeout(pollTimer);
      schedule(15000);
    } else {
      document.title = originalTitle;
      lastInteraction = Date.now();
      if (pollTimer) window.clearTimeout(pollTimer);
      pollOnce();
    }
  });

  // Initial state: server messages are already in place. Show the skeleton
  // only until the first poll lands, then stick to the newest message.
  if (skeleton && ticketStatus !== "closed") {
    skeleton.hidden = false;
    window.setTimeout(hideSkeleton, 2500);
  }
  if (ticketStatus !== "closed") {
    scrollToBottom();
    pollOnce();
  } else {
    hideSkeleton();
  }

  window.addEventListener("pageshow", function (event) {
    if (event.persisted) grow();
  });
})();
