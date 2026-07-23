"""Dynamic plugin loader (SPEC.md §12).

Collectors and senders are loaded from a manifest (`*.plugin.yaml`), never
imported directly by name from calling code — this is what lets a built-in
collector (`src/quietdesk/collectors/*.plugin.yaml`) and a later
user-dropped plugin (`~/.quietdesk/plugins/*/*.plugin.yaml`) go through the
exact same code path (SPEC.md: "Built-in collectors load through the exact
same mechanism as user-added ones, so the loader path is always exercised").

Construction convention (load-bearing, read this before adding a collector)
----------------------------------------------------------------------------
`instantiate_collector` constructs a collector as
``cls(**json.loads(source_row["config_json"]))`` — no adapter layer in
between. This only works because every collector's `__init__` accepts its
config as plain keyword arguments whose names exactly match what's stored in
`sources.config_json` (e.g. `SlackCollector(token=..., channel_ids=...)`,
`TelegramCollector(api_id=..., api_hash=..., session_path=..., dialog_ids=...)`).
This is true by convention today (see `collectors/base.py`'s module
docstring: "declares its required secrets as explicit constructor
parameters"), not enforced by a shared schema — if a future collector's
constructor kwargs ever drift from its own `config_json` shape, construction
fails loudly (see below), it does not silently misconfigure the collector.
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import json
import logging
import sys
import uuid
from pathlib import Path
from types import ModuleType

import yaml

import aiosqlite

from quietdesk.config import AppConfig
from quietdesk.models import Collector, PluginManifest, Sender, SourceIdentity

logger = logging.getLogger(__name__)


class PluginLoadError(RuntimeError):
    """Raised when a manifest can't be turned into a working collector/sender
    instance — missing module wiring, an import failure, or a constructor
    call that doesn't match the source's `config_json`. Always raised loudly
    (never swallowed here); the caller (the daemon poll loop) is expected to
    catch this *per source* and continue polling the others, per SPEC.md's
    "one bad source must never take down polling for the others"."""


def discover_manifests(search_dirs: list[Path]) -> list[tuple[Path, PluginManifest]]:
    """Scan each directory (recursively) for `*.plugin.yaml` files and parse
    them into `PluginManifest`s.

    Built-in collectors ship their manifest alongside their code
    (`src/quietdesk/collectors/*.plugin.yaml`); user plugins are expected
    under `~/.quietdesk/plugins/<name>/plugin.yaml` (or any nested layout —
    this walks the whole tree via `**/*.plugin.yaml`). A manifest that fails
    to parse (bad YAML, fields that don't match `PluginManifest`) is skipped
    with a logged warning rather than aborting the whole scan — one broken
    user-dropped manifest must never prevent the built-ins (or other user
    plugins) from loading.
    """
    results: list[tuple[Path, PluginManifest]] = []
    for search_dir in search_dirs:
        if not search_dir.exists():
            continue
        for path in sorted(search_dir.glob("**/*.plugin.yaml")):
            try:
                data = yaml.safe_load(path.read_text()) or {}
                manifest = PluginManifest(**data)
            except Exception:  # noqa: BLE001 - a bad manifest must never abort the scan
                logger.warning("failed to parse plugin manifest %s; skipping", path, exc_info=True)
                continue
            results.append((path, manifest))
    return results


def _looks_like_filesystem_path(module_path: str) -> bool:
    """Heuristic: a dotted module name never contains a path separator or a
    `.py` suffix, and a real dotted import target is (almost) never an
    absolute/relative filesystem path. Used only as a *fallback* trigger —
    `load_collector_class` always tries the dotted import first."""
    return (
        "/" in module_path
        or "\\" in module_path
        or module_path.endswith(".py")
        or Path(module_path).is_absolute()
    )


def _load_module_from_file(file_path: str) -> ModuleType:
    path = Path(file_path).expanduser().resolve()
    if not path.exists():
        raise PluginLoadError(f"plugin module file not found: {path}")
    # A unique-per-load module name avoids colliding with an unrelated module
    # of the same filename already in sys.modules (two different user
    # plugins could both be named `collector.py` in different directories).
    module_name = f"quietdesk_plugin_{path.stem}_{uuid.uuid4().hex[:8]}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise PluginLoadError(f"could not load a module spec from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        del sys.modules[module_name]
        raise PluginLoadError(f"error executing plugin module {path}: {exc}") from exc
    return module


def load_collector_class(module_path: str, class_name: str) -> type:
    """Load and return the class named `class_name` from `module_path`.

    `module_path` is normally an importable dotted path for a built-in
    collector (e.g. ``"quietdesk.collectors.slack"``). For a user plugin
    dropped as a bare `.py` file outside the `quietdesk` package (not an
    installed/importable module), it's instead a filesystem path — dotted
    import first, filesystem loading (`importlib.util.spec_from_file_location`)
    as the fallback, triggered only when the dotted import fails AND the
    given path looks like a filesystem path rather than a dotted module name.
    """
    try:
        module: ModuleType = importlib.import_module(module_path)
    except ImportError:
        if _looks_like_filesystem_path(module_path):
            module = _load_module_from_file(module_path)
        else:
            raise PluginLoadError(f"could not import module {module_path!r}") from None

    try:
        return getattr(module, class_name)
    except AttributeError as exc:
        raise PluginLoadError(
            f"module {module_path!r} has no attribute {class_name!r}"
        ) from exc


def instantiate_collector(
    manifest: PluginManifest,
    source_row: dict,
    *,
    conn: aiosqlite.Connection | None = None,
    identity: SourceIdentity | None = None,
) -> Collector:
    """Build a live `Collector` for one `sources` table row.

    `source_row` needs `id`, `kind`, and `config_json` (a JSON object whose
    keys must exactly match the collector's constructor kwargs — see this
    module's docstring). Raises `PluginLoadError` for anything wrong with
    the manifest/loading itself; a collector constructor that raises its own
    `CredentialError` (missing secret) is left to propagate as-is, since
    that's already a clear, specific, actionable error on its own.

    `conn`: an optional live DB connection, passed through as a `conn=`
    constructor kwarg ONLY when the collector's `__init__` actually declares
    one (checked via `inspect.signature` — `config_json` can never carry a
    live connection, so there's no key-collision risk). Slack/Telegram use
    this for a persistent mention-resolution cache backed by the `contacts`
    table; a collector with no `conn` parameter is entirely unaffected.

    `identity`: same mechanism, for a pre-resolved `SourceIdentity` (see
    `main._poll_once`, which resolves `whoami()` once per source and
    persists it to `sources.identity_json` rather than letting each
    freshly-instantiated collector re-resolve it every poll). A collector
    with no `identity` parameter (or one whose manifest has no `identity`
    capability at all) is entirely unaffected.
    """
    if not manifest.collector_module or not manifest.collector_class:
        raise PluginLoadError(
            f"manifest {manifest.name!r} has no collector_module/collector_class "
            "configured — cannot instantiate a collector from it."
        )

    cls = load_collector_class(manifest.collector_module, manifest.collector_class)

    try:
        raw_config = json.loads(source_row["config_json"])
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise PluginLoadError(
            f"source {source_row.get('id')!r}: config_json is missing or not valid JSON: {exc}"
        ) from exc
    if not isinstance(raw_config, dict):
        raise PluginLoadError(
            f"source {source_row.get('id')!r}: config_json must decode to a JSON object, "
            f"got {type(raw_config).__name__}"
        )

    init_params = inspect.signature(cls.__init__).parameters
    if conn is not None and "conn" in init_params:
        raw_config = {**raw_config, "conn": conn}
    if identity is not None and "identity" in init_params:
        raw_config = {**raw_config, "identity": identity}

    try:
        return cls(**raw_config)
    except TypeError as exc:
        raise PluginLoadError(
            f"failed to construct {manifest.collector_class} for source "
            f"{source_row.get('id')!r}: constructor kwargs in config_json "
            f"({sorted(raw_config)}) don't match {manifest.collector_class}.__init__: {exc}"
        ) from exc


def instantiate_sender(manifest: PluginManifest, source_row: dict) -> Sender:
    """`instantiate_collector`'s mirror for the outbound side: builds a live
    `Sender` for one `sources` row from its manifest's `sender_module`/
    `sender_class`. Same construction convention (plain kwargs from
    `config_json`), same `PluginLoadError` on any mismatch. Not every source
    has a sender (e.g. mail-only "read" collectors might not, or a manifest
    genuinely has nothing configured yet) -- callers should treat a missing
    `sender_module`/`sender_class` as "no sender for this source" and skip
    it, not as an error; this function only raises once a caller has already
    decided a sender SHOULD exist and it doesn't build cleanly."""
    if not manifest.sender_module or not manifest.sender_class:
        raise PluginLoadError(
            f"manifest {manifest.name!r} has no sender_module/sender_class configured "
            "-- cannot instantiate a sender from it."
        )

    cls = load_collector_class(manifest.sender_module, manifest.sender_class)

    try:
        raw_config = json.loads(source_row["config_json"])
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise PluginLoadError(
            f"source {source_row.get('id')!r}: config_json is missing or not valid JSON: {exc}"
        ) from exc
    if not isinstance(raw_config, dict):
        raise PluginLoadError(
            f"source {source_row.get('id')!r}: config_json must decode to a JSON object, "
            f"got {type(raw_config).__name__}"
        )

    try:
        return cls(**raw_config)
    except TypeError as exc:
        raise PluginLoadError(
            f"failed to construct {manifest.sender_class} for source "
            f"{source_row.get('id')!r}: constructor kwargs in config_json "
            f"({sorted(raw_config)}) don't match {manifest.sender_class}.__init__: {exc}"
        ) from exc


async def build_sender_registry(
    conn: aiosqlite.Connection, config: AppConfig, search_dirs: list[Path]
) -> dict[str, Sender]:
    """Builds the `{sources.id: Sender}` registry `service.py`'s
    send_reply/mark_read/add_reaction/remove_reaction already expect
    (SPEC.md §11) -- called once at startup by both `main.py` (for the web
    app) and `mcp/server.py` (for MCP tools), so both share one construction
    path instead of duplicating the DB query + loader wiring.

    Skips (with a debug log, not an error) any enabled source whose manifest
    has no `sender_module`/`sender_class`, or whose sender fails to
    construct (e.g. a missing credential) -- one bad/incomplete source must
    never prevent the others from getting a working `Sender`. Callers that
    want to know *why* a specific source has no sender should check the
    `sources.status`/`last_error` columns the poll loop already maintains,
    not this function's return value.
    """
    manifests = discover_manifests(search_dirs)
    manifest_by_kind = {manifest.name: manifest for _, manifest in manifests}

    rows = await (await conn.execute("SELECT * FROM sources WHERE enabled = 1")).fetchall()

    registry: dict[str, Sender] = {}
    for row in rows:
        manifest = manifest_by_kind.get(row["kind"])
        if manifest is None or not manifest.sender_module or not manifest.sender_class:
            continue
        try:
            registry[row["id"]] = instantiate_sender(manifest, dict(row))
        except PluginLoadError as exc:
            logger.debug("no sender for source %s: %s", row["id"], exc)
    return registry
