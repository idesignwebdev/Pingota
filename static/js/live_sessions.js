(function () {
  "use strict";

  var root = document.getElementById("live-sessions");
  if (!root) return;
  var url = root.getAttribute("data-sessions-url");
  var disconnectUrl = root.getAttribute("data-disconnect-url");
  if (!url) return;

  var csrfInput = root.querySelector('input[name="csrfmiddlewaretoken"]');
  var csrfToken = csrfInput ? csrfInput.value : "";

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = text;
    return node;
  }

  function emptyState(title, message) {
    var wrap = el("div");
    wrap.style.padding = "20px";
    var box = el("div", "empty");
    box.appendChild(el("h3", null, title));
    if (message) box.appendChild(el("p", "small muted", message));
    wrap.appendChild(box);
    return wrap;
  }

  function disconnectForm(mac) {
    var form = document.createElement("form");
    form.method = "post";
    form.action = disconnectUrl;
    form.setAttribute("data-disconnect-form", "");
    var csrf = document.createElement("input");
    csrf.type = "hidden";
    csrf.name = "csrfmiddlewaretoken";
    csrf.value = csrfToken;
    var macInput = document.createElement("input");
    macInput.type = "hidden";
    macInput.name = "mac";
    macInput.value = mac || "";
    var button = el("button", "btn btn--quiet btn--sm", "Disconnect");
    button.type = "submit";
    form.appendChild(csrf);
    form.appendChild(macInput);
    form.appendChild(button);
    // Dynamically added forms miss ui.js's delegated handlers, so confirm
    // and busy feedback are wired here instead.
    form.addEventListener("submit", function (event) {
      if (!window.confirm("Disconnect this device now? The pass stays valid, so the guest can reconnect.")) {
        event.preventDefault();
        return;
      }
      button.disabled = true;
      button.textContent = "Disconnecting";
      button.setAttribute("aria-busy", "true");
    });
    return form;
  }

  function renderDevices(data) {
    var wrap = el("div");
    wrap.style.overflowX = "auto";
    var table = document.createElement("table");
    table.style.marginTop = "12px";
    var head = document.createElement("thead");
    var headRow = document.createElement("tr");
    ["MAC", "IP", "Hotspot user", "Uptime"].forEach(function (label) {
      headRow.appendChild(el("th", null, label));
    });
    if (data.can_disconnect) {
      var actionHead = el("th");
      var sr = el("span", "sr-only", "Actions");
      actionHead.appendChild(sr);
      headRow.appendChild(actionHead);
    }
    head.appendChild(headRow);
    table.appendChild(head);
    var body = document.createElement("tbody");
    (data.devices || []).forEach(function (device) {
      var row = document.createElement("tr");
      [device.mac, device.ip, device.user, device.uptime].forEach(function (value) {
        row.appendChild(el("td", "mono", value || ""));
      });
      if (data.can_disconnect) {
        var cell = document.createElement("td");
        cell.appendChild(disconnectForm(device.mac));
        row.appendChild(cell);
      }
      body.appendChild(row);
    });
    table.appendChild(body);
    wrap.appendChild(table);
    return wrap;
  }

  function finish(node) {
    root.removeAttribute("aria-busy");
    root.replaceChildren(node);
  }

  fetch(url, { headers: { Accept: "application/json" }, cache: "no-store" })
    .then(function (response) {
      return response.ok ? response.json() : null;
    })
    .then(function (data) {
      if (!data) {
        finish(emptyState("Sessions unavailable", "Sessions could not be loaded. Refresh the page to try again."));
        return;
      }
      if (!data.ok) {
        finish(emptyState("No active sessions", data.error || "The router did not answer. Refresh to try again."));
        return;
      }
      if (!data.devices || !data.devices.length) {
        finish(emptyState("No active sessions", data.message || "No devices are currently connected to the router."));
        return;
      }
      var node = renderDevices(data);
      if (data.checked_at) {
        var when = new Date(data.checked_at);
        if (!isNaN(when.getTime())) {
          var note = el(
            "p",
            "small muted",
            "Checked " + when.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", second: "2-digit" })
          );
          note.style.padding = "0 20px 16px";
          node.appendChild(note);
        }
      }
      finish(node);
    })
    .catch(function () {
      finish(emptyState("Sessions unavailable", "Sessions could not be loaded. Refresh the page to try again."));
    });
})();
