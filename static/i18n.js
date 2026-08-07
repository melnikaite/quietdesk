"use strict";

/* quietdesk — tiny UI-chrome i18n helper (no build step, plain global script,
 * loaded before app.js/settings.js on both pages).
 *
 * IMPORTANT (CLAUDE.md's content-language rule): this helper translates UI
 * CHROME ONLY — buttons, labels, placeholders, toasts, tab names, empty-state
 * hints, status text, confirm-dialog copy, error banners. It must never be
 * used on content collected from an integration or produced by the LLM
 * (message bodies, thread/task titles, summaries, drafted replies, author
 * display names, project names/descriptions the user typed) — that content
 * stays exactly as collected/generated, in whatever language it's actually
 * in, full stop.
 *
 * Catalogues live at /static/locales/{locale}.json, grouped by UI area
 * (common/inbox/task/settings/...) with dotted keys inside each group. The
 * registry at /static/locales/registry.json lists which locale codes exist;
 * static/locales/en.json is the single fallback catalogue and (via
 * tests/test_locales.py) the source of truth for every other locale's key
 * set — see README.md's "Adding a UI locale" section.
 */

const I18N = {
  locale: "en",
  catalogue: null, // active locale's flattened dotted-key -> string map
  englishCatalogue: null, // en.json's flattened map, used as fallback
  ready: null, // Promise resolved once catalogue(s) are loaded
};

function flattenCatalogue(obj, prefix, out) {
  for (const [key, value] of Object.entries(obj)) {
    const path = prefix ? `${prefix}.${key}` : key;
    if (value !== null && typeof value === "object" && !Array.isArray(value)) {
      flattenCatalogue(value, path, out);
    } else {
      out[path] = value;
    }
  }
  return out;
}

async function fetchCatalogue(locale) {
  const resp = await fetch(`/static/locales/${encodeURIComponent(locale)}.json`);
  if (!resp.ok) throw new Error(`could not load locale catalogue: ${locale}`);
  return flattenCatalogue(await resp.json(), "", {});
}

// Sets <html lang="..."> to the active locale — called once the real locale
// is known (initially English, then updated to the server-persisted value).
function applyHtmlLang(locale) {
  if (typeof document !== "undefined" && document.documentElement) {
    document.documentElement.lang = locale;
  }
}

// The persisted setting (GET /api/config's `locale` field) is the single
// source of truth for which locale to render — there is no client-side
// guess to race it. We deliberately do NOT infer a starting locale from
// navigator.language: this is a UI-chrome preference the user sets
// explicitly in Settings, so it must win from the very first paint. If
// browser-language auto-detection is ever wanted, it belongs server-side,
// as the *initial default value* the `ui.locale` setting is created with
// (e.g. on first run) — not as a client-side override applied on every
// load, which would flash a guessed locale before flipping to the user's
// actual choice. Until the config answers, we render in English; that's
// safe because index.html/settings.html keep correct English text and
// attribute values inline alongside the data-i18n markers, so the
// pre-catalogue first paint already shows English rather than blanks.
I18N.ready = (async () => {
  // English is always loaded — it's the universal fallback for missing keys,
  // and also today's initial-paint locale.
  const englishCatalogue = await fetchCatalogue("en").catch((err) => {
    console.warn("i18n: failed to load English catalogue", err);
    return {};
  });
  I18N.englishCatalogue = englishCatalogue;
  I18N.catalogue = englishCatalogue;
  applyHtmlLang(I18N.locale);
  applyStaticI18n(document);

  // Now resolve the real, server-persisted locale (source of truth).
  try {
    const config = await fetch("/api/config").then((r) => (r.ok ? r.json() : null));
    const serverLocale = config && config.locale;
    if (serverLocale && serverLocale !== I18N.locale) {
      I18N.locale = serverLocale;
      I18N.catalogue = serverLocale === "en" ? englishCatalogue : await fetchCatalogue(serverLocale).catch(() => englishCatalogue);
    } else if (serverLocale) {
      I18N.locale = serverLocale;
    }
  } catch {
    // GET /api/config unreachable — keep English.
  }
  applyHtmlLang(I18N.locale);
  applyStaticI18n(document);
})();

function humanizeKey(key) {
  const last = key.split(".").pop() || key;
  return last.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
}

function interpolate(template, params) {
  if (!params) return template;
  return template.replace(/\{(\w+)\}/g, (match, name) =>
    Object.prototype.hasOwnProperty.call(params, name) ? String(params[name]) : match
  );
}

/**
 * Translates a dotted-path key (e.g. "inbox.search_placeholder") using the
 * active locale, falling back to English, then to a humanized placeholder —
 * never `undefined`, an empty string, or the raw key.
 */
function t(key, params) {
  let value;
  if (I18N.catalogue && Object.prototype.hasOwnProperty.call(I18N.catalogue, key)) {
    value = I18N.catalogue[key];
  } else if (I18N.englishCatalogue && Object.prototype.hasOwnProperty.call(I18N.englishCatalogue, key)) {
    value = I18N.englishCatalogue[key];
  } else {
    console.warn(`i18n: missing key "${key}" in both active and English catalogues`);
    return `[[${humanizeKey(key)}]]`;
  }
  return interpolate(String(value), params);
}

/**
 * Walks `root` for data-i18n / data-i18n-{attr} markers and translates them
 * in place. Callable again after dynamic content is inserted (e.g. once a
 * fetched catalogue lands, or after re-rendering a section of the page).
 */
function applyStaticI18n(root) {
  const scope = root || document;
  scope.querySelectorAll("[data-i18n]").forEach((el) => {
    el.textContent = t(el.getAttribute("data-i18n"));
  });
  scope.querySelectorAll("[data-i18n-placeholder]").forEach((el) => {
    el.setAttribute("placeholder", t(el.getAttribute("data-i18n-placeholder")));
  });
  scope.querySelectorAll("[data-i18n-title]").forEach((el) => {
    el.setAttribute("title", t(el.getAttribute("data-i18n-title")));
  });
  scope.querySelectorAll("[data-i18n-aria-label]").forEach((el) => {
    el.setAttribute("aria-label", t(el.getAttribute("data-i18n-aria-label")));
  });
}

// Exposed globals — both app.js and settings.js are plain (non-module)
// scripts loaded after this one, so `t`/`applyStaticI18n` are already
// callable as bare identifiers; attaching them to `window` too keeps them
// reachable from inline handlers / future modules without imports.
window.t = t;
window.applyStaticI18n = applyStaticI18n;
window.I18N = I18N;
