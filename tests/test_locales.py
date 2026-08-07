"""Parity test for the UI locale catalogues (SPEC.md §8): every registered
locale's flattened key set must exactly match English's -- no missing keys
(a half-translated locale), no stray keys (a typo'd or orphaned one).

static/locales/registry.json is the single source of truth for which locale
codes exist, shared with the backend validation in
`quietdesk.web.app.ConfigPatchRequest`/`_registered_locale_codes` and with
static/i18n.js's locale picker -- nothing here duplicates that list.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
_LOCALES_DIR = _REPO_ROOT / "static" / "locales"


def _load_registry() -> list[dict[str, str]]:
    return json.loads((_LOCALES_DIR / "registry.json").read_text())


def _load_catalogue(code: str) -> dict[str, Any]:
    return json.loads((_LOCALES_DIR / f"{code}.json").read_text())


def _flatten_keys(obj: dict[str, Any], prefix: str = "") -> set[str]:
    keys: set[str] = set()
    for key, value in obj.items():
        path = f"{prefix}.{key}" if prefix else key
        if isinstance(value, dict):
            keys |= _flatten_keys(value, path)
        else:
            keys.add(path)
    return keys


def test_registry_lists_english_and_is_well_formed():
    registry = _load_registry()
    assert registry, "registry.json must list at least one locale"
    codes = [entry["code"] for entry in registry]
    assert "en" in codes
    assert len(codes) == len(set(codes)), "registry.json must not list a code twice"
    for entry in registry:
        assert set(entry.keys()) == {"code", "name"}


def test_every_registered_locale_has_a_matching_catalogue_file():
    for entry in _load_registry():
        code = entry["code"]
        assert (_LOCALES_DIR / f"{code}.json").exists(), (
            f"registry.json lists locale {code!r} but static/locales/{code}.json is missing"
        )


def test_every_registered_locale_has_exactly_englishs_key_set():
    english_keys = _flatten_keys(_load_catalogue("en"))
    assert english_keys, "en.json must not be empty"

    for entry in _load_registry():
        code = entry["code"]
        if code == "en":
            continue
        other_keys = _flatten_keys(_load_catalogue(code))
        missing = english_keys - other_keys
        extra = other_keys - english_keys
        assert not missing, f"locale {code!r} is missing keys: {sorted(missing)}"
        assert not extra, f"locale {code!r} has stray keys not in en.json: {sorted(extra)}"
