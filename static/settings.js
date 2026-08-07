"use strict";

/* quietdesk — settings page (SPEC.md §8 "Settings page").
 *
 * A separate static page from the main SPA (static/index.html + app.js) —
 * it doesn't need to share JS state with it, just the CSS design system
 * (static/app.css's custom properties). Talks to:
 *   GET/PATCH /api/sources
 *   GET/POST/PATCH/DELETE /api/projects
 *   GET/PATCH /api/config
 * These are being built by a parallel stream alongside this UI stream — every
 * call below is wrapped so a not-yet-landed endpoint shows a clear inline
 * error instead of leaving the page silently broken.
 */

const state = {
  projects: [],
  promptName: "classifier",
  promptComponents: [],
  selfReviewProposals: [],
};

// --- fetch helpers -----------------------------------------------------------

async function request(url, method, body) {
  const options = { method };
  if (body !== undefined) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(body);
  }
  const resp = await fetch(url, options);
  if (!resp.ok) {
    const payload = await resp.json().catch(() => ({}));
    const err = new Error(payload.detail || `${resp.status} ${resp.statusText}`);
    err.status = resp.status;
    throw err;
  }
  if (resp.status === 204) return null;
  return resp.json();
}
const getJSON = (url) => request(url, "GET");
const postJSON = (url, body) => request(url, "POST", body ?? {});
const patchJSON = (url, body) => request(url, "PATCH", body ?? {});
const deleteJSON = (url) => request(url, "DELETE");

// --- toasts (small local copy — this page intentionally doesn't share state
// with app.js, see module docstring) ------------------------------------------

function showToast(text) {
  let stack = document.querySelector(".toast-stack");
  if (!stack) {
    stack = document.createElement("div");
    stack.className = "toast-stack";
    document.body.appendChild(stack);
  }
  const toast = document.createElement("div");
  toast.className = "toast";
  toast.textContent = text;
  stack.appendChild(toast);
  setTimeout(() => toast.remove(), 6000);
}

function escapeHtml(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

// --- tabs ---------------------------------------------------------------------

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".settings-section").forEach((s) => (s.hidden = true));
    btn.classList.add("active");
    document.getElementById(`tab-${btn.dataset.tab}`).hidden = false;
  });
});

// --- Sources -------------------------------------------------------------------

// Labels resolved at render time (not module-load time) so they always
// reflect the currently-loaded locale catalogue.
const CLAUDE_MODE_KEYS = [
  ["auto", "task.claude_mode_auto"],
  ["on_demand", "task.claude_mode_on_demand"],
  ["private", "settings.sources.claude_mode_private_plain"],
];

function buildProjectSelectOptions(selectedId) {
  let html = `<option value="" ${!selectedId ? "selected" : ""}>${escapeHtml(t("common.none"))}</option>`;
  for (const p of state.projects) {
    html += `<option value="${escapeHtml(p.id)}" ${p.id === selectedId ? "selected" : ""}>${escapeHtml(p.name)}</option>`;
  }
  return html;
}

function renderSources(sources) {
  const container = document.getElementById("sourcesList");
  container.innerHTML = "";
  if (!sources.length) {
    container.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.sources.none"))}</p>`;
    return;
  }
  for (const src of sources) {
    const row = document.createElement("div");
    row.className = "settings-row";

    const main = document.createElement("div");
    main.className = "settings-row-main";
    const title = document.createElement("div");
    title.className = "settings-row-title";
    title.textContent = `${src.display_name} `;
    const statusSpan = document.createElement("span");
    statusSpan.className = `status-badge status-${src.status}`;
    statusSpan.textContent = src.status;
    if (src.last_error) statusSpan.title = src.last_error;
    title.appendChild(statusSpan);
    main.appendChild(title);
    const kind = document.createElement("div");
    kind.className = "settings-row-sub";
    kind.textContent = src.kind;
    main.appendChild(kind);

    // Identity (SPEC.md's vacation-mode section): the only way a user can
    // actually SEE that whoami() resolved, and resolved to the right
    // account -- a wrong/missing identity silently breaks mention
    // detection with no other visible symptom.
    const identity = document.createElement("div");
    identity.className = "settings-row-sub settings-row-identity";
    if (src.identity) {
      const label = src.identity.display_name || src.identity.external_id;
      identity.textContent = t("settings.sources.connected_as", { name: label });
    } else {
      identity.textContent = t("settings.sources.identity_unresolved");
      identity.classList.add("settings-row-identity-unresolved");
    }
    main.appendChild(identity);
    row.appendChild(main);

    const controls = document.createElement("div");
    controls.className = "settings-row-controls";

    const enabledLabel = document.createElement("label");
    enabledLabel.className = "checkbox-label inline";
    const enabledInput = document.createElement("input");
    enabledInput.type = "checkbox";
    enabledInput.checked = !!src.enabled;
    enabledInput.addEventListener("change", () => patchSource(src.id, { enabled: enabledInput.checked }));
    enabledLabel.appendChild(enabledInput);
    enabledLabel.appendChild(document.createTextNode(t("settings.sources.enabled_label")));
    controls.appendChild(enabledLabel);

    const modeSelect = document.createElement("select");
    for (const [value, labelKey] of CLAUDE_MODE_KEYS) {
      const opt = document.createElement("option");
      opt.value = value;
      opt.textContent = t(labelKey);
      if (src.default_claude_mode === value) opt.selected = true;
      modeSelect.appendChild(opt);
    }
    modeSelect.addEventListener("change", () =>
      patchSource(src.id, { default_claude_mode: modeSelect.value })
    );
    controls.appendChild(modeSelect);

    const projectSelect = document.createElement("select");
    projectSelect.innerHTML = buildProjectSelectOptions(src.default_project_id);
    projectSelect.addEventListener("change", () =>
      patchSource(src.id, { default_project_id: projectSelect.value || null })
    );
    controls.appendChild(projectSelect);

    row.appendChild(controls);
    container.appendChild(row);
  }
}

async function patchSource(id, fields) {
  try {
    await patchJSON(`/api/sources/${encodeURIComponent(id)}`, fields);
    showToast(t("settings.sources.saved_toast"));
  } catch (err) {
    showToast(t("settings.sources.save_failed_toast", { error: err.message }));
  }
}

async function loadSources() {
  const container = document.getElementById("sourcesList");
  try {
    const sources = await getJSON("/api/sources");
    renderSources(sources);
  } catch (err) {
    container.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.sources.load_failed", { error: err.message }))}</p>`;
  }
}

// --- Add integration (SPEC.md §8/§12) ---------------------------------------
//
// GET /api/sources/kinds -> [{kind, auth: "paste_token"|"oauth_device",
// required_config_fields}]; POST /api/sources {kind, display_name, config}
// (paste-token path, and the Graph finalize step); POST /api/sources/oauth/
// start {kind, client_id, tenant_id} -> {flow_id, user_code,
// verification_uri, expires_in, interval}; POST /api/sources/oauth/poll
// {flow_id} -> {status: "pending"|"error"|"success", ...}.

// How to render/parse each known config field -- the backend's required
// field *names* are authoritative (GET /api/sources/kinds), this is just
// presentation (text vs number vs comma-separated list) so a paste-token
// form doesn't need one bespoke layout per kind.
// `labelKey` is resolved via t() at render time, not here, so it always
// reflects the currently-loaded locale catalogue.
const SOURCE_FIELD_KIND = {
  token: { type: "text", labelKey: "settings.sources.field_token" },
  channel_ids: { type: "list_str", labelKey: "settings.sources.field_channel_ids" },
  api_id: { type: "number", labelKey: "settings.sources.field_api_id" },
  api_hash: { type: "text", labelKey: "settings.sources.field_api_hash" },
  session_path: { type: "text", labelKey: "settings.sources.field_session_path" },
  dialog_ids: { type: "list_num", labelKey: "settings.sources.field_dialog_ids" },
};

const DEFAULT_OAUTH_POLL_INTERVAL_MS = 5000;

const addSourceState = {
  kinds: [],
  selectedKind: null,
  pollTimer: null,
};

function parseFieldValue(type, rawValue) {
  const trimmed = (rawValue || "").trim();
  if (type === "number") return trimmed === "" ? null : Number(trimmed);
  if (type === "list_str") return trimmed === "" ? [] : trimmed.split(",").map((s) => s.trim()).filter(Boolean);
  if (type === "list_num") return trimmed === "" ? [] : trimmed.split(",").map((s) => Number(s.trim())).filter((n) => !Number.isNaN(n));
  return trimmed;
}

function stopOauthPolling() {
  if (addSourceState.pollTimer) {
    clearInterval(addSourceState.pollTimer);
    addSourceState.pollTimer = null;
  }
}

function renderSourceKindPicker() {
  const container = document.getElementById("addSourceKindPicker");
  container.innerHTML = "";
  if (!addSourceState.kinds.length) {
    container.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.sources.kinds_none"))}</p>`;
    return;
  }
  for (const k of addSourceState.kinds) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "kind-btn" + (addSourceState.selectedKind === k.kind ? " active" : "");
    btn.textContent = k.kind;
    btn.addEventListener("click", () => {
      stopOauthPolling();
      addSourceState.selectedKind = k.kind;
      renderSourceKindPicker();
      renderAddSourceForm(k);
    });
    container.appendChild(btn);
  }
}

function renderAddSourceForm(kindInfo) {
  const container = document.getElementById("addSourceForm");
  container.innerHTML = "";
  if (!kindInfo) return;

  if (kindInfo.auth === "oauth_device") {
    renderOauthDeviceForm(container, kindInfo);
  } else {
    renderPasteTokenForm(container, kindInfo);
  }
}

function renderPasteTokenForm(container, kindInfo) {
  const form = document.createElement("form");
  form.className = "settings-form";

  const nameInput = document.createElement("input");
  nameInput.type = "text";
  nameInput.required = true;
  nameInput.placeholder = t("settings.sources.display_name_placeholder", { kind: kindInfo.kind });
  form.appendChild(labeled(t("settings.sources.display_name_label"), nameInput));

  const fieldInputs = {};
  for (const field of kindInfo.required_config_fields) {
    const spec = SOURCE_FIELD_KIND[field];
    const label = spec ? t(spec.labelKey) : field;
    const type = spec ? spec.type : "text";
    const input = document.createElement("input");
    input.type = type === "number" ? "number" : "text";
    input.required = true;
    fieldInputs[field] = { input, type };
    form.appendChild(labeled(label, input));
  }

  const errorEl = document.createElement("p");
  errorEl.className = "empty-hint add-source-error";
  errorEl.hidden = true;
  form.appendChild(errorEl);

  const submitBtn = document.createElement("button");
  submitBtn.type = "submit";
  submitBtn.textContent = t("settings.sources.add_source_button");
  form.appendChild(submitBtn);

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    errorEl.hidden = true;
    const config = {};
    for (const [field, { input, type }] of Object.entries(fieldInputs)) {
      config[field] = parseFieldValue(type, input.value);
    }
    try {
      await postJSON("/api/sources", {
        kind: kindInfo.kind,
        display_name: nameInput.value.trim(),
        config,
      });
      showToast(t("settings.sources.source_added_toast"));
      form.reset();
      await loadSources();
    } catch (err) {
      errorEl.textContent = t("settings.sources.add_source_failed", { error: err.message });
      errorEl.hidden = false;
    }
  });

  container.appendChild(form);
}

function renderOauthDeviceForm(container, kindInfo) {
  const form = document.createElement("form");
  form.className = "settings-form";

  const nameInput = document.createElement("input");
  nameInput.type = "text";
  nameInput.required = true;
  nameInput.placeholder = t("settings.sources.display_name_placeholder_oauth", { kind: kindInfo.kind });
  form.appendChild(labeled(t("settings.sources.display_name_label"), nameInput));

  const clientIdInput = document.createElement("input");
  clientIdInput.type = "text";
  clientIdInput.required = true;
  form.appendChild(labeled(t("settings.sources.azure_client_id_label"), clientIdInput));

  const tenantIdInput = document.createElement("input");
  tenantIdInput.type = "text";
  tenantIdInput.value = "common";
  form.appendChild(labeled(t("settings.sources.tenant_id_label"), tenantIdInput));

  const statusEl = document.createElement("div");
  statusEl.className = "oauth-status";

  const connectBtn = document.createElement("button");
  connectBtn.type = "submit";
  connectBtn.textContent = t("settings.sources.connect_button");
  form.appendChild(connectBtn);
  form.appendChild(statusEl);

  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    stopOauthPolling();
    statusEl.innerHTML = "";
    connectBtn.disabled = true;
    try {
      const start = await postJSON("/api/sources/oauth/start", {
        kind: kindInfo.kind,
        client_id: clientIdInput.value.trim(),
        tenant_id: tenantIdInput.value.trim() || "common",
      });
      statusEl.innerHTML = "";
      const codeEl = document.createElement("p");
      const link = `<a href="${escapeHtml(start.verification_uri)}" target="_blank" rel="noopener">${escapeHtml(start.verification_uri)}</a>`;
      const code = `<strong>${escapeHtml(start.user_code)}</strong>`;
      codeEl.innerHTML = t("settings.sources.go_to_verification", { url: link, code });
      statusEl.appendChild(codeEl);
      const waitingEl = document.createElement("p");
      waitingEl.className = "empty-hint";
      waitingEl.textContent = t("settings.sources.waiting_authorize");
      statusEl.appendChild(waitingEl);

      const intervalMs = (start.interval || 5) * 1000 || DEFAULT_OAUTH_POLL_INTERVAL_MS;
      addSourceState.pollTimer = setInterval(async () => {
        try {
          const poll = await postJSON("/api/sources/oauth/poll", { flow_id: start.flow_id });
          if (poll.status === "pending") return;
          stopOauthPolling();
          if (poll.status === "error") {
            // poll.error_description / poll.error come straight from
            // Microsoft's device-code endpoint -- external content, never
            // translated, only the surrounding phrase is.
            waitingEl.textContent = t("settings.sources.signin_failed", {
              error: poll.error_description || poll.error,
            });
            connectBtn.disabled = false;
            return;
          }
          // success: finalize by creating the source with the persisted
          // token cache path -- POST /api/sources never talks to Microsoft
          // itself, it only stores what oauth/poll already obtained.
          waitingEl.textContent = t("settings.sources.signed_in_saving");
          await postJSON("/api/sources", {
            kind: kindInfo.kind,
            display_name: nameInput.value.trim(),
            config: {
              client_id: poll.client_id,
              tenant_id: poll.tenant_id,
              token_cache_path: poll.token_cache_path,
            },
          });
          showToast(t("settings.sources.source_added_toast"));
          form.reset();
          statusEl.innerHTML = "";
          connectBtn.disabled = false;
          await loadSources();
        } catch (err) {
          stopOauthPolling();
          waitingEl.textContent = t("settings.sources.signin_complete_failed", { error: err.message });
          connectBtn.disabled = false;
        }
      }, intervalMs);
    } catch (err) {
      statusEl.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.sources.signin_start_failed", { error: err.message }))}</p>`;
      connectBtn.disabled = false;
    }
  });

  container.appendChild(form);
}

async function loadSourceKinds() {
  const container = document.getElementById("addSourceKindPicker");
  try {
    addSourceState.kinds = await getJSON("/api/sources/kinds");
    renderSourceKindPicker();
  } catch (err) {
    container.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.sources.kinds_load_failed", { error: err.message }))}</p>`;
  }
}

// --- Request new integration (SPEC.md §12 v2) --------------------------------
//
// POST /api/sources/request_integration {description} -> {task_id,
// session_id, queued_turn_id, slug}. This is a distinct flow from "Add
// integration" above: it's for a collector *kind* that doesn't exist yet at
// all, and works by spawning a real Claude Agent SDK session (the same
// AgentBridge/queue every chat turn uses) that writes a new plugin under
// ~/.quietdesk/plugins/ — it does not add a source itself, so there is
// nothing to poll here; the result shows up as a normal task the user can
// open from the Inbox and watch the session's turns.

document.getElementById("requestIntegrationForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const resultEl = document.getElementById("requestIntegrationResult");
  const descriptionInput = document.getElementById("riDescription");
  const submitBtn = e.target.querySelector('button[type="submit"]');
  const description = descriptionInput.value.trim();
  if (!description) return;

  resultEl.innerHTML = "";
  submitBtn.disabled = true;
  try {
    const resp = await postJSON("/api/sources/request_integration", { description });
    e.target.reset();
    const p = document.createElement("p");
    p.className = "empty-hint";
    p.innerHTML = t("settings.sources.request_result_html", { task_id: escapeHtml(resp.task_id) });
    resultEl.appendChild(p);
    showToast(t("settings.sources.request_requested_toast"));
  } catch (err) {
    resultEl.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.sources.request_failed", { error: err.message }))}</p>`;
  } finally {
    submitBtn.disabled = false;
  }
});

// --- Projects --------------------------------------------------------------
//
// Vacation mode (SPEC.md): mutes a project's notification-worthiness until
// `muted_until` and is the gate the daemon's conservative auto-close checks
// before ever closing one of that project's tasks on its own (see
// `main._maybe_auto_close_task`). `POST/POST .../mute`/`.../unmute` are
// dedicated actions, not folded into the generic project PATCH above.

function isProjectMuted(p) {
  return !!p.muted_until && new Date(p.muted_until) > new Date();
}

function formatDateTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

function isoDaysFromNow(days) {
  return new Date(Date.now() + days * 24 * 60 * 60 * 1000).toISOString();
}

async function muteProject(projectId, mutedUntilIso) {
  try {
    await postJSON(`/api/projects/${encodeURIComponent(projectId)}/mute`, {
      muted_until: mutedUntilIso,
    });
    showToast(t("settings.projects.mute_success_toast", { when: formatDateTime(mutedUntilIso) }));
    await loadProjects();
  } catch (err) {
    showToast(t("settings.projects.mute_failed_toast", { error: err.message }));
  }
}

async function unmuteProject(projectId) {
  try {
    await postJSON(`/api/projects/${encodeURIComponent(projectId)}/unmute`, {});
    showToast(t("settings.projects.unmute_success_toast"));
    await loadProjects();
  } catch (err) {
    showToast(t("settings.projects.unmute_failed_toast", { error: err.message }));
  }
}

function buildMuteControls(p) {
  const wrap = document.createElement("div");
  wrap.className = "mute-row";

  const status = document.createElement("span");
  status.className = "mute-status" + (isProjectMuted(p) ? " mute-status-active" : "");
  status.textContent = isProjectMuted(p)
    ? t("settings.projects.mute_status_active", { when: formatDateTime(p.muted_until) })
    : t("settings.projects.mute_status_inactive");
  wrap.appendChild(status);

  const week1Btn = document.createElement("button");
  week1Btn.type = "button";
  week1Btn.className = "secondary";
  week1Btn.textContent = t("settings.projects.mute_1week");
  week1Btn.addEventListener("click", () => muteProject(p.id, isoDaysFromNow(7)));
  wrap.appendChild(week1Btn);

  const week2Btn = document.createElement("button");
  week2Btn.type = "button";
  week2Btn.className = "secondary";
  week2Btn.textContent = t("settings.projects.mute_2weeks");
  week2Btn.addEventListener("click", () => muteProject(p.id, isoDaysFromNow(14)));
  wrap.appendChild(week2Btn);

  const dateInput = document.createElement("input");
  dateInput.type = "date";
  dateInput.className = "mute-date-input";
  wrap.appendChild(dateInput);

  const untilBtn = document.createElement("button");
  untilBtn.type = "button";
  untilBtn.className = "secondary";
  untilBtn.textContent = t("settings.projects.mute_until");
  untilBtn.addEventListener("click", () => {
    if (!dateInput.value) {
      showToast(t("settings.projects.mute_pick_date_toast"));
      return;
    }
    muteProject(p.id, new Date(`${dateInput.value}T23:59:59Z`).toISOString());
  });
  wrap.appendChild(untilBtn);

  if (isProjectMuted(p)) {
    const unmuteBtn = document.createElement("button");
    unmuteBtn.type = "button";
    unmuteBtn.textContent = t("settings.projects.unmute_button");
    unmuteBtn.addEventListener("click", () => unmuteProject(p.id));
    wrap.appendChild(unmuteBtn);
  }

  return wrap;
}

function renderProjects(projects) {
  const container = document.getElementById("projectsList");
  container.innerHTML = "";
  if (!projects.length) {
    container.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.projects.none"))}</p>`;
    return;
  }
  for (const p of projects) {
    const row = document.createElement("div");
    row.className = "settings-row project-row";

    const nameInput = document.createElement("input");
    nameInput.type = "text";
    nameInput.value = p.name;
    nameInput.className = "proj-name";

    const pathInput = document.createElement("input");
    pathInput.type = "text";
    pathInput.value = p.path;
    pathInput.className = "proj-path";

    const descInput = document.createElement("input");
    descInput.type = "text";
    descInput.value = p.description || "";
    descInput.className = "proj-desc";
    descInput.placeholder = t("settings.projects.description_placeholder_short");

    const hintsArea = document.createElement("textarea");
    hintsArea.rows = 2;
    hintsArea.className = "proj-hints";
    hintsArea.value = JSON.stringify(p.hints ?? p.hints_json ?? {}, null, 0);

    const fieldsWrap = document.createElement("div");
    fieldsWrap.className = "project-fields";
    fieldsWrap.appendChild(labeled(t("settings.projects.name_label"), nameInput));
    fieldsWrap.appendChild(labeled(t("settings.projects.path_label"), pathInput));
    fieldsWrap.appendChild(labeled(t("settings.projects.description_label"), descInput));
    fieldsWrap.appendChild(labeled(t("settings.projects.hints_label_short"), hintsArea));
    row.appendChild(fieldsWrap);

    row.appendChild(buildMuteControls(p));

    const actions = document.createElement("div");
    actions.className = "settings-row-controls";
    const saveBtn = document.createElement("button");
    saveBtn.type = "button";
    saveBtn.textContent = t("settings.projects.save_button");
    saveBtn.addEventListener("click", async () => {
      let hints;
      try {
        hints = JSON.parse(hintsArea.value || "{}");
      } catch {
        showToast(t("settings.projects.hints_invalid_toast"));
        return;
      }
      try {
        await patchJSON(`/api/projects/${encodeURIComponent(p.id)}`, {
          name: nameInput.value,
          path: pathInput.value,
          description: descInput.value,
          hints,
        });
        showToast(t("settings.projects.saved_toast"));
        await loadProjects();
      } catch (err) {
        showToast(t("settings.projects.save_failed_toast", { error: err.message }));
      }
    });
    const deleteBtn = document.createElement("button");
    deleteBtn.type = "button";
    deleteBtn.className = "secondary";
    deleteBtn.textContent = t("settings.projects.delete_button");
    deleteBtn.addEventListener("click", async () => {
      if (!confirm(t("settings.projects.delete_confirm", { name: p.name }))) return;
      try {
        await deleteJSON(`/api/projects/${encodeURIComponent(p.id)}`);
        showToast(t("settings.projects.deleted_toast"));
        await loadProjects();
        await loadSources(); // source rows reference project ids in a <select>
      } catch (err) {
        showToast(t("settings.projects.delete_failed_toast", { error: err.message }));
      }
    });
    actions.appendChild(saveBtn);
    actions.appendChild(deleteBtn);
    row.appendChild(actions);

    container.appendChild(row);
  }
}

function labeled(text, inputEl) {
  const label = document.createElement("label");
  label.className = "field-label";
  const span = document.createElement("span");
  span.textContent = text;
  label.appendChild(span);
  label.appendChild(inputEl);
  return label;
}

async function loadProjects() {
  const container = document.getElementById("projectsList");
  try {
    state.projects = await getJSON("/api/projects");
    renderProjects(state.projects);
  } catch (err) {
    state.projects = [];
    container.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.projects.load_failed", { error: err.message }))}</p>`;
  }
}

// --- Vacation mode: auto-closed tasks (SPEC.md) -----------------------------
//
// The Inbox (`GET /api/tasks`) only ever lists `status='open'` tasks, so an
// auto-closed task would otherwise be invisible without this — the
// task-view badge (app.js's `renderAutoClosedBanner`) only helps once a
// task is already open, this is the discovery surface (CLAUDE.md: an
// automatic status change must be visible, never a silent disappearance).

function renderAutoClosedTasks(tasks) {
  const container = document.getElementById("autoClosedTasksList");
  container.innerHTML = "";
  if (!tasks.length) {
    container.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.projects.auto_closed_none"))}</p>`;
    return;
  }
  // NOTE: loop variable deliberately named `task`, not `t` -- `t` is the
  // global translate function and a same-named loop variable would shadow
  // it for the rest of this block.
  for (const task of tasks) {
    const row = document.createElement("div");
    row.className = "settings-row";

    const main = document.createElement("div");
    main.className = "settings-row-main";
    const title = document.createElement("div");
    title.className = "settings-row-title";
    title.textContent = task.title;
    main.appendChild(title);
    const sub = document.createElement("div");
    sub.className = "settings-row-sub";
    // task.auto_closed_reason is a Python-generated string (out-of-scope,
    // see main.py's `_maybe_auto_close_task`) -- only the surrounding
    // phrase is translated.
    sub.textContent = t("settings.projects.auto_closed_reason_line", {
      project: task.project_name ? `${task.project_name} · ` : "",
      reason: task.auto_closed_reason,
      when: formatDateTime(task.auto_closed_at),
    });
    main.appendChild(sub);
    row.appendChild(main);

    const controls = document.createElement("div");
    controls.className = "settings-row-controls";
    const reopenBtn = document.createElement("button");
    reopenBtn.type = "button";
    reopenBtn.textContent = t("settings.projects.auto_closed_reopen_button");
    reopenBtn.addEventListener("click", async () => {
      try {
        await postJSON(`/api/tasks/${encodeURIComponent(task.id)}/reopen`, {});
        showToast(t("settings.projects.auto_closed_reopen_success"));
        await loadAutoClosedTasks();
      } catch (err) {
        showToast(t("settings.projects.auto_closed_reopen_failed", { error: err.message }));
      }
    });
    controls.appendChild(reopenBtn);
    row.appendChild(controls);

    container.appendChild(row);
  }
}

async function loadAutoClosedTasks() {
  const container = document.getElementById("autoClosedTasksList");
  try {
    const tasks = await getJSON("/api/tasks/auto_closed");
    renderAutoClosedTasks(tasks);
  } catch (err) {
    container.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.projects.auto_closed_load_failed", { error: err.message }))}</p>`;
  }
}

document.getElementById("newProjectForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const name = document.getElementById("npName").value.trim();
  const path = document.getElementById("npPath").value.trim();
  const description = document.getElementById("npDescription").value.trim();
  let hints;
  try {
    hints = JSON.parse(document.getElementById("npHints").value || "{}");
  } catch {
    showToast(t("settings.projects.hints_invalid_toast"));
    return;
  }
  if (!name || !path) return;
  try {
    await postJSON("/api/projects", { name, path, description, hints });
    showToast(t("settings.projects.added_toast"));
    document.getElementById("newProjectForm").reset();
    document.getElementById("npHints").value = "{}";
    await loadProjects();
    await loadSources();
  } catch (err) {
    showToast(t("settings.projects.add_failed_toast", { error: err.message }));
  }
});

// --- Notifications -----------------------------------------------------------

async function loadNotifications() {
  try {
    const config = await getJSON("/api/config");
    const n = config.notifications || {};
    document.getElementById("notifThreshold").value = n.urgency_threshold ?? 3;
    document.getElementById("notifProdAlways").checked = !!n.prod_action_required_always_notifies;
  } catch (err) {
    showToast(t("settings.notifications.load_failed_toast", { error: err.message }));
  }
}

document.getElementById("notifForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const urgency_threshold = Number(document.getElementById("notifThreshold").value) || 3;
  const prod_action_required_always_notifies = document.getElementById("notifProdAlways").checked;
  try {
    await patchJSON("/api/config", { notifications: { urgency_threshold, prod_action_required_always_notifies } });
    showToast(t("settings.notifications.saved_toast"));
  } catch (err) {
    showToast(t("settings.notifications.save_failed_toast", { error: err.message }));
  }
});

// --- Prompt inspector (SPEC.md §6 "Self-learning" / "Prompt transparency") --
//
// GET /api/prompt_components?prompt_name=... ; PATCH .../{id} {enabled};
// DELETE .../{id}; GET .../preview -> {prompt_text}; POST .../replay ->
// [{thread_id, before, after, changed}]. Components with no
// source_correction_id are treated as base/read-only (nothing to toggle or
// delete); everything else is an auto-added few-shot/prior the user can
// disable or remove, per component.

function renderPromptComponents(components) {
  const container = document.getElementById("promptComponentsList");
  container.innerHTML = "";
  if (!components.length) {
    container.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.prompt.none"))}</p>`;
    return;
  }
  for (const c of components) {
    const isBase = !c.source_correction_id;
    const row = document.createElement("div");
    row.className = "settings-row prompt-component-row";

    const main = document.createElement("div");
    main.className = "settings-row-main";

    const title = document.createElement("div");
    title.className = "settings-row-title";
    title.textContent = `${c.kind} `;
    const versionBadge = document.createElement("span");
    versionBadge.className = "status-badge";
    versionBadge.textContent = `v${c.version}`;
    title.appendChild(versionBadge);
    if (!c.enabled) {
      const disabledBadge = document.createElement("span");
      disabledBadge.className = "status-badge status-error";
      disabledBadge.textContent = t("settings.prompt.disabled_chip");
      title.appendChild(disabledBadge);
    }
    if (c.source_correction_id) {
      const corrChip = document.createElement("span");
      corrChip.className = "chip";
      corrChip.textContent = t("settings.prompt.from_correction_chip", { id: c.source_correction_id });
      title.appendChild(corrChip);
    } else {
      const baseChip = document.createElement("span");
      baseChip.className = "chip";
      baseChip.textContent = t("settings.prompt.base_chip");
      title.appendChild(baseChip);
    }
    main.appendChild(title);

    const contentPre = document.createElement("pre");
    contentPre.className = "prompt-component-content";
    contentPre.textContent = c.content;
    main.appendChild(contentPre);

    if (c.created_at) {
      const sub = document.createElement("div");
      sub.className = "settings-row-sub";
      sub.textContent = t("settings.prompt.created_at", { when: c.created_at });
      main.appendChild(sub);
    }
    row.appendChild(main);

    if (!isBase) {
      const controls = document.createElement("div");
      controls.className = "settings-row-controls";

      const enabledLabel = document.createElement("label");
      enabledLabel.className = "checkbox-label inline";
      const enabledInput = document.createElement("input");
      enabledInput.type = "checkbox";
      enabledInput.checked = !!c.enabled;
      enabledInput.addEventListener("change", () => togglePromptComponent(c.id, enabledInput.checked));
      enabledLabel.appendChild(enabledInput);
      enabledLabel.appendChild(document.createTextNode(t("settings.prompt.enabled_label")));
      controls.appendChild(enabledLabel);

      const deleteBtn = document.createElement("button");
      deleteBtn.type = "button";
      deleteBtn.className = "secondary";
      deleteBtn.textContent = t("settings.prompt.delete_button");
      deleteBtn.addEventListener("click", () => deletePromptComponent(c.id));
      controls.appendChild(deleteBtn);

      row.appendChild(controls);
    }

    container.appendChild(row);
  }
}

async function loadPromptComponents() {
  const container = document.getElementById("promptComponentsList");
  container.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.prompt.loading"))}</p>`;
  try {
    state.promptComponents = await getJSON(
      `/api/prompt_components?prompt_name=${encodeURIComponent(state.promptName)}`
    );
    renderPromptComponents(state.promptComponents);
  } catch (err) {
    state.promptComponents = [];
    container.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.prompt.load_failed", { error: err.message }))}</p>`;
  }
}

async function togglePromptComponent(id, enabled) {
  try {
    await patchJSON(`/api/prompt_components/${encodeURIComponent(id)}`, { enabled });
    showToast(t("settings.prompt.saved_toast"));
    const comp = state.promptComponents.find((c) => c.id === id);
    if (comp) comp.enabled = enabled;
    renderPromptComponents(state.promptComponents);
  } catch (err) {
    showToast(t("settings.prompt.update_failed_toast", { error: err.message }));
    await loadPromptComponents();
  }
}

async function deletePromptComponent(id) {
  if (!confirm(t("settings.prompt.delete_confirm"))) return;
  try {
    await deleteJSON(`/api/prompt_components/${encodeURIComponent(id)}`);
    showToast(t("settings.prompt.deleted_toast"));
    await loadPromptComponents();
  } catch (err) {
    showToast(t("settings.prompt.delete_failed_toast", { error: err.message }));
  }
}

async function loadPromptPreview() {
  const pre = document.getElementById("promptPreviewText");
  pre.textContent = t("settings.prompt.preview_loading");
  try {
    const data = await getJSON(`/api/prompt_components/preview?prompt_name=${encodeURIComponent(state.promptName)}`);
    pre.textContent = data.prompt_text || t("settings.prompt.preview_empty");
  } catch (err) {
    pre.textContent = t("settings.prompt.preview_failed", { error: err.message });
  }
}

document.getElementById("promptPreviewDetails").addEventListener("toggle", (e) => {
  if (e.target.open) loadPromptPreview();
});
document.getElementById("promptPreviewRefreshBtn").addEventListener("click", (e) => {
  e.preventDefault();
  loadPromptPreview();
});

document.getElementById("promptNameSelect").addEventListener("change", (e) => {
  state.promptName = e.target.value;
  loadPromptComponents();
  document.getElementById("replayResults").innerHTML = "";
  const details = document.getElementById("promptPreviewDetails");
  if (details.open) loadPromptPreview();
});

function renderReplayResults(rows) {
  const resultsEl = document.getElementById("replayResults");
  if (!rows.length) {
    resultsEl.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.prompt.replay_none"))}</p>`;
    return;
  }
  const wrap = document.createElement("div");
  wrap.className = "replay-table-wrap";
  const table = document.createElement("table");
  table.className = "replay-table";
  table.innerHTML = `<thead><tr><th>${escapeHtml(t("settings.prompt.replay_table_thread"))}</th><th>${escapeHtml(t("settings.prompt.replay_table_before"))}</th><th>${escapeHtml(t("settings.prompt.replay_table_after"))}</th></tr></thead>`;
  const tbody = document.createElement("tbody");
  for (const r of rows) {
    const tr = document.createElement("tr");
    if (r.changed) tr.className = "replay-changed";
    const tdThread = document.createElement("td");
    tdThread.textContent = r.thread_id;
    if (r.changed) {
      const badge = document.createElement("span");
      badge.className = "status-badge status-error";
      badge.textContent = t("settings.prompt.replay_changed_badge");
      tdThread.appendChild(document.createElement("br"));
      tdThread.appendChild(badge);
    }
    const tdBefore = document.createElement("td");
    const beforePre = document.createElement("pre");
    beforePre.textContent = JSON.stringify(r.before, null, 1);
    tdBefore.appendChild(beforePre);
    const tdAfter = document.createElement("td");
    const afterPre = document.createElement("pre");
    afterPre.textContent = JSON.stringify(r.after, null, 1);
    tdAfter.appendChild(afterPre);
    tr.appendChild(tdThread);
    tr.appendChild(tdBefore);
    tr.appendChild(tdAfter);
    tbody.appendChild(tr);
  }
  table.appendChild(tbody);
  wrap.appendChild(table);
  resultsEl.innerHTML = "";
  resultsEl.appendChild(wrap);
}

document.getElementById("replayBtn").addEventListener("click", async () => {
  const btn = document.getElementById("replayBtn");
  const resultsEl = document.getElementById("replayResults");
  const disabledIds = state.promptComponents.filter((c) => !c.enabled).map((c) => c.id);
  btn.disabled = true;
  const originalLabel = btn.textContent;
  btn.textContent = t("settings.prompt.replay_running");
  resultsEl.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.prompt.replay_progress"))}</p>`;
  try {
    const rows = await postJSON("/api/prompt_components/replay", {
      prompt_name: state.promptName,
      disabled_component_ids: disabledIds,
    });
    renderReplayResults(rows);
  } catch (err) {
    resultsEl.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.prompt.replay_failed", { error: err.message }))}</p>`;
  } finally {
    btn.disabled = false;
    btn.textContent = originalLabel;
  }
});

// --- Self-review (v2): proposals only, "accept" posts a real component -----

function renderSelfReviewProposals() {
  const container = document.getElementById("selfReviewList");
  container.innerHTML = "";
  if (!state.selfReviewProposals.length) {
    container.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.prompt.review_none"))}</p>`;
    return;
  }
  state.selfReviewProposals.forEach((proposal, idx) => {
    const card = document.createElement("div");
    card.className = "settings-row self-review-card";

    const main = document.createElement("div");
    main.className = "settings-row-main";
    const title = document.createElement("div");
    title.className = "settings-row-title";
    title.textContent = `${proposal.prompt_name} · ${proposal.kind}`;
    main.appendChild(title);
    if (proposal.reasoning) {
      const reasoning = document.createElement("p");
      reasoning.className = "settings-row-sub";
      reasoning.textContent = proposal.reasoning;
      main.appendChild(reasoning);
    }
    const contentPre = document.createElement("pre");
    contentPre.className = "prompt-component-content";
    contentPre.textContent = proposal.content;
    main.appendChild(contentPre);
    if (proposal.based_on_correction_ids && proposal.based_on_correction_ids.length) {
      const chips = document.createElement("div");
      for (const id of proposal.based_on_correction_ids) {
        const chip = document.createElement("span");
        chip.className = "chip";
        chip.style.marginRight = "0.3rem";
        chip.textContent = t("settings.prompt.correction_chip", { id });
        chips.appendChild(chip);
      }
      main.appendChild(chips);
    }
    card.appendChild(main);

    const controls = document.createElement("div");
    controls.className = "settings-row-controls";
    const acceptBtn = document.createElement("button");
    acceptBtn.type = "button";
    acceptBtn.textContent = t("settings.prompt.accept_button");
    acceptBtn.addEventListener("click", async () => {
      try {
        await postJSON("/api/prompt_components", {
          prompt_name: proposal.prompt_name,
          kind: proposal.kind,
          content: proposal.content,
          source_correction_id: (proposal.based_on_correction_ids || [])[0],
        });
        showToast(t("settings.prompt.accept_success_toast"));
        state.selfReviewProposals.splice(idx, 1);
        renderSelfReviewProposals();
        if (proposal.prompt_name === state.promptName) await loadPromptComponents();
      } catch (err) {
        showToast(t("settings.prompt.accept_failed_toast", { error: err.message }));
      }
    });
    const dismissBtn = document.createElement("button");
    dismissBtn.type = "button";
    dismissBtn.className = "secondary";
    dismissBtn.textContent = t("settings.prompt.dismiss_button");
    dismissBtn.addEventListener("click", () => {
      // ephemeral proposal — no backend call, just clear it from this view
      state.selfReviewProposals.splice(idx, 1);
      renderSelfReviewProposals();
    });
    controls.appendChild(acceptBtn);
    controls.appendChild(dismissBtn);
    card.appendChild(controls);

    container.appendChild(card);
  });
}

document.getElementById("reviewSuggestionsBtn").addEventListener("click", async () => {
  const container = document.getElementById("selfReviewList");
  container.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.prompt.review_loading"))}</p>`;
  try {
    state.selfReviewProposals = await getJSON("/api/self_review");
    renderSelfReviewProposals();
  } catch (err) {
    container.innerHTML = `<p class="empty-hint">${escapeHtml(t("settings.prompt.review_load_failed", { error: err.message }))}</p>`;
  }
});

// --- Locale picker (SPEC.md §8: user-selectable UI locale) ------------------
//
// Sourced from static/locales/registry.json (the single place a new locale's
// metadata is registered, distinct from its catalogue file). Selecting a
// locale PATCHes /api/config and reloads the page -- a full reload to apply
// the new locale is acceptable and honest (no daemon restart needed).

async function loadLocalePicker() {
  const container = document.getElementById("localePicker");
  if (!container) return;
  let registry;
  try {
    registry = await fetch("/static/locales/registry.json").then((r) => r.json());
  } catch {
    return; // non-critical UI chrome -- degrade to no picker rather than crash
  }
  let current = "en";
  try {
    current = (await getJSON("/api/config")).locale || "en";
  } catch {
    // keep default
  }
  container.innerHTML = "";
  const label = document.createElement("label");
  label.className = "inline-field locale-picker-label";
  const span = document.createElement("span");
  span.textContent = t("settings.locale.label");
  label.appendChild(span);
  const select = document.createElement("select");
  for (const entry of registry) {
    const opt = document.createElement("option");
    opt.value = entry.code;
    opt.textContent = entry.name;
    if (entry.code === current) opt.selected = true;
    select.appendChild(opt);
  }
  select.addEventListener("change", async () => {
    try {
      await patchJSON("/api/config", { locale: select.value });
      window.location.reload();
    } catch (err) {
      showToast(t("settings.sources.save_failed_toast", { error: err.message }));
    }
  });
  label.appendChild(select);
  container.appendChild(label);
}

// --- boot ----------------------------------------------------------------------

async function boot() {
  await I18N.ready; // catalogues loaded (and locale resolved) before any render
  await loadLocalePicker();
  await loadProjects();
  await loadSources();
  await loadSourceKinds();
  await loadNotifications();
  await loadPromptComponents();
  await loadAutoClosedTasks();
}

boot();
