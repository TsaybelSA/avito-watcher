from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


class ConfigError(Exception):
    pass


@dataclass
class QueryConfig:
    name: str
    url: str
    enabled: bool = True
    interval_min: int = 5
    exclude_words: list[str] = field(default_factory=list)
    min_price: int | None = None
    max_price: int | None = None
    require_photo: bool = False


@dataclass
class PollConfig:
    default_interval_min: int = 5
    jitter_sec: int = 60
    max_pages: int = 1
    quiet_hours: str | None = None
    request_timeout_sec: int = 40
    max_pow_seconds: int = 120


@dataclass
class NotifyConfig:
    mode: str = "per_item"
    with_photo: bool = True
    max_per_minute: int = 20
    digest_every_min: int = 60
    max_age_hours: int = 24


@dataclass
class StorageConfig:
    retention_days: int = 30


@dataclass
class Config:
    timezone: str
    poll: PollConfig
    notify: NotifyConfig
    storage: StorageConfig
    queries: list[QueryConfig]
    telegram_token: str
    telegram_chat_id: str | None
    telegram_thread_id: int | None
    data_dir: Path


def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def _int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def load_config(path: str | Path = "config.yaml") -> Config:
    load_dotenv(Path(".env"))
    config_path = Path(path)
    if not config_path.exists():
        raise ConfigError(f"config not found: {config_path}")
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}

    poll_raw = raw.get("poll") or {}
    poll = PollConfig(
        default_interval_min=_int(poll_raw.get("default_interval_min"), 5),
        jitter_sec=_int(poll_raw.get("jitter_sec"), 60),
        max_pages=_int(poll_raw.get("max_pages"), 1),
        quiet_hours=poll_raw.get("quiet_hours"),
        request_timeout_sec=_int(poll_raw.get("request_timeout_sec"), 40),
        max_pow_seconds=_int(poll_raw.get("max_pow_seconds"), 120),
    )

    notify_raw = raw.get("notify") or {}
    notify = NotifyConfig(
        mode=str(notify_raw.get("mode") or "per_item"),
        with_photo=bool(notify_raw.get("with_photo", True)),
        max_per_minute=_int(notify_raw.get("max_per_minute"), 20),
        digest_every_min=_int(notify_raw.get("digest_every_min"), 60),
        max_age_hours=_int(notify_raw.get("max_age_hours"), 24),
    )

    storage = StorageConfig(
        retention_days=_int((raw.get("storage") or {}).get("retention_days"), 30)
    )

    queries_raw = raw.get("queries") or []
    if not queries_raw:
        raise ConfigError("config has no queries")
    queries: list[QueryConfig] = []
    names: set[str] = set()
    for entry in queries_raw:
        name = str(entry.get("name") or "").strip()
        url = str(entry.get("url") or "").strip()
        if not name or not url:
            raise ConfigError("each query needs name and url")
        if name in names:
            raise ConfigError(f"duplicate query name: {name}")
        if "avito.ru" not in url:
            raise ConfigError(f"query {name}: url must point to avito.ru")
        names.add(name)
        min_price = entry.get("min_price")
        max_price = entry.get("max_price")
        queries.append(
            QueryConfig(
                name=name,
                url=url,
                enabled=bool(entry.get("enabled", True)),
                interval_min=_int(entry.get("interval_min"), poll.default_interval_min),
                exclude_words=[str(w).lower() for w in (entry.get("exclude_words") or [])],
                min_price=int(min_price) if min_price is not None else None,
                max_price=int(max_price) if max_price is not None else None,
                require_photo=bool(entry.get("require_photo", False)),
            )
        )

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise ConfigError("TELEGRAM_BOT_TOKEN is not set")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip() or None
    thread_raw = os.environ.get("TELEGRAM_THREAD_ID", "").strip()
    thread_id = int(thread_raw) if thread_raw else None
    data_dir = Path(os.environ.get("DATA_DIR", "data"))

    return Config(
        timezone=str(raw.get("timezone") or "Europe/Moscow"),
        poll=poll,
        notify=notify,
        storage=storage,
        queries=queries,
        telegram_token=token,
        telegram_chat_id=chat_id,
        telegram_thread_id=thread_id,
        data_dir=data_dir,
    )
