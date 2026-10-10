"""Bootstrap configuration.

This is deliberately narrow: low-level infra settings that rarely change and
don't warrant a UI (port, LLM endpoint, data directory). Per-source
credentials and settings live in the `sources` table and are managed from
the Settings UI (SPEC.md §8), not here.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_DATA_DIR = Path.home() / ".quietdesk"


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8400


class LLMConfig(BaseModel):
    base_url: str = "http://127.0.0.1:1240/v1"
    model: str = "qwen3-vl-8b-instruct"
    reasoning_effort: str = "none"
    """Part of the "stability kit" described in classify/llm_client.py -- see
    ~/.claude/new-project-conventions.md. Was mandatory for the original
    model, Gemma ("low" didn't help and anything higher burned the
    completion budget on hidden thinking). The project has since switched to
    qwen3-vl-8b-instruct, which has no thinking mode, so this is now a
    no-op for it -- across 42 live calls on qwen, the empty-`content`
    fallback to `reasoning_content` (also in llm_client.py) never triggered
    once, consistent with there being no hidden thinking to leak into that
    field. Kept anyway: it costs nothing, stays harmless, and guards against
    the same failure mode resurfacing on a future model swap."""
    api_key: SecretStr | None = None
    """SPEC.md §4: `base_url` need not be local -- any OpenAI-compatible
    endpoint works (a hosted provider, a shared team instance). When set,
    sent as `Authorization: Bearer <key>` (see classify/llm_client.py);
    `None` (the default, correct for an unauthenticated local LocalAI) omits
    the header entirely. `SecretStr` so a stray `repr(config)`/log line
    never leaks it. Set via `QUIETDESK_LLM__API_KEY` -- never write a real
    key into config.yaml/config.example.yaml (the latter is committed)."""
    timeout_seconds: float = 180.0
    """Whole-request HTTP timeout for calls to the local model (see
    classify/llm_client.py) -- this covers the *entire* request including
    server-side queue wait while LocalAI serializes behind another
    in-flight request, not just model generation time. LocalAI has no
    `parallel_requests` configured for this model, so an interactive call
    (router / local_query / compose) can end up queued behind whatever the
    daemon or any other process already has in flight; that queueing wait,
    not generation time, is why this needs headroom. Measured against the
    live server after switching from gemma to `qwen3-vl-8b-instruct`: 1.9x
    slower in aggregate, 2.7x slower on prose-generation paths specifically,
    with the single worst observed call at 26s (comfortably inside even the
    old 120s on generation time alone); classification itself is unaffected
    at ~1.0x since it only emits ~70 tokens of JSON. The default is raised
    to 180s from the old 120s for queueing headroom, not because generation
    itself got that much slower."""


class ClassificationConfig(BaseModel):
    char_budget: int = 12_000
    """SPEC.md §4.4: default pending the stream-B benchmark at 2.5k/10k/30k.
    Head+tail truncation only kicks in above this budget; most threads fit
    whole. `qwen3-vl-8b-instruct`'s context window is 32768 tokens (down from
    the previous model's 131072) -- measured against the live server, the
    realistic worst case (a 200-message thread truncated to this budget,
    plus a 40-client clients.yaml and 30 few-shot examples) comes to 6433
    tokens in English / 7805 tokens in Cyrillic, i.e. ~20-24% of the window,
    so 12000 chars stays a safe default even on the smaller model."""
    repair_attempts: int = 2
    clients_yaml_path: Path | None = None
    """SPEC.md §4.3: a static client->environment mapping fed to the local
    model as context on every classification call (see SPEC.md §4 point 3 for the
    intended shape). Not a strictly-parsed schema -- just a text blob read
    verbatim and appended to the prompt. `None` (the default) or a
    nonexistent path both resolve to an empty string, never an error --
    classification must keep working with no clients.yaml configured yet."""


class DaemonConfig(BaseModel):
    batch_turn_concurrency: int = 3
    batch_debounce_seconds: int = 300
    poll_interval_seconds: int = 60
    """Fixed interval between collector-poll iterations of the daemon's
    ingest -> classify -> task loop (main.py's daemon_poll_loop)."""
    ongoing_folder_enabled: bool = False
    """SPEC.md §8/§13 v2: the write-only `~/ongoing/` file projection. Off
    by default -- SPEC.md itself calls this a "possibly... secondary"
    feature to "leave as an option in config"."""
    self_review_interval_seconds: int | None = None
    """SPEC.md §6: how often the daemon poll loop (main.py's `_poll_once`)
    runs `classify.self_review.review_corrections` on its own, persisting
    any proposals into `self_review_proposals` for later approval. `None`
    or `0` (the default) disables scheduled self-review entirely -- matching
    `ongoing_folder_enabled`'s opt-in-by-default-off convention; on-demand
    self-review (the MCP `run_self_review` tool / `GET /api/self_review`)
    is unaffected either way."""


class NotificationConfig(BaseModel):
    urgency_threshold: int = 3
    prod_action_required_always_notifies: bool = True


class VoiceConfig(BaseModel):
    """SPEC.md §9 voice settings.

    STT deliberately has no separate base_url: Whisper is served by the same
    LocalAI instance as the classifier/router (`llm.base_url`), just under a
    different model name -- `{llm.base_url}/audio/transcriptions` with
    `model=stt_model`. TTS (xtts-server) is a genuinely separate process on
    its own port.

    `tts_enabled` gates ONLY the "voice as voice" / voice-cloned-reply
    feature (SPEC.md §9: "strictly opt-in and off by default"). Plain STT
    (transcribing an incoming or outgoing voice message to text) is never
    gated by this flag -- it's specifically about synthesizing text into a
    cloned voice via xtts and is a v2+ feature.
    """

    stt_model: str = "parakeet-cpp-tdt-0.6b-v3"
    tts_base_url: str = "http://127.0.0.1:9876"
    tts_enabled: bool = False
    tts_api_key: SecretStr | None = None
    """Same rationale as `LLMConfig.api_key` -- xtts-server is a separate
    process/port and gets its own optional key. Set via
    `QUIETDESK_VOICE__TTS_API_KEY`."""


class AppConfig(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="QUIETDESK_", env_nested_delimiter="__")

    data_dir: Path = DEFAULT_DATA_DIR
    server: ServerConfig = ServerConfig()
    llm: LLMConfig = LLMConfig()
    classification: ClassificationConfig = ClassificationConfig()
    daemon: DaemonConfig = DaemonConfig()
    notifications: NotificationConfig = NotificationConfig()
    voice: VoiceConfig = VoiceConfig()

    @property
    def db_path(self) -> Path:
        return self.data_dir / "quietdesk.db"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def plugins_dir(self) -> Path:
        return self.data_dir / "plugins"

    @property
    def memory_dir(self) -> Path:
        return self.data_dir / "memory"

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.media_dir, self.plugins_dir, self.memory_dir):
            d.mkdir(parents=True, exist_ok=True, mode=0o700)

    @field_validator("data_dir", mode="after")
    @classmethod
    def _expand_data_dir(cls, v: Path) -> Path:
        return v.expanduser()


def load_config(path: Path | None = None) -> AppConfig:
    """Loads config.yaml, if present, then applies env var overrides.

    Search order: explicit `path`, then ~/.quietdesk/config.yaml (the real
    one, out of the repo), then ./config.yaml (repo-local, dev convenience —
    gitignored), then built-in defaults.
    """
    for candidate in (path, DEFAULT_DATA_DIR / "config.yaml", Path("config.yaml")):
        if candidate and candidate.exists():
            data = yaml.safe_load(candidate.read_text()) or {}
            return AppConfig(**data)
    return AppConfig()
