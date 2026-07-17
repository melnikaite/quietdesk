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
    model: str = "gemma-4-e4b-it-qat-q4_0"
    reasoning_effort: str = "none"
    """Mandatory stability-kit setting for this local model — "low" doesn't
    help and anything else burns the token budget on thinking. See
    ~/.claude/new-project-conventions.md."""
    api_key: SecretStr | None = None
    """SPEC.md §4: `base_url` need not be local -- any OpenAI-compatible
    endpoint works (a hosted provider, a shared team instance). When set,
    sent as `Authorization: Bearer <key>` (see classify/llm_client.py);
    `None` (the default, correct for an unauthenticated local LocalAI) omits
    the header entirely. `SecretStr` so a stray `repr(config)`/log line
    never leaks it. Set via `QUIETDESK_LLM__API_KEY` -- never write a real
    key into config.yaml/config.example.yaml (the latter is committed)."""


class ClassificationConfig(BaseModel):
    char_budget: int = 12_000
    """SPEC.md §4.4: default pending the stream-B benchmark at 2.5k/10k/30k.
    Head+tail truncation only kicks in above this budget; most threads fit
    whole given the model's actual 131072-token context."""
    repair_attempts: int = 2
    clients_yaml_path: Path | None = None
    """SPEC.md §4.3: a static client->environment mapping fed to Gemma as
    context on every classification call (see SPEC.md §4 point 3 for the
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

    stt_model: str = "whisper-large-q5_0"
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
