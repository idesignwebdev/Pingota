(function () {
  "use strict";

  // One live region for every status change this file makes. Screen readers
  // hear "Sending..." and the cooldown without the page moving.
  var status = document.createElement("div");
  status.className = "sr-only";
  status.setAttribute("role", "status");
  status.setAttribute("aria-live", "polite");
  document.body.appendChild(status);

  var announce = function (message) {
    status.textContent = "";
    window.setTimeout(function () {
      status.textContent = message;
    }, 30);
  };

  var isPost = function (form) {
    return (form.getAttribute("method") || "get").toLowerCase() === "post";
  };

  var submitButton = function (form) {
    return form.querySelector('button[type="submit"], input[type="submit"]');
  };

  var restoreButton = function (button) {
    if (!button) return;
    button.removeAttribute("aria-busy");
    if (button.dataset.originalText) {
      button.textContent = button.dataset.originalText;
      delete button.dataset.originalText;
    }
    if (button.dataset.lockedByScript === "true") {
      button.disabled = false;
      delete button.dataset.lockedByScript;
    }
  };

  var resetForm = function (form) {
    form.querySelectorAll('button[type="submit"], input[type="submit"]').forEach(function (button) {
      if (button.dataset.serverDisabled === "true") return;
      if (button.dataset.cooldownLocked === "true") return;
      restoreButton(button);
    });
  };

  // ---- Destructive confirmation -------------------------------------------
  var dialog = document.getElementById("confirm-dialog");
  var dialogMessage = dialog && dialog.querySelector("[data-confirm-message]");
  var dialogAccept = dialog && dialog.querySelector("[data-confirm-accept]");
  var dialogCancel = dialog && dialog.querySelector("[data-confirm-cancel]");
  var pendingForm = null;

  var confirmForm = function (form) {
    if (!form.dataset.confirm || form.dataset.confirmed === "true") return true;
    if (typeof window.confirm === "function") {
      // The native dialog is the shared pattern; window.confirm is the
      // no-dialog fallback (marketing and portal pages have no <dialog>).
      if (!dialog || typeof dialog.showModal !== "function") {
        if (!window.confirm(form.dataset.confirm)) return false;
        form.dataset.confirmed = "true";
        return true;
      }
    }
    pendingForm = form;
    if (dialogMessage) dialogMessage.textContent = form.dataset.confirm;
    dialog.showModal();
    return false;
  };

  if (dialogAccept) {
    dialogAccept.addEventListener("click", function () {
      if (!pendingForm) return;
      pendingForm.dataset.confirmed = "true";
      if (typeof pendingForm.requestSubmit === "function") {
        pendingForm.requestSubmit();
      } else {
        pendingForm.submit();
      }
      dialog.close();
    });
  }
  if (dialogCancel) {
    dialogCancel.addEventListener("click", function () {
      dialog.close();
    });
  }
  if (dialog) {
    dialog.addEventListener("close", function () {
      pendingForm = null;
    });
  }

  // ---- Disable on submit, re-enable on error/back --------------------------
  document.querySelectorAll("form").forEach(function (form) {
    if (!isPost(form)) return;
    var button = submitButton(form);
    if (!button) return;
    if (button.disabled) button.dataset.serverDisabled = "true";

    form.addEventListener("submit", function (event) {
      var clicked = event.submitter || button;
      if (!confirmForm(form)) {
        event.preventDefault();
        return;
      }
      if (form.hasAttribute("data-ajax")) return; // the page handler owns its feedback
      if (clicked.disabled && clicked.dataset.cooldownLocked === "true") {
        event.preventDefault();
        announce("Please wait for the countdown before trying again.");
        return;
      }
      if (!form.checkValidity()) return; // let the browser show the field error
      if (!clicked || clicked.disabled) return;

      var label = form.dataset.busy || clicked.dataset.busy || "Working...";
      clicked.dataset.originalText = clicked.textContent;
      clicked.textContent = label;
      clicked.setAttribute("aria-busy", "true");
      clicked.dataset.lockedByScript = "true";
      clicked.disabled = true;
      announce(label);

      // Navigation unloads the page. If the request stalls or the browser
      // cancels it, put the button back so the user is never stuck.
      window.setTimeout(function () {
        if (!document.hidden && clicked.isConnected) {
          restoreButton(clicked);
          announce("That took too long. Check your connection and try again.");
        }
      }, 25000);
    });
  });

  window.addEventListener("pageshow", function (event) {
    if (!event.persisted) return;
    document.querySelectorAll("form").forEach(resetForm);
  });

  // ---- Cooldowns ----------------------------------------------------------
  // The server passes the remaining seconds (never a client timestamp), so a
  // refresh cannot reset the wait. Works on 429 pages and on resend forms.
  document.querySelectorAll("[data-cooldown]").forEach(function (scope) {
    var seconds = parseInt(scope.getAttribute("data-cooldown"), 10);
    if (!seconds || seconds < 1) return;

    var form = scope.tagName === "FORM" ? scope : scope.closest("form");
    var actions = scope.querySelectorAll("[data-cooldown-action]");
    if (form) actions = form.querySelectorAll('button[type="submit"], input[type="submit"]');
    if (!actions.length) actions = scope.querySelectorAll("[data-cooldown-action]");
    var note = scope.querySelector("[data-cooldown-note]");
    var clock = scope.querySelector("[data-cooldown-clock]");
    var originals = [];

    actions.forEach(function (action) {
      originals.push({ action: action, text: action.textContent, href: action.getAttribute("href") });
      action.dataset.cooldownLocked = "true";
      action.setAttribute("aria-disabled", "true");
      if (action.tagName === "BUTTON" || action.tagName === "INPUT") {
        action.disabled = true;
      } else {
        action.removeAttribute("href");
        action.classList.add("is-disabled");
      }
    });

    var render = function (left) {
      actions.forEach(function (action) {
        var format = action.getAttribute("data-cooldown-format");
        if (format) action.textContent = format.replace("{s}", left);
      });
      if (clock) clock.textContent = left;
      if (note) note.hidden = false;
    };

    render(seconds);
    announce("Please wait " + seconds + " seconds before trying again.");

    var timer = window.setInterval(function () {
      seconds -= 1;
      if (seconds > 0) {
        render(seconds);
        return;
      }
      window.clearInterval(timer);
      originals.forEach(function (item) {
        item.action.removeAttribute("aria-disabled");
        delete item.action.dataset.cooldownLocked;
        item.action.classList.remove("is-disabled");
        if (item.href) item.action.setAttribute("href", item.href);
        if (item.action.tagName === "BUTTON" || item.action.tagName === "INPUT") {
          item.action.disabled = false;
        }
        if (item.text) item.action.textContent = item.text;
      });
      if (note) note.hidden = true;
      announce("You can try again now.");
    }, 1000);
  });

  // ---- Enable a form only when its required fields are valid ---------------
  document.querySelectorAll("form[data-enable-when-valid]").forEach(function (form) {
    var button = submitButton(form);
    if (!button) return;
    if (button.disabled) button.dataset.serverDisabled = "true";
    if (button.dataset.serverDisabled === "true") return;

    var hint = document.createElement("p");
    hint.className = "help form-hint";
    hint.hidden = true;
    hint.textContent = "Complete the required fields to continue.";
    button.insertAdjacentElement("afterend", hint);
    if (!hint.id) hint.id = "form-hint-" + Math.random().toString(36).slice(2, 8);

    var sync = function () {
      var valid = form.checkValidity();
      button.disabled = !valid;
      hint.hidden = valid;
      if (valid) {
        button.removeAttribute("aria-describedby");
      } else {
        button.setAttribute("aria-describedby", hint.id);
      }
    };

    form.addEventListener("input", sync);
    form.addEventListener("change", sync);
    form.addEventListener("focusin", sync);
    sync();

    // Password managers can fill the fields without firing input/change.
    // Re-check for a few seconds so the button never stays disabled after
    // autofill, then let the normal listeners take over.
    var early = window.setInterval(sync, 400);
    window.setTimeout(function () {
      window.clearInterval(early);
    }, 3000);
  });

  // The header nav uses a native details element for the mobile menu.
  // Keep it expanded at desktop widths and collapsed on small screens.
  var disclosures = document.querySelectorAll(".nav-disclosure");
  if (disclosures.length && window.matchMedia) {
    var wide = window.matchMedia("(min-width: 900px)");
    var syncNav = function () {
      disclosures.forEach(function (item) {
        item.open = wide.matches;
      });
    };
    syncNav();
    if (wide.addEventListener) {
      wide.addEventListener("change", syncNav);
    } else if (wide.addListener) {
      wide.addListener(syncNav);
    }
  }

  // Keep in-page navigation in sync with the section in view.
  var scrollNav = document.querySelector("[data-scrollspy]");
  if (scrollNav && "IntersectionObserver" in window) {
    var links = Array.prototype.slice.call(scrollNav.querySelectorAll('a[href^="#"]'));
    var sections = links
      .map(function (link) {
        return document.querySelector(link.getAttribute("href"));
      })
      .filter(Boolean);

    var setCurrent = function (id) {
      links.forEach(function (link) {
        if (link.getAttribute("href") === "#" + id) {
          link.setAttribute("aria-current", "location");
        } else {
          link.removeAttribute("aria-current");
        }
      });
    };

    var observer = new IntersectionObserver(
      function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting) setCurrent(entry.target.id);
        });
      },
      { rootMargin: "-20% 0px -70% 0px" }
    );

    sections.forEach(function (section) {
      observer.observe(section);
    });
  }
})();
