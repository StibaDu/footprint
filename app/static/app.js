(() => {
  "use strict";

  const $ = (selector, root = document) => root.querySelector(selector);
  const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

  function showToast(text) {
    const toast = $("#toast");
    if (!toast) return;
    toast.textContent = text;
    toast.classList.add("show");
    window.setTimeout(() => toast.classList.remove("show"), 2200);
  }

  // Drop one-time flash params from the address bar so a reload doesn't repeat them.
  try {
    const url = new URL(window.location.href);
    if (url.searchParams.has("msg") || url.searchParams.has("err")) {
      url.searchParams.delete("msg");
      url.searchParams.delete("err");
      const clean = url.pathname + (url.searchParams.toString() ? "?" + url.searchParams.toString() : "") + url.hash;
      window.history.replaceState({}, "", clean);
    }
  } catch (_error) { /* ignore */ }

  // Confirm destructive / bulk actions.
  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    const message = (event.submitter && event.submitter.dataset && event.submitter.dataset.confirm) || form.dataset.confirm;
    if (message && !window.confirm(message)) {
      event.preventDefault();
    }
  });

  // Copy-to-clipboard buttons.
  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-copy]");
    if (!button) return;
    const selector = button.dataset.copy;
    const source = selector ? $(selector) : null;
    if (!source) return;
    const text = "value" in source && typeof source.value === "string" ? source.value : source.textContent;
    try {
      await navigator.clipboard.writeText(text);
      showToast("Copied to clipboard");
    } catch (_error) {
      showToast("Could not copy — select the text manually");
    }
  });

  // Select-all checkboxes and live selected count.
  function markSelectedCard(box) {
    const card = box.closest(".broker-card, .exposure");
    if (card) card.classList.toggle("selected", box.checked);
  }

  function syncCheckAll(checkbox) {
    const name = checkbox.dataset.checkAll;
    const scopeSelector = checkbox.dataset.scope;
    const scope = scopeSelector ? $(scopeSelector) : document;
    if (!name || !scope) return;
    $$(`input[type="checkbox"][name="${CSS.escape(name)}"]`, scope).forEach((box) => {
      if (box === checkbox) return;
      box.checked = checkbox.checked;
      markSelectedCard(box);
    });
    updateCounts(name);
  }

  function updateCounts(name) {
    const boxes = $$(`input[type="checkbox"][name="${CSS.escape(name)}"]`).filter((box) => !box.dataset.checkAll);
    const checked = boxes.filter((box) => box.checked).length;
    $$(`[data-selected-count="${CSS.escape(name)}"]`).forEach((el) => {
      el.textContent = String(checked);
    });
    $$(`[data-requires-selection="${CSS.escape(name)}"]`).forEach((button) => {
      button.disabled = checked === 0;
    });
    const all = $(`[data-check-all="${CSS.escape(name)}"]`);
    if (all) {
      all.checked = boxes.length > 0 && checked === boxes.length;
      all.indeterminate = checked > 0 && checked < boxes.length;
    }
  }

  document.addEventListener("change", (event) => {
    const input = event.target;
    if (!(input instanceof HTMLInputElement)) return;
    if (input.dataset.checkAll) {
      syncCheckAll(input);
      return;
    }
    if (input.type === "checkbox" && input.name) {
      markSelectedCard(input);
      updateCounts(input.name);
    }
  });

  $$("[data-check-all]").forEach((checkbox) => updateCounts(checkbox.dataset.checkAll));

  // Mail provider presets.
  document.addEventListener("click", (event) => {
    const button = event.target.closest("[data-mail-preset]");
    if (!button) return;
    const form = button.closest("form") || document;
    const setValue = (selector, value) => {
      const field = $(selector, form);
      if (field && value) field.value = value;
    };
    setValue("#imap_host", button.dataset.imap);
    setValue("#smtp_host", button.dataset.smtp);
    setValue("#smtp_port", button.dataset.port);
    setValue("#smtp_security", button.dataset.security);
    const email = $("#mail-email", form);
    if (email && !email.value && button.dataset.userDomain) {
      email.placeholder = `you@${button.dataset.userDomain}`;
      email.focus();
    }
    showToast("Host settings filled in");
  });

  // Background run triggers (mailbox scan, reply sync, broker scan, breach check).
  const runPanel = $("#run-panel");
  let pollTimer = null;

  function setRunPanel(title, status, summary, log, finished = false) {
    if (!runPanel) return;
    runPanel.hidden = false;
    const titleEl = $("#run-title");
    const statusEl = $("#run-status");
    const summaryEl = $("#run-summary");
    const logEl = $("#run-log");
    if (titleEl) titleEl.textContent = title;
    if (statusEl) statusEl.textContent = status;
    if (summaryEl) summaryEl.textContent = summary || "";
    if (logEl) logEl.textContent = log || "";
    const reload = $("#run-reload");
    if (reload) reload.hidden = !finished;
    runPanel.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  async function pollRun(runId, title) {
    let attempts = 0;
    while (attempts < 900) {
      attempts += 1;
      try {
        const response = await fetch(`/api/runs/${runId}`, { headers: { "Accept": "application/json" } });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const run = await response.json();
        const running = run.status === "running";
        setRunPanel(
          title,
          running ? "Running…" : run.status === "error" ? "Failed" : "Finished",
          run.summary || (running ? "Working in the background. You can leave this page open." : ""),
          (run.log || []).join("\n"),
          !running
        );
        if (!running) return;
      } catch (error) {
        setRunPanel(title, "Connection problem", String(error), "", true);
        return;
      }
      await new Promise((resolve) => window.setTimeout(resolve, 1200));
    }
  }

  document.addEventListener("click", async (event) => {
    const button = event.target.closest("[data-run-url]");
    if (!button) return;
    const url = button.dataset.runUrl;
    const title = button.dataset.runTitle || "Background task";
    const form = button.closest("form.run-form");
    const body = form ? new FormData(form) : new FormData();
    if (button.dataset.includeButton && button.name) {
      body.append(button.name, button.value || "1");
    }
    const allRunButtons = $$("[data-run-url]");
    allRunButtons.forEach((b) => { b.disabled = true; });
    setRunPanel(title, "Starting…", "", "");
    try {
      const response = await fetch(url, { method: "POST", body, headers: { "Accept": "application/json" } });
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
      if (pollTimer) window.clearTimeout(pollTimer);
      await pollRun(data.run_id, title);
    } catch (error) {
      setRunPanel(title, "Could not start", String(error.message || error), "", true);
    } finally {
      allRunButtons.forEach((b) => { b.disabled = false; });
    }
  });
})();
