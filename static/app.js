"use strict";

/* quietdesk web UI — vanilla JS + fetch + EventSource, no framework, no build
 * step (SPEC.md §8). Everything here talks to the JSON API in
 * src/quietdesk/web/app.py; see that file's module docstring for the
 * three-message-state contract and the SSE wire format this depends on.
 *
 * Two scenes, not three columns (approved redesign, July 2026):
 *   Scene 1 — Inbox: a full-width, grouped task list. Nothing else on screen.
 *   Scene 2 — Task view: one merged chronological timeline (source messages
 *     + Claude turns), opened by selecting a task. Back/Esc returns to the
 *     inbox — this is client-side state, not real navigation.
 *
 * Some endpoints used below (`claude_mode`, `/api/projects`, `.../project`,
 * `.../restart_session`, `.../project_suggestion`) are being built by a
 * parallel stream in src/quietdesk/web/app.py and may 404/501 while that
 * lands — every call against them is wrapped so a missing endpoint degrades
 * to a toast, never a crash.
 */

// --- tiny safe markdown-lite renderer ---------------------------------------
//
// Deliberate choice: a hand-rolled, minimal formatter instead of a CDN
// markdown library. This is a localhost-only app but the `turns` content can
// still include arbitrary text (user input, LLM output) — pulling in an
// external renderer would be one more thing to audit for XSS and one more
// network dependency for what's meant to stay a no-build-step page. The
// renderer *always* HTML-escapes first, then only ever introduces a small,
// fixed set of safe tags (<strong>, <em>, <code>, <br>) via regexes that
// operate on the already-escaped text — so there is no path from raw input
// to an unescaped tag.
function escapeHtml(s) {
  return s
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function renderMarkdownLite(text) {
  let out = escapeHtml(text == null ? "" : String(text));
  out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/(^|[^*])\*([^*]+)\*(?!\*)/g, "$1<em>$2</em>");
  out = out.replace(/`([^`]+)`/g, "<code>$1</code>");
  out = out.replace(/\n/g, "<br>");
  return out;
}

// --- state -------------------------------------------------------------------

const state = {
  scene: "inbox", // "inbox" | "task"
  tasks: [], // last /api/tasks response, server-sorted by priority_score desc
  tasksById: new Map(), // id -> last known task JSON (for notification diffing)
  visibleOrder: [], // flattened task ids in on-screen order, post search filter
  selectedTaskId: null, // keyboard-highlighted row in the inbox
  currentTaskId: null, // open task in Scene 2
  currentThreads: [], // detail.threads for the open task
  currentTurns: [], // turns for the open task
  searchQuery: "",
  openPopover: null,
  notifyConfig: { urgency_threshold: 3, prod_action_required_always_notifies: true },
  frequentReactions: null, // cached GET /api/reactions/frequent response
};

const el = {
  app: document.getElementById("app"),
  sceneInbox: document.getElementById("sceneInbox"),
  sceneTask: document.getElementById("sceneTask"),
  searchInput: document.getElementById("searchInput"),
  connStatus: document.getElementById("connStatus"),
  inboxList: document.getElementById("inboxList"),

  backBtn: document.getElementById("backBtn"),
  taskTitle: document.getElementById("taskTitle"),
  projectControl: document.getElementById("projectControl"),
  claudeModeControl: document.getElementById("claudeModeControl"),
  doneBtn: document.getElementById("doneBtn"),
  taskMeta: document.getElementById("taskMeta"),
  autoClosedBanner: document.getElementById("autoClosedBanner"),
  autoClosedText: document.getElementById("autoClosedText"),
  reopenBtn: document.getElementById("reopenBtn"),
  relatedSection: document.getElementById("relatedSection"),
  relatedList: document.getElementById("relatedList"),
  timeline: document.getElementById("timeline"),
  chatForm: document.getElementById("chatForm"),
  chatInput: document.getElementById("chatInput"),
  micBtn: document.getElementById("micBtn"),
  voiceStatus: document.getElementById("voiceStatus"),
};

// --- API helpers ---------------------------------------------------------

async function getJSON(url, options) {
  const resp = await fetch(url, options);
  if (!resp.ok) {
    const body = await resp.json().catch(() => ({}));
    const err = new Error(body.detail || `${resp.status} ${resp.statusText}`);
    err.status = resp.status;
    throw err;
  }
  if (resp.status === 204) return null;
  return resp.json();
}

function postJSON(url, body) {
  return getJSON(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

function patchJSON(url, body) {
  return getJSON(url, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

function deleteJSON(url) {
  return getJSON(url, { method: "DELETE" });
}

// --- formatting helpers -------------------------------------------------------

function sourceLabel(source) {
  // "slack:enneo" -> "slack", "mail:gmail:eugene" -> "mail"
  return (source || "").split(":")[0] || source;
}

const SOURCE_ICONS = { slack: "\u{1F4AC}", telegram: "✈️", mail: "✉️", teams: "\u{1F465}" };
function sourceIcon(source) {
  return SOURCE_ICONS[sourceLabel(source)] || "●";
}

function initials(name) {
  // Strip anything that isn't a letter/digit before taking initials, so a
  // display name like "Maria (Acme)" yields "MA", not "M(".
  const parts = String(name || "?")
    .trim()
    .split(/\s+/)
    .map((p) => p.replace(/[^\p{L}\p{N}]/gu, ""))
    .filter(Boolean);
  if (!parts.length) return "?";
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
  return (parts[0][0] + parts[1][0]).toUpperCase();
}

function avatarColor(name) {
  const s = String(name || "?");
  let hash = 0;
  for (let i = 0; i < s.length; i++) hash = s.charCodeAt(i) + ((hash << 5) - hash);
  const hue = Math.abs(hash) % 360;
  return `hsl(${hue}, 55%, 42%)`;
}

// "12:37" if today, "Mon" if within the last week, else a short date.
function formatShortTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return "";
  const now = new Date();
  const sameDay =
    d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate();
  if (sameDay) {
    return d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit", hour12: false });
  }
  const diffDays = Math.floor((now - d) / 86400000);
  if (diffDays >= 0 && diffDays < 7) {
    return d.toLocaleDateString(undefined, { weekday: "short" });
  }
  const opts =
    d.getFullYear() === now.getFullYear()
      ? { month: "short", day: "numeric" }
      : { month: "short", day: "numeric", year: "numeric" };
  return d.toLocaleDateString(undefined, opts);
}

// A looser, messenger-style relative time for timeline rows.
function relativeTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return String(iso);
  const diffMs = Date.now() - d.getTime();
  const min = Math.floor(diffMs / 60000);
  if (min < 1) return t("common.relative_just_now");
  if (min < 60) return t("common.relative_minutes_ago", { min });
  const hr = Math.floor(min / 60);
  if (hr < 24) return t("common.relative_hours_ago", { hr });
  const day = Math.floor(hr / 24);
  if (day < 7) return t("common.relative_days_ago", { day });
  return formatShortTime(iso);
}

function claudeModeLabel(mode) {
  if (mode === "auto") return t("task.claude_mode_auto");
  if (mode === "private") return t("task.claude_mode_private");
  return t("task.claude_mode_on_demand");
}

function routeLabel(route) {
  switch (route) {
    case "reply":
      return t("task.route_reply");
    case "local_query":
      return t("task.route_local_query");
    case "agent_task":
      return t("task.route_agent_task");
    default:
      return null;
  }
}

// --- toasts --------------------------------------------------------------

function ensureToastStack() {
  let stack = document.querySelector(".toast-stack");
  if (!stack) {
    stack = document.createElement("div");
    stack.className = "toast-stack";
    document.body.appendChild(stack);
  }
  return stack;
}

function showToast(text) {
  const stack = ensureToastStack();
  const toast = document.createElement("div");
  toast.className = "toast";
  toast.textContent = text;
  stack.appendChild(toast);
  setTimeout(() => toast.remove(), 6000);
}

// --- small modal / popover helpers -----------------------------------------

function closeAllPopovers() {
  document.querySelectorAll(".popover").forEach((p) => p.remove());
  state.openPopover = null;
}

function positionPopover(popover, anchor) {
  const r = anchor.getBoundingClientRect();
  popover.style.position = "fixed";
  popover.style.top = `${r.bottom + 4}px`;
  let left = r.left;
  // keep it on-screen on narrow viewports
  const maxLeft = window.innerWidth - 220;
  if (left > maxLeft) left = Math.max(8, maxLeft);
  popover.style.left = `${left}px`;
}

document.addEventListener("click", (e) => {
  if (state.openPopover && !state.openPopover.contains(e.target)) closeAllPopovers();
});

function showConfirm(message, { confirmLabel = t("common.ok"), cancelLabel = t("common.cancel") } = {}) {
  return new Promise((resolve) => {
    const overlay = document.createElement("div");
    overlay.className = "modal-overlay";
    const box = document.createElement("div");
    box.className = "modal-box";
    const p = document.createElement("p");
    p.textContent = message;
    box.appendChild(p);
    const actions = document.createElement("div");
    actions.className = "modal-actions";
    const cancelBtn = document.createElement("button");
    cancelBtn.type = "button";
    cancelBtn.className = "secondary";
    cancelBtn.textContent = cancelLabel;
    const confirmBtn = document.createElement("button");
    confirmBtn.type = "button";
    confirmBtn.textContent = confirmLabel;
    function finish(result) {
      overlay.remove();
      resolve(result);
    }
    cancelBtn.addEventListener("click", () => finish(false));
    confirmBtn.addEventListener("click", () => finish(true));
    overlay.addEventListener("click", (e) => {
      if (e.target === overlay) finish(false);
    });
    actions.appendChild(cancelBtn);
    actions.appendChild(confirmBtn);
    box.appendChild(actions);
    overlay.appendChild(box);
    document.body.appendChild(overlay);
    confirmBtn.focus();
  });
}

// --- Scene 1: Inbox ------------------------------------------------------------

function applySearchFilter(tasks) {
  const q = state.searchQuery.trim().toLowerCase();
  if (!q) return tasks;
  return tasks.filter((t) => (t.title || "").toLowerCase().includes(q));
}

function bucketize(tasks) {
  const sections = { red: [], yellow: [], green: [] };
  for (const t of tasks) {
    (sections[t.priority_dot] || sections.green).push(t);
  }
  return sections;
}

function buildTaskRow(task) {
  const row = document.createElement("div");
  row.className = `task-row pri-${task.priority_dot}`;
  row.dataset.id = task.id;

  const top = document.createElement("div");
  top.className = "task-row-top";

  const title = document.createElement("div");
  title.className = "task-row-title";
  if (task.claude_mode === "private") {
    const lock = document.createElement("span");
    lock.className = "lock-icon";
    lock.title = t("task.lock_icon_title");
    lock.textContent = "\u{1F512}";
    title.appendChild(lock);
  }
  const titleText = document.createElement("span");
  titleText.textContent = task.title;
  title.appendChild(titleText);
  top.appendChild(title);

  const time = document.createElement("span");
  time.className = "task-row-time";
  time.textContent = formatShortTime(task.updated_at);
  top.appendChild(time);

  row.appendChild(top);

  const bottom = document.createElement("div");
  bottom.className = "task-row-bottom";

  const snippet = document.createElement("div");
  snippet.className = "task-row-snippet";
  snippet.textContent = task.snippet || "";
  bottom.appendChild(snippet);

  const meta = document.createElement("div");
  meta.className = "task-row-meta";

  if (task.project_name) {
    const pill = document.createElement("span");
    pill.className = "project-pill";
    pill.textContent = task.project_name;
    meta.appendChild(pill);
  }

  const sources = task.sources && task.sources.length ? [...new Set(task.sources)] : [];
  const srcIcon = document.createElement("span");
  srcIcon.className = "source-icon";
  srcIcon.title = sources.map(sourceLabel).join(", ") || t("task.unknown_source");
  srcIcon.textContent = sources.length ? sourceIcon(sources[0]) : "●";
  meta.appendChild(srcIcon);

  if (task.new_count > 0) {
    const badge = document.createElement("span");
    badge.className = "new-badge";
    badge.textContent = t("inbox.new_count", { count: task.new_count });
    meta.appendChild(badge);
  }

  bottom.appendChild(meta);
  row.appendChild(bottom);

  row.addEventListener("click", () => openTask(task.id));
  return row;
}

function updateSelectionHighlight() {
  el.inboxList.querySelectorAll(".task-row").forEach((r) => {
    r.classList.toggle("selected", r.dataset.id === state.selectedTaskId);
  });
}

function scrollSelectedIntoView() {
  if (!state.selectedTaskId) return;
  const row = el.inboxList.querySelector(`.task-row[data-id="${cssEscape(state.selectedTaskId)}"]`);
  if (row) row.scrollIntoView({ block: "nearest" });
}

function cssEscape(s) {
  return window.CSS && CSS.escape ? CSS.escape(s) : s.replace(/"/g, '\\"');
}

function renderInboxList() {
  const scrollTop = el.inboxList.scrollTop;
  const filtered = applySearchFilter(state.tasks);
  const sections = bucketize(filtered);
  el.inboxList.innerHTML = "";
  state.visibleOrder = [];

  const sectionDefs = [
    ["red", t("inbox.section_urgent")],
    ["yellow", t("inbox.section_today")],
    ["green", t("inbox.section_later")],
  ];
  let any = false;
  for (const [key, label] of sectionDefs) {
    const list = sections[key];
    if (!list.length) continue;
    any = true;
    const header = document.createElement("div");
    header.className = "inbox-section-label";
    header.textContent = t("inbox.section_count", { label, count: list.length });
    el.inboxList.appendChild(header);
    for (const task of list) {
      el.inboxList.appendChild(buildTaskRow(task));
      state.visibleOrder.push(task.id);
    }
  }
  if (!any) {
    const p = document.createElement("p");
    p.className = "empty-hint";
    p.textContent = state.tasks.length === 0 ? t("inbox.no_open_tasks") : t("inbox.no_search_match");
    el.inboxList.appendChild(p);
  }

  if (!state.visibleOrder.includes(state.selectedTaskId)) {
    state.selectedTaskId = state.visibleOrder[0] || null;
  }
  el.inboxList.scrollTop = scrollTop;
  updateSelectionHighlight();
}

async function refreshTasks() {
  const tasks = await getJSON("/api/tasks");
  for (const t of tasks) state.tasksById.set(t.id, t);
  state.tasks = tasks;
  if (state.scene === "inbox") renderInboxList();
  return tasks;
}

function moveSelection(delta) {
  if (!state.visibleOrder.length) return;
  let idx = state.visibleOrder.indexOf(state.selectedTaskId);
  idx = idx === -1 ? 0 : Math.min(Math.max(idx + delta, 0), state.visibleOrder.length - 1);
  state.selectedTaskId = state.visibleOrder[idx];
  updateSelectionHighlight();
  scrollSelectedIntoView();
}

async function markTaskDone(taskId) {
  try {
    await postJSON(`/api/tasks/${encodeURIComponent(taskId)}/done`, {});
  } catch (err) {
    showToast(t("inbox.mark_done_failed_toast", { error: err.message }));
    return;
  }
  const idx = state.visibleOrder.indexOf(taskId);
  const row = el.inboxList.querySelector(`.task-row[data-id="${cssEscape(taskId)}"]`);
  if (row) row.classList.add("removing");

  if (state.selectedTaskId === taskId) {
    state.selectedTaskId = state.visibleOrder[idx + 1] || state.visibleOrder[idx - 1] || null;
  }
  state.tasks = state.tasks.filter((t) => t.id !== taskId);
  state.tasksById.delete(taskId);

  setTimeout(() => {
    if (state.scene === "inbox") renderInboxList();
  }, 160);
}

// --- Scene transitions -----------------------------------------------------

function showInboxScene() {
  stopActiveRecordingIfAny();
  state.scene = "inbox";
  state.currentTaskId = null;
  el.sceneInbox.hidden = false;
  el.sceneTask.hidden = true;
  renderInboxList();
}

async function openTask(taskId) {
  state.scene = "task";
  state.currentTaskId = taskId;
  state.selectedTaskId = taskId;
  el.sceneInbox.hidden = true;
  el.sceneTask.hidden = false;
  await loadTaskDetail(taskId);
}

el.backBtn.addEventListener("click", showInboxScene);

// --- Scene 2: task header (meta, project control, claude-mode control) -------

function renderTaskMeta(task) {
  el.taskMeta.innerHTML = "";
  const chips = [
    t("task.meta_urgency", { value: task.urgency }),
    t("task.meta_importance", { value: task.importance }),
    task.environment,
    task.category,
    task.priority_source === "manual" ? t("task.meta_priority_manual") : t("task.meta_priority_auto"),
  ];
  if (task.clients_affected && task.clients_affected.length) {
    chips.push(t("task.meta_clients_affected", { list: task.clients_affected.join(", ") }));
  }
  for (const c of chips) {
    const span = document.createElement("span");
    span.className = "chip";
    span.textContent = c;
    el.taskMeta.appendChild(span);
  }
  if (task.requires_user_decision) {
    const span = document.createElement("span");
    span.className = "chip chip-needs-you";
    span.textContent = t("task.meta_needs_decision");
    span.title = t("task.meta_needs_decision_title");
    el.taskMeta.appendChild(span);
  }
}

// --- auto-closed badge (vacation mode, SPEC.md) -----------------------------
//
// Impossible-to-miss by design (CLAUDE.md: an automatic status change must
// be visible and reversible, never a silent disappearance): a task the
// vacation-mode auto-close pipeline closed on its own always shows this
// banner with a one-click Reopen, right above the timeline.

function renderAutoClosedBanner(task) {
  if (!task.auto_closed_reason) {
    el.autoClosedBanner.hidden = true;
    return;
  }
  el.autoClosedBanner.hidden = false;
  // NOTE (out-of-scope Python string, not fixed here): task.auto_closed_reason
  // is composed server-side in main.py's `_maybe_auto_close_task` (a fixed
  // English f-string) and passed through untranslated -- only the wrapper
  // phrase around it is localized.
  el.autoClosedText.textContent = t("task.auto_closed_prefix", { reason: task.auto_closed_reason });
}

el.reopenBtn.addEventListener("click", async () => {
  if (!state.currentTaskId) return;
  try {
    await postJSON(`/api/tasks/${encodeURIComponent(state.currentTaskId)}/reopen`, {});
  } catch (err) {
    showToast(t("task.reopen_failed_toast", { error: err.message }));
    return;
  }
  showToast(t("task.reopen_success_toast"));
  await loadTaskDetail(state.currentTaskId);
  refreshTasks().catch(() => {});
});

async function loadProjectSuggestion(taskId, container) {
  let suggestion;
  try {
    suggestion = await getJSON(`/api/tasks/${encodeURIComponent(taskId)}/project_suggestion`);
  } catch {
    return; // endpoint may not be live yet, or genuinely no suggestion — fail silently
  }
  if (!suggestion) return;
  const name = suggestion.name || suggestion.project_name || suggestion.project_id;
  const projectId = suggestion.project_id ?? suggestion.id;
  const hint = document.createElement("span");
  hint.className = "inline-suggestion";
  hint.textContent = t("task.project_suggestion_hint", { name });
  const accept = document.createElement("button");
  accept.type = "button";
  accept.className = "link-btn";
  accept.textContent = t("common.accept");
  accept.addEventListener("click", () => assignProject(taskId, projectId));
  hint.appendChild(accept);
  container.appendChild(hint);
}

async function assignProject(taskId, projectId) {
  let result;
  try {
    result = await postJSON(`/api/tasks/${encodeURIComponent(taskId)}/project`, { project_id: projectId });
  } catch (err) {
    showToast(t("task.project_set_failed_toast", { error: err.message }));
    return;
  }
  if (result && result.session_restart_required) {
    const ok = await showConfirm(
      t("task.project_restart_confirm"),
      { confirmLabel: t("task.project_restart_confirm_yes"), cancelLabel: t("task.project_restart_confirm_no") }
    );
    if (ok) {
      try {
        await postJSON(`/api/tasks/${encodeURIComponent(taskId)}/restart_session`, {});
        showToast(t("task.project_restart_success_toast"));
      } catch (err) {
        showToast(t("task.project_restart_failed_toast", { error: err.message }));
      }
    }
  }
  if (state.currentTaskId === taskId) await loadTaskDetail(taskId);
  refreshTasks().catch(() => {});
}

async function toggleProjectDropdown(e, task) {
  e.stopPropagation();
  const wasOpenForThis = state.openPopover && state.openPopover.dataset.owner === "project";
  closeAllPopovers();
  if (wasOpenForThis) return;

  const popover = document.createElement("div");
  popover.className = "popover";
  popover.dataset.owner = "project";
  popover.textContent = t("task.project_loading");
  document.body.appendChild(popover);
  positionPopover(popover, e.currentTarget);
  state.openPopover = popover;

  let projects = [];
  try {
    projects = await getJSON("/api/projects");
  } catch (err) {
    popover.textContent = t("task.project_unavailable", { error: err.message });
    return;
  }
  popover.innerHTML = "";
  const noneOpt = document.createElement("button");
  noneOpt.type = "button";
  noneOpt.className = "popover-item";
  noneOpt.textContent = t("task.project_none");
  noneOpt.addEventListener("click", () => {
    closeAllPopovers();
    assignProject(task.id, null);
  });
  popover.appendChild(noneOpt);
  for (const p of projects) {
    const opt = document.createElement("button");
    opt.type = "button";
    opt.className = "popover-item" + (task.project_id === p.id ? " active" : "");
    opt.textContent = p.name;
    opt.addEventListener("click", () => {
      closeAllPopovers();
      assignProject(task.id, p.id);
    });
    popover.appendChild(opt);
  }
}

function renderProjectControl(task) {
  const container = el.projectControl;
  container.innerHTML = "";
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "chip-btn project-chip";
  btn.textContent = task.project_name || t("task.project_none");
  btn.addEventListener("click", (e) => toggleProjectDropdown(e, task));
  container.appendChild(btn);

  if (!task.project_name) {
    loadProjectSuggestion(task.id, container);
  }
}

async function toggleClaudeModeDropdown(e, task) {
  e.stopPropagation();
  const wasOpenForThis = state.openPopover && state.openPopover.dataset.owner === "claude_mode";
  closeAllPopovers();
  if (wasOpenForThis) return;

  const popover = document.createElement("div");
  popover.className = "popover";
  popover.dataset.owner = "claude_mode";
  document.body.appendChild(popover);
  positionPopover(popover, e.currentTarget);
  state.openPopover = popover;

  const modes = [
    ["auto", t("task.claude_mode_auto")],
    ["on_demand", t("task.claude_mode_on_demand")],
    ["private", t("task.claude_mode_private")],
  ];
  for (const [value, label] of modes) {
    const opt = document.createElement("button");
    opt.type = "button";
    opt.className = "popover-item" + (task.claude_mode === value ? " active" : "");
    opt.textContent = label;
    opt.addEventListener("click", async () => {
      closeAllPopovers();
      try {
        await postJSON(`/api/tasks/${encodeURIComponent(task.id)}/claude_mode`, { mode: value });
      } catch (err) {
        showToast(t("task.claude_mode_set_failed_toast", { error: err.message }));
        return;
      }
      if (state.currentTaskId === task.id) await loadTaskDetail(task.id);
      refreshTasks().catch(() => {});
    });
    popover.appendChild(opt);
  }
}

function renderClaudeModeControl(task) {
  const container = el.claudeModeControl;
  container.innerHTML = "";
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "chip-btn claude-mode-chip";
  btn.textContent = claudeModeLabel(task.claude_mode);
  btn.addEventListener("click", (e) => toggleClaudeModeDropdown(e, task));
  container.appendChild(btn);
}

// --- related tasks (SPEC.md §4.9: suggestion-only cross-channel correlation) -

async function loadRelated(taskId) {
  let related;
  try {
    related = await getJSON(`/api/tasks/${encodeURIComponent(taskId)}/related`);
  } catch {
    el.relatedSection.hidden = true;
    return;
  }
  renderRelated(taskId, related);
}

function renderRelated(taskId, related) {
  el.relatedList.innerHTML = "";
  el.relatedSection.hidden = related.length === 0;
  if (related.length === 0) return;

  for (const r of related) {
    const row = document.createElement("div");
    row.className = "related-item";

    const info = document.createElement("div");
    info.className = "related-info";
    const title = document.createElement("span");
    title.className = "related-title";
    title.textContent = r.title;
    info.appendChild(title);
    for (const ref of r.matched_refs) {
      const chip = document.createElement("span");
      chip.className = "chip ref-chip";
      chip.title = ref.ref_value;
      chip.textContent = ref.ref_type.replace(/_/g, " ");
      info.appendChild(chip);
    }
    row.appendChild(info);

    const actions = document.createElement("div");
    actions.className = "related-actions";

    const mergeBtn = document.createElement("button");
    mergeBtn.type = "button";
    mergeBtn.textContent = t("task.related_merge_button");
    mergeBtn.addEventListener("click", async () => {
      try {
        await postJSON(`/api/tasks/${encodeURIComponent(taskId)}/merge`, { other_task_id: r.task_id });
        showToast(t("task.related_merge_toast", { title: r.title }));
        await refreshTasks();
        await loadTaskDetail(taskId);
      } catch (err) {
        showToast(t("task.related_merge_failed_toast", { error: err.message }));
      }
    });
    actions.appendChild(mergeBtn);

    const dismissBtn = document.createElement("button");
    dismissBtn.type = "button";
    dismissBtn.className = "secondary";
    dismissBtn.textContent = t("task.related_not_related_button");
    dismissBtn.addEventListener("click", async () => {
      try {
        await postJSON(
          `/api/tasks/${encodeURIComponent(taskId)}/related/${encodeURIComponent(r.task_id)}/dismiss`,
          {}
        );
        await loadRelated(taskId);
      } catch (err) {
        showToast(t("task.related_dismiss_failed_toast", { error: err.message }));
      }
    });
    actions.appendChild(dismissBtn);

    row.appendChild(actions);
    el.relatedList.appendChild(row);
  }
}

// --- unified timeline: source messages + Claude turns, merge-sorted by ts ----

function renderAttachment(att) {
  if (att.kind === "audio" && att.url) {
    const wrap = document.createElement("div");
    wrap.className = "attachment attachment-audio";
    const audio = document.createElement("audio");
    audio.controls = true;
    audio.preload = "none";
    audio.src = att.url;
    wrap.appendChild(audio);
    return wrap;
  }
  const span = document.createElement("span");
  span.className = "attachment";
  if (att.kind === "audio") {
    // No playable URL surfaced yet for this attachment — fall back to a label.
    span.textContent = t("task.attachment_audio");
  } else if (att.kind === "image") {
    span.textContent = t("task.attachment_image");
  } else {
    span.textContent = t("task.attachment_file");
  }
  return span;
}

// --- reactions: interactive add/remove on source messages ------------------
//
// Contract (parallel backend stream): POST/DELETE /api/messages/{id}/reactions
// and GET /api/reactions/frequent?limit=6 for a quick-pick row. Claude turns
// never get a reaction picker — only real source messages do.

const COMMON_EMOJI = [
  "\u{1F44D}", "\u{1F44E}", "❤️", "\u{1F602}", "\u{1F62E}", "\u{1F622}",
  "\u{1F64F}", "\u{1F525}", "\u{1F389}", "\u{1F44F}", "✅", "❌",
  "\u{1F4AF}", "\u{1F680}", "\u{1F440}", "\u{1F914}", "\u{1F605}", "\u{1F60D}",
  "\u{1F64C}", "\u{1F4AA}", "⚠️", "\u{1F4CC}", "⏳", "\u{1F91D}",
];

async function getFrequentReactions() {
  if (state.frequentReactions) return state.frequentReactions;
  try {
    state.frequentReactions = await getJSON("/api/reactions/frequent?limit=6");
  } catch {
    state.frequentReactions = []; // endpoint not live yet, or genuinely none — degrade to the hardcoded list
  }
  return state.frequentReactions;
}

// The backend records every reaction added through this UI under a fixed
// local-author identity (`service.LOCAL_REACTION_AUTHOR = "me"`) — this is a
// single-user app, so that's a reliable, reload-proof way to tell "a
// reaction I added" apart from one mirrored from the source (a Slack
// collaborator's reaction, say), without guessing from a session-local Set.
const LOCAL_REACTION_AUTHOR = "me";

function isMineReaction(msg, emoji) {
  const entry = (msg.reactions || []).find((r) => r.emoji === emoji);
  return !!(entry && entry.authors && entry.authors.includes(LOCAL_REACTION_AUTHOR));
}

async function addReaction(msg, emoji, container) {
  closeAllPopovers();
  msg.reactions = msg.reactions || [];
  let entry = msg.reactions.find((r) => r.emoji === emoji);
  if (entry) {
    entry.count = (entry.count || 0) + 1;
    entry.authors = entry.authors || [];
    if (!entry.authors.includes(LOCAL_REACTION_AUTHOR)) entry.authors.push(LOCAL_REACTION_AUTHOR);
  } else {
    entry = { emoji, count: 1, authors: [LOCAL_REACTION_AUTHOR] };
    msg.reactions.push(entry);
  }
  renderReactionsBlock(container, msg);
  try {
    await postJSON(`/api/messages/${encodeURIComponent(msg.id)}/reactions`, { emoji });
  } catch (err) {
    entry.count -= 1;
    entry.authors = (entry.authors || []).filter((a) => a !== LOCAL_REACTION_AUTHOR);
    if (entry.count <= 0) msg.reactions = msg.reactions.filter((r) => r !== entry);
    renderReactionsBlock(container, msg);
    showToast(t("task.reaction_add_failed_toast", { error: err.message }));
  }
}

async function removeReaction(msg, emoji, container) {
  closeAllPopovers();
  const entry = (msg.reactions || []).find((r) => r.emoji === emoji);
  if (entry) {
    entry.count -= 1;
    entry.authors = (entry.authors || []).filter((a) => a !== LOCAL_REACTION_AUTHOR);
    if (entry.count <= 0) msg.reactions = msg.reactions.filter((r) => r !== entry);
  }
  renderReactionsBlock(container, msg);
  try {
    await deleteJSON(`/api/messages/${encodeURIComponent(msg.id)}/reactions/${encodeURIComponent(emoji)}`);
  } catch (err) {
    // revert
    msg.reactions = msg.reactions || [];
    let back = msg.reactions.find((r) => r.emoji === emoji);
    if (back) {
      back.count += 1;
      back.authors = back.authors || [];
      if (!back.authors.includes(LOCAL_REACTION_AUTHOR)) back.authors.push(LOCAL_REACTION_AUTHOR);
    } else {
      msg.reactions.push({ emoji, count: 1, authors: [LOCAL_REACTION_AUTHOR] });
    }
    renderReactionsBlock(container, msg);
    showToast(t("task.reaction_remove_failed_toast", { error: err.message }));
  }
}

function buildEmojiButton(emoji, msg, container) {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "emoji-btn";
  btn.textContent = emoji;
  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    if (isMineReaction(msg, emoji)) removeReaction(msg, emoji, container);
    else addReaction(msg, emoji, container);
  });
  return btn;
}

function renderReactionPickerContents(popover, msg, container, frequent, expanded) {
  popover.innerHTML = "";
  const row = document.createElement("div");
  row.className = "emoji-row";
  const quickList = frequent.length ? frequent.map((f) => f.emoji) : COMMON_EMOJI.slice(0, 6);
  for (const emoji of quickList) row.appendChild(buildEmojiButton(emoji, msg, container));
  popover.appendChild(row);

  if (!expanded) {
    const moreBtn = document.createElement("button");
    moreBtn.type = "button";
    moreBtn.className = "popover-item more-btn";
    moreBtn.textContent = t("common.more");
    moreBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      renderReactionPickerContents(popover, msg, container, frequent, true);
    });
    popover.appendChild(moreBtn);
  } else {
    const grid = document.createElement("div");
    grid.className = "emoji-grid";
    for (const emoji of COMMON_EMOJI) grid.appendChild(buildEmojiButton(emoji, msg, container));
    popover.appendChild(grid);
  }
}

async function openReactionPicker(e, msg, container) {
  e.stopPropagation();
  const owner = `reaction-${msg.id}`;
  const wasOpenForThis = state.openPopover && state.openPopover.dataset.owner === owner;
  closeAllPopovers();
  if (wasOpenForThis) return;

  const popover = document.createElement("div");
  popover.className = "popover reaction-popover";
  popover.dataset.owner = owner;
  popover.textContent = t("common.loading");
  document.body.appendChild(popover);
  positionPopover(popover, e.currentTarget);
  state.openPopover = popover;

  const frequent = await getFrequentReactions();
  // the picker may have been closed while the frequent-reactions fetch was in flight
  if (state.openPopover !== popover) return;
  renderReactionPickerContents(popover, msg, container, frequent, false);
}

function renderReactionsBlock(wrap, msg) {
  wrap.innerHTML = "";
  for (const r of msg.reactions || []) {
    const mine = isMineReaction(msg, r.emoji);
    const pill = document.createElement("button");
    pill.type = "button";
    pill.className = "reaction-pill" + (mine ? " mine" : "");
    pill.textContent = `${r.emoji} ${r.count}`;
    pill.title = mine
      ? t("task.reaction_remove_title")
      : r.authors && r.authors.length
      ? r.authors.join(", ")
      : "";
    if (mine) {
      pill.addEventListener("click", (e) => {
        e.stopPropagation();
        removeReaction(msg, r.emoji, wrap);
      });
    } else {
      pill.disabled = true; // not known to be ours — read-only, avoids guessing whose reaction we'd be deleting
    }
    wrap.appendChild(pill);
  }
  const addBtn = document.createElement("button");
  addBtn.type = "button";
  addBtn.className = "reaction-add-btn";
  addBtn.title = t("task.reaction_add_title");
  addBtn.setAttribute("aria-label", t("task.reaction_add_aria"));
  addBtn.textContent = "+";
  addBtn.addEventListener("click", (e) => openReactionPicker(e, msg, wrap));
  wrap.appendChild(addBtn);
}

function buildReactionsRow(msg) {
  const wrap = document.createElement("div");
  wrap.className = "reactions-row";
  renderReactionsBlock(wrap, msg);
  return wrap;
}

function buildMessageRow(msg, thread) {
  const row = document.createElement("div");
  row.className = "tl-message";

  const avatar = document.createElement("div");
  avatar.className = "avatar";
  avatar.style.background = avatarColor(msg.author_display || msg.author);
  avatar.textContent = initials(msg.author_display || msg.author);
  row.appendChild(avatar);

  const body = document.createElement("div");
  body.className = "tl-message-body";

  const head = document.createElement("div");
  head.className = "tl-message-head";

  const author = document.createElement("span");
  author.className = "tl-author";
  author.textContent = msg.author_display || msg.author;
  head.appendChild(author);

  const time = document.createElement("span");
  time.className = "tl-time";
  time.title = msg.ts;
  time.textContent = relativeTime(msg.ts);
  head.appendChild(time);

  const srcTag = document.createElement("span");
  srcTag.className = "tl-source";
  srcTag.title = sourceLabel(thread.source);
  srcTag.textContent = sourceIcon(thread.source);
  head.appendChild(srcTag);

  // Three-state indicator, kept subtle (a small dot, not a heavy label) but
  // never conflated — new-in-UI / seen-in-UI / read-in-source stay distinct.
  const stateDot = document.createElement("span");
  const stateClass = msg.new ? "state-new" : msg.read_in_source ? "state-read" : "state-seen";
  stateDot.className = `tl-state-dot ${stateClass}`;
  stateDot.title = msg.new
    ? t("task.state_new_title")
    : msg.read_in_source
    ? t("task.state_read_title")
    : t("task.state_seen_title");
  head.appendChild(stateDot);

  if (msg.deep_link) {
    const link = document.createElement("a");
    link.href = msg.deep_link;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.className = "tl-deep-link";
    link.title = t("task.deep_link_title");
    link.textContent = "↗";
    head.appendChild(link);
  }

  body.appendChild(head);

  const text = document.createElement("div");
  text.className = "tl-message-text";
  text.textContent = msg.text;
  body.appendChild(text);

  for (const att of msg.attachments || []) body.appendChild(renderAttachment(att));
  body.appendChild(buildReactionsRow(msg));

  row.appendChild(body);
  return row;
}

function buildTurnRow(turn) {
  const row = document.createElement("div");
  row.className = `tl-turn role-${turn.role}`;

  const head = document.createElement("div");
  head.className = "tl-turn-head";

  const label = document.createElement("span");
  label.className = "tl-turn-label";
  label.textContent = turn.role === "assistant" ? t("task.turn_assistant_label") : t("task.turn_user_label");
  head.appendChild(label);

  const time = document.createElement("span");
  time.className = "tl-time";
  time.title = turn.created_at;
  time.textContent = relativeTime(turn.created_at);
  head.appendChild(time);

  const originChip = document.createElement("span");
  originChip.className = "origin-chip";
  originChip.textContent = turn.origin === "daemon_batch" ? t("task.turn_origin_daemon") : t("task.turn_origin_interactive");
  head.appendChild(originChip);

  const rl = routeLabel(turn.route);
  if (rl) {
    const chip = document.createElement("span");
    chip.className = "route-chip";
    chip.textContent = rl;
    head.appendChild(chip);
  }

  if (turn.role === "assistant") {
    const speakBtn = document.createElement("button");
    speakBtn.type = "button";
    speakBtn.className = "icon-btn turn-speak-btn";
    speakBtn.title = t("task.turn_speak_title");
    speakBtn.setAttribute("aria-label", t("task.turn_speak_aria"));
    speakBtn.textContent = "\u{1F50A}";
    speakBtn.addEventListener("click", (e) => {
      e.stopPropagation();
      playVoiceReply(turn.content, speakBtn);
    });
    head.appendChild(speakBtn);
  }

  row.appendChild(head);

  const body = document.createElement("div");
  body.className = "tl-turn-body";
  body.innerHTML = renderMarkdownLite(turn.content);
  row.appendChild(body);

  return row;
}

function buildTimelineItems(threads, turns) {
  const items = [];
  for (const thread of threads) {
    for (const msg of thread.messages) {
      items.push({ kind: "message", ts: msg.ts, data: msg, thread });
    }
  }
  for (const turn of turns) {
    items.push({ kind: "turn", ts: turn.created_at, data: turn });
  }
  // ISO-8601 strings compare correctly lexicographically (SPEC.md's own
  // assumption for read_cursors — the same holds here).
  items.sort((a, b) => (a.ts < b.ts ? -1 : a.ts > b.ts ? 1 : 0));
  return items;
}

function renderTimeline() {
  const items = buildTimelineItems(state.currentThreads || [], state.currentTurns || []);
  // Reply-draft / voice / local-answer cards (all share the
  // `.reply-draft-card` base class) are ephemeral DOM nodes, not part of
  // `state.currentThreads`/`currentTurns` — a plain innerHTML wipe (e.g. from
  // pollForNewTurn re-rendering once a polled turn lands) would silently
  // delete whichever one the user is currently looking at. Detach and
  // reattach them at the end instead of losing them.
  const ephemeralCards = Array.from(el.timeline.querySelectorAll(".reply-draft-card"));
  el.timeline.innerHTML = "";
  if (!items.length && !ephemeralCards.length) {
    const p = document.createElement("p");
    p.className = "empty-hint";
    p.textContent = t("task.nothing_here_yet");
    el.timeline.appendChild(p);
    return;
  }
  for (const item of items) {
    el.timeline.appendChild(item.kind === "message" ? buildMessageRow(item.data, item.thread) : buildTurnRow(item.data));
  }
  for (const card of ephemeralCards) el.timeline.appendChild(card);
  el.timeline.scrollTop = el.timeline.scrollHeight;
}

async function loadTimeline(taskId, threads) {
  state.currentThreads = threads;
  let turns = [];
  try {
    const turnsResp = await getJSON(`/api/tasks/${encodeURIComponent(taskId)}/turns`);
    turns = turnsResp.turns;
  } catch (err) {
    console.error("failed to load turns", err);
  }
  state.currentTurns = turns;
  renderTimeline();
}

// --- reply draft card (inline in the timeline, never a silent send) ---------

function appendReplyDraftCard(result, originalText) {
  const card = document.createElement("div");
  card.className = "reply-draft-card";

  const label = document.createElement("div");
  label.className = "reply-draft-label";
  label.textContent = t("task.reply_draft_label", { id: result.outbox_id });
  card.appendChild(label);

  const textarea = document.createElement("textarea");
  textarea.className = "reply-draft-text";
  textarea.value = originalText;
  textarea.readOnly = true;
  card.appendChild(textarea);

  const actions = document.createElement("div");
  actions.className = "reply-draft-actions";

  const sendBtn = document.createElement("button");
  sendBtn.type = "button";
  sendBtn.textContent = t("common.send");
  sendBtn.addEventListener("click", () => {
    showToast(t("task.reply_send_not_wired_toast"));
  });

  let editing = false;
  const editBtn = document.createElement("button");
  editBtn.type = "button";
  editBtn.className = "secondary";
  editBtn.textContent = t("common.edit");
  editBtn.addEventListener("click", () => {
    editing = !editing;
    textarea.readOnly = !editing;
    editBtn.textContent = editing ? t("common.save") : t("common.edit");
    if (editing) textarea.focus();
  });

  const cancelBtn = document.createElement("button");
  cancelBtn.type = "button";
  cancelBtn.className = "secondary";
  cancelBtn.textContent = t("common.cancel");
  cancelBtn.addEventListener("click", () => card.remove());

  actions.appendChild(sendBtn);
  actions.appendChild(editBtn);
  actions.appendChild(cancelBtn);
  card.appendChild(actions);

  el.timeline.appendChild(card);
  el.timeline.scrollTop = el.timeline.scrollHeight;
}

// --- voice reply playback (SPEC.md §9 "Outgoing voice", v2 TTS) ------------
//
// POST /api/tasks/{id}/voice_reply { text } -> audio bytes (or, if the
// backend settles on a JSON-with-URL shape instead, we handle that too).
// Gated server-side by a config flag; a 403 carries an explanatory message
// that must be surfaced honestly, not as a generic error.

async function playVoiceReply(text, btn) {
  if (!state.currentTaskId) return;
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = "…";
  try {
    const resp = await fetch(`/api/tasks/${encodeURIComponent(state.currentTaskId)}/voice_reply`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ text }),
    });
    if (resp.status === 403) {
      const body = await resp.json().catch(() => ({}));
      // body.detail (when present) is a Python-generated string from the
      // backend (out-of-scope Python string, not fixed here) -- only the
      // JS-side fallback is a translated UI-chrome string.
      showToast(body.detail || t("task.voice_reply_disabled_toast"));
      return;
    }
    if (!resp.ok) {
      const body = await resp.json().catch(() => ({}));
      throw new Error(body.detail || `${resp.status} ${resp.statusText}`);
    }
    const contentType = resp.headers.get("content-type") || "";
    let url;
    if (contentType.includes("application/json")) {
      const data = await resp.json();
      url = data.url || data.path;
      if (!url) throw new Error(t("task.voice_reply_no_url"));
    } else {
      const blob = await resp.blob();
      url = URL.createObjectURL(blob);
    }
    const audio = new Audio(url);
    await audio.play().catch(() => {
      showToast(t("task.voice_autoplay_blocked_toast"));
    });
  } catch (err) {
    showToast(t("task.voice_reply_failed_toast", { error: err.message }));
  } finally {
    btn.disabled = false;
    btn.textContent = original;
  }
}

// --- voice message recording (SPEC.md §9 "Outgoing voice", "voice as text") -
//
// Mic button records via MediaRecorder, uploads the blob to
// POST /api/tasks/{id}/voice_message, which transcribes + Gemma-polishes +
// routes it exactly like a typed turn would (reply / local_query /
// agent_task) and returns that routing result plus {transcript,
// polished_text}. We always show both, in an editable card, so nothing is a
// blind "you said X, done" — the user can see exactly what was captured and,
// if the polish is wrong, copy the corrected text into the main input and
// resend it as a fresh typed turn (a deliberate scope cut vs. a full
// separate edit-and-resend-audio flow).

let activeRecorder = null;
let recordedChunks = [];

function supportsRecording() {
  return (
    typeof MediaRecorder !== "undefined" &&
    navigator.mediaDevices &&
    typeof navigator.mediaDevices.getUserMedia === "function"
  );
}

function showVoiceStatus(text) {
  el.voiceStatus.textContent = text;
  el.voiceStatus.hidden = false;
}

function hideVoiceStatus() {
  el.voiceStatus.hidden = true;
  el.voiceStatus.textContent = "";
}

function stopActiveRecordingIfAny() {
  if (activeRecorder && activeRecorder.state === "recording") activeRecorder.stop();
}

async function toggleVoiceRecording() {
  if (!state.currentTaskId) return;
  if (activeRecorder && activeRecorder.state === "recording") {
    activeRecorder.stop(); // onstop below does the rest
    return;
  }
  if (!supportsRecording()) {
    showToast(t("task.mic_unsupported_toast"));
    return;
  }
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (err) {
    showToast(t("task.mic_denied_toast", { error: err.message }));
    return;
  }
  recordedChunks = [];
  let recorder;
  try {
    recorder = new MediaRecorder(stream);
  } catch (err) {
    stream.getTracks().forEach((tr) => tr.stop());
    showToast(t("task.mic_start_failed_toast", { error: err.message }));
    return;
  }
  recorder.addEventListener("dataavailable", (e) => {
    if (e.data && e.data.size > 0) recordedChunks.push(e.data);
  });
  recorder.addEventListener("stop", () => {
    stream.getTracks().forEach((tr) => tr.stop());
    el.micBtn.classList.remove("recording");
    el.micBtn.textContent = "\u{1F3A4}";
    el.micBtn.title = t("task.mic_record_title");
    const taskId = state.currentTaskId;
    const mimeType = recorder.mimeType || "audio/webm";
    const blob = new Blob(recordedChunks, { type: mimeType });
    activeRecorder = null;
    recordedChunks = [];
    if (!blob.size) {
      showToast(t("task.voice_no_audio"));
      return;
    }
    if (taskId) submitVoiceMessage(taskId, blob);
  });
  activeRecorder = recorder;
  recorder.start();
  el.micBtn.classList.add("recording");
  el.micBtn.textContent = "⏹️";
  el.micBtn.title = t("task.mic_stop_title");
}

function extensionForMime(mimeType) {
  if (mimeType.includes("ogg")) return "ogg";
  if (mimeType.includes("mp4")) return "m4a";
  if (mimeType.includes("wav")) return "wav";
  return "webm";
}

async function submitVoiceMessage(taskId, blob) {
  showVoiceStatus(t("task.voice_transcribing"));
  const form = new FormData();
  // Field name "file" matches the backend's `file: UploadFile = File(...)`
  // parameter on POST /api/tasks/{task_id}/voice_message.
  form.append("file", blob, `voice.${extensionForMime(blob.type)}`);

  let result;
  try {
    const resp = await fetch(`/api/tasks/${encodeURIComponent(taskId)}/voice_message`, {
      method: "POST",
      body: form,
    });
    if (!resp.ok) {
      const body = await resp.json().catch(() => ({}));
      throw new Error(body.detail || `${resp.status} ${resp.statusText}`);
    }
    result = await resp.json();
  } catch (err) {
    hideVoiceStatus();
    showToast(t("task.voice_failed_toast", { error: err.message }));
    return;
  }
  hideVoiceStatus();
  if (taskId !== state.currentTaskId) return; // navigated away while uploading

  const previousTurnCount = (state.currentTurns || []).length;
  appendVoiceCard(result);

  if (result.requires_confirmation) {
    // result.reason (when present) is a Python-generated string from the
    // backend (out-of-scope Python string, not fixed here) -- only the
    // JS-side fallback and button labels are translated.
    const ok = await showConfirm(result.reason || t("task.confirm_needs_confirmation_default"), {
      confirmLabel: t("task.confirm_send_anyway"),
      cancelLabel: t("common.cancel"),
    });
    if (ok) await sendTurn(taskId, result.polished_text || result.transcript || "", true);
    return;
  }
  if (result.routed === "agent_task") {
    showToast(t("task.voice_queued_toast"));
    pollForNewTurn(taskId, previousTurnCount);
  }
}

function appendVoiceCard(result) {
  const card = document.createElement("div");
  card.className = "reply-draft-card voice-card";

  const label = document.createElement("div");
  label.className = "reply-draft-label";
  const routeNote =
    result.routed === "reply"
      ? t("task.reply_draft_label", { id: result.outbox_id })
      : result.routed === "agent_task"
      ? t("task.voice_route_agent")
      : result.routed === "local_query"
      ? t("task.voice_route_local")
      : result.requires_confirmation
      ? t("task.voice_route_needs_confirm")
      : t("task.voice_route_default");
  label.textContent = t("task.voice_card_label", { route_note: routeNote });
  card.appendChild(label);

  const heardLabel = document.createElement("div");
  heardLabel.className = "voice-subhead";
  heardLabel.textContent = t("task.voice_heard_label");
  card.appendChild(heardLabel);
  const transcriptBox = document.createElement("div");
  transcriptBox.className = "voice-transcript";
  transcriptBox.textContent = result.transcript || t("task.voice_none_transcript");
  card.appendChild(transcriptBox);

  const polishedLabel = document.createElement("div");
  polishedLabel.className = "voice-subhead";
  polishedLabel.textContent = t("task.voice_polished_label");
  card.appendChild(polishedLabel);
  const polishedArea = document.createElement("textarea");
  polishedArea.className = "reply-draft-text";
  polishedArea.value = result.polished_text || result.transcript || "";
  card.appendChild(polishedArea);

  if (result.routed === "local_query" && result.answer) {
    const answerLabel = document.createElement("div");
    answerLabel.className = "voice-subhead";
    answerLabel.textContent = t("task.voice_answer_label");
    card.appendChild(answerLabel);
    const answerBody = document.createElement("div");
    answerBody.className = "tl-turn-body";
    answerBody.innerHTML = renderMarkdownLite(result.answer);
    card.appendChild(answerBody);
  }

  const actions = document.createElement("div");
  actions.className = "reply-draft-actions";

  if (result.routed === "reply") {
    const sendBtn = document.createElement("button");
    sendBtn.type = "button";
    sendBtn.textContent = t("common.send");
    sendBtn.addEventListener("click", () => {
      showToast(t("task.reply_send_not_wired_toast"));
    });
    actions.appendChild(sendBtn);
  }

  const editResendBtn = document.createElement("button");
  editResendBtn.type = "button";
  editResendBtn.className = "secondary";
  editResendBtn.textContent = t("task.edit_resend_button");
  editResendBtn.addEventListener("click", () => {
    el.chatInput.value = polishedArea.value;
    el.chatInput.focus();
    showToast(t("task.edit_resend_toast"));
  });
  actions.appendChild(editResendBtn);

  const dismissBtn = document.createElement("button");
  dismissBtn.type = "button";
  dismissBtn.className = "secondary";
  dismissBtn.textContent = t("common.dismiss");
  dismissBtn.addEventListener("click", () => card.remove());
  actions.appendChild(dismissBtn);

  card.appendChild(actions);
  el.timeline.appendChild(card);
  el.timeline.scrollTop = el.timeline.scrollHeight;
}

el.micBtn.addEventListener("click", toggleVoiceRecording);
if (!supportsRecording()) {
  el.micBtn.disabled = true;
  // Deferred until catalogues are loaded (this runs at script-parse time,
  // ahead of I18N.ready) so the title isn't set from an empty catalogue.
  I18N.ready.then(() => {
    el.micBtn.title = t("task.mic_unsupported_title");
  });
}

// --- task detail loading -------------------------------------------------------

async function loadTaskDetail(taskId) {
  el.taskTitle.textContent = t("task.loading");
  el.taskMeta.innerHTML = "";
  el.autoClosedBanner.hidden = true;
  el.projectControl.innerHTML = "";
  el.claudeModeControl.innerHTML = "";
  el.timeline.innerHTML = "";

  let detail;
  try {
    detail = await getJSON(`/api/tasks/${encodeURIComponent(taskId)}`);
  } catch (err) {
    el.taskTitle.textContent = t("task.failed_to_load");
    showToast(err.message);
    return;
  }

  const task = detail.task;
  el.taskTitle.textContent = (task.claude_mode === "private" ? "\u{1F512} " : "") + task.title;
  renderTaskMeta(task);
  renderAutoClosedBanner(task);
  renderProjectControl(task);
  renderClaudeModeControl(task);

  await loadRelated(taskId);
  await loadTimeline(taskId, detail.threads);

  // Mark seen AFTER rendering the pre-open state, so the "new" styling above
  // reflects what was actually new at open time (like any messenger) — this
  // never touches read_cursors, only the local seen_in_ui flag.
  try {
    await postJSON(`/api/tasks/${encodeURIComponent(taskId)}/seen`, {});
    await refreshTasks();
  } catch (err) {
    console.error("failed to mark task seen", err);
  }
}

el.doneBtn.addEventListener("click", async () => {
  if (!state.currentTaskId) return;
  await markTaskDone(state.currentTaskId);
  showInboxScene();
});

// --- chat input ---------------------------------------------------------------
//
// The router (Gemma) decides reply / local_query / agent_task per message
// (SPEC.md §5) — this is never a direct "post to a channel" path. `reply`
// only ever creates an outbox draft, rendered as an inline preview card
// (Send/Edit/Cancel) — Send isn't wired to a real Sender yet, so it's an
// honest toast, never a fake success. `local_query` answers instantly from
// local context (never touches Claude, never a `turns` row) and is shown as
// its own small inline card. `agent_task` runs a real Claude turn in the
// background; this polls for it to land and inserts it into the merged
// timeline (always at the end — it's always the newest item).

async function pollForNewTurn(taskId, previousCount, attemptsLeft = 15) {
  if (attemptsLeft <= 0 || taskId !== state.currentTaskId) return;
  await new Promise((resolve) => setTimeout(resolve, 2000));
  if (taskId !== state.currentTaskId) return;
  let turnsResp;
  try {
    turnsResp = await getJSON(`/api/tasks/${encodeURIComponent(taskId)}/turns`);
  } catch {
    return;
  }
  if (turnsResp.turns.length > previousCount) {
    state.currentTurns = turnsResp.turns;
    renderTimeline();
    return;
  }
  await pollForNewTurn(taskId, previousCount, attemptsLeft - 1);
}

async function sendTurn(taskId, text, confirmPrivate) {
  const previousTurnCount = (state.currentTurns || []).length;
  const body = confirmPrivate ? { text, confirm_private: true } : { text };
  let result;
  try {
    result = await postJSON(`/api/tasks/${encodeURIComponent(taskId)}/turns`, body);
  } catch (err) {
    // e.g. the agent layer not being wired at all (501) — surfaced plainly,
    // never a fake success.
    showToast(t("task.not_sent_toast", { error: err.message }));
    return;
  }

  if (result.routed === "agent_task" && result.requires_confirmation) {
    // result.reason (when present) is a Python-generated string from the
    // backend (out-of-scope Python string, not fixed here) -- only the
    // JS-side fallback and button labels are translated.
    const ok = await showConfirm(result.reason || t("task.confirm_needs_confirmation_default"), {
      confirmLabel: t("task.confirm_send_anyway"),
      cancelLabel: t("common.cancel"),
    });
    if (ok) await sendTurn(taskId, text, true);
    return;
  }

  if (result.routed === "agent_task") {
    showToast(t("task.voice_queued_toast"));
    pollForNewTurn(taskId, previousTurnCount);
  } else if (result.routed === "reply") {
    appendReplyDraftCard(result, text);
  } else if (result.routed === "local_query") {
    appendLocalAnswerCard(result);
  }
}

// A local_query answer never touches Claude and isn't a `turns` row — it's
// rendered as its own small inline card (like the reply-draft card) so the
// answer is actually visible, not silently dropped.
function appendLocalAnswerCard(result) {
  const card = document.createElement("div");
  card.className = "reply-draft-card local-answer-card";

  const label = document.createElement("div");
  label.className = "reply-draft-label";
  label.textContent = t("task.local_answer_label");
  card.appendChild(label);

  const body = document.createElement("div");
  body.className = "tl-turn-body";
  body.innerHTML = renderMarkdownLite(result.answer || t("task.local_answer_none"));
  card.appendChild(body);

  const actions = document.createElement("div");
  actions.className = "reply-draft-actions";
  const dismissBtn = document.createElement("button");
  dismissBtn.type = "button";
  dismissBtn.className = "secondary";
  dismissBtn.textContent = t("common.dismiss");
  dismissBtn.addEventListener("click", () => card.remove());
  actions.appendChild(dismissBtn);
  card.appendChild(actions);

  el.timeline.appendChild(card);
  el.timeline.scrollTop = el.timeline.scrollHeight;
}

el.chatForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (!state.currentTaskId) return;
  const text = el.chatInput.value.trim();
  if (!text) return;
  const taskId = state.currentTaskId;
  el.chatInput.value = "";
  await sendTurn(taskId, text, false);
});

// --- search -----------------------------------------------------------------

el.searchInput.addEventListener("input", (e) => {
  state.searchQuery = e.target.value;
  renderInboxList();
});

// --- keyboard shortcuts --------------------------------------------------------
//
// j/k (or arrows) move the highlighted row; Enter opens it; e marks it done;
// / or Cmd/Ctrl+K focuses search; Esc backs out (closes a popover, blurs
// search, or returns from Scene 2 to the inbox).

document.addEventListener("keydown", (e) => {
  const tag = document.activeElement && document.activeElement.tagName;
  const inTextInput = tag === "INPUT" || tag === "TEXTAREA";

  if (e.key.toLowerCase() === "k" && (e.metaKey || e.ctrlKey)) {
    e.preventDefault();
    if (state.scene === "inbox") el.searchInput.focus();
    return;
  }

  if (e.key === "Escape") {
    if (state.openPopover) {
      closeAllPopovers();
      return;
    }
    if (document.activeElement === el.searchInput) {
      el.searchInput.blur();
      return;
    }
    if (state.scene === "task") {
      showInboxScene();
    }
    return;
  }

  if (inTextInput) return; // let typing happen; no shortcuts fire while typing

  if (state.scene !== "inbox") return;

  if (e.key === "j" || e.key === "ArrowDown") {
    e.preventDefault();
    moveSelection(1);
  } else if (e.key === "k" || e.key === "ArrowUp") {
    e.preventDefault();
    moveSelection(-1);
  } else if (e.key === "Enter") {
    if (state.selectedTaskId) openTask(state.selectedTaskId);
  } else if (e.key === "e") {
    if (state.selectedTaskId) markTaskDone(state.selectedTaskId);
  } else if (e.key === "/") {
    e.preventDefault();
    el.searchInput.focus();
  }
});

// --- desktop notifications ------------------------------------------------------

function requestNotificationPermission() {
  if ("Notification" in window && Notification.permission === "default") {
    Notification.requestPermission();
  }
}

function crossesUrgencyThreshold(info) {
  const { urgency_threshold, prod_action_required_always_notifies } = state.notifyConfig;
  if (info.urgency >= urgency_threshold) return true;
  if (
    prod_action_required_always_notifies &&
    info.environment === "prod" &&
    (info.category === "incident" || info.category === "action_required")
  ) {
    return true;
  }
  return false;
}

function maybeNotify(taskId, info, isNewTask) {
  const previous = state.tasksById.get(taskId);
  const previousNewCount = previous ? previous.new_count : 0;
  const newCountIncreased = (info.new_count || 0) > previousNewCount;

  if (!isNewTask && !newCountIncreased) return; // nothing genuinely new to alert on

  // Vacation mode (SPEC.md): a muted project's routine notification signal
  // is suppressed regardless of urgency -- UNLESS this task explicitly
  // needs the user's own decision, which always still surfaces (muting
  // suppresses routine noise, never "someone is asking you directly").
  if (info.muted && !info.requires_user_decision) return;
  if (!crossesUrgencyThreshold(info)) return;

  const title = isNewTask ? t("inbox.notify_new_task_title") : t("inbox.notify_updated_title");
  const body = t("inbox.notify_body", { urgency: info.urgency, environment: info.environment, category: info.category });

  if ("Notification" in window && Notification.permission === "granted") {
    new Notification(title, { body, tag: `task-${taskId}` });
  } else {
    showToast(`${title}: ${body}`);
  }
}

// --- SSE live updates ----------------------------------------------------------

function connectEvents() {
  const es = new EventSource("/events");

  es.onopen = () => {
    el.connStatus.className = "conn-status conn-open";
    el.connStatus.title = t("inbox.conn_connected");
  };
  es.onerror = () => {
    el.connStatus.className = "conn-status conn-closed";
    el.connStatus.title = t("inbox.conn_disconnected");
  };

  es.onmessage = async (event) => {
    let data;
    try {
      data = JSON.parse(event.data);
    } catch {
      return;
    }
    if (data.type === "task_created" || data.type === "task_updated") {
      maybeNotify(data.task_id, data, data.type === "task_created");
    }
    // Simple and correct over surgical: re-fetch the task list on any change.
    await refreshTasks().catch(() => {});
    if (data.type === "task_removed" && data.task_id === state.currentTaskId) {
      showInboxScene();
      return;
    }
    if (data.type === "task_updated" && data.task_id === state.currentTaskId) {
      loadTaskDetail(state.currentTaskId).catch(() => {});
    }
  };
}

// --- boot ----------------------------------------------------------------------

async function boot() {
  await I18N.ready; // catalogues loaded (and locale resolved) before any render
  requestNotificationPermission();
  try {
    state.notifyConfig = await getJSON("/api/config").then((c) => c.notifications);
  } catch {
    // keep defaults
  }
  try {
    await refreshTasks();
  } catch (err) {
    el.inboxList.innerHTML = `<p class="empty-hint">${t("inbox.load_tasks_failed", { error: escapeHtml(err.message) })}</p>`;
  }
  connectEvents();
}

boot();
