from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import ConfigError, load_config
from .fetch import AvitoClient
from .notify import Telegram
from .scheduler import Runner
from .store import Store


def setup_logging(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(formatter)
    root.addHandler(stream)
    file_handler = RotatingFileHandler(
        data_dir / "app.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)


def healthcheck(data_dir: Path, max_age_sec: int = 600) -> int:
    path = data_dir / "heartbeat"
    if not path.exists():
        print("no heartbeat file")
        return 1
    age = time.time() - path.stat().st_mtime
    print(f"heartbeat age: {int(age)}s")
    return 0 if age <= max_age_sec else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="avito-watcher")
    parser.add_argument("--config", default=os.environ.get("CONFIG_PATH", "config.yaml"))
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--loop", action="store_true", help="run continuously")
    group.add_argument("--once", action="store_true", help="single pass over all queries")
    group.add_argument("--check-config", action="store_true")
    group.add_argument("--test-notify", action="store_true")
    parser.add_argument("--healthcheck", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    try:
        cfg = load_config(args.config)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    os.environ.setdefault("TZ", cfg.timezone)
    if hasattr(time, "tzset"):
        time.tzset()
    setup_logging(cfg.data_dir)
    log = logging.getLogger("avito-watcher")

    if args.check_config:
        log.info(
            "config ok: %s queries, default interval %s min",
            len(cfg.queries),
            cfg.poll.default_interval_min,
        )
        return 0

    if args.healthcheck:
        return healthcheck(cfg.data_dir)

    if args.test_notify:
        if not cfg.telegram_chat_id:
            log.error("TELEGRAM_CHAT_ID is empty: send /start to the bot first")
            return 2
        Telegram(
            cfg.telegram_token,
            cfg.telegram_chat_id,
            cfg.telegram_thread_id,
            cfg.notify.max_per_minute,
        ).send_text("Тест связи: avito-watcher на связи.")
        log.info("test notification sent")
        return 0

    store = Store(cfg.data_dir / "avito.db", cfg.storage.retention_days)
    store.cleanup()
    if store.get_meta("searches_seeded") != "1":
        if store.count_searches() == 0:
            for query in cfg.queries:
                store.add_search(
                    name=query.name,
                    url=query.url,
                    interval_min=query.interval_min,
                    enabled=query.enabled,
                    exclude_words=",".join(query.exclude_words),
                    min_price=query.min_price,
                    max_price=query.max_price,
                    require_photo=query.require_photo,
                )
            log.info("seeded %s searches from config", len(cfg.queries))
        store.set_meta("searches_seeded", "1")
    client = AvitoClient(
        cfg.data_dir / "cookies.json",
        timeout=cfg.poll.request_timeout_sec,
        max_pow_seconds=cfg.poll.max_pow_seconds,
    )
    notifier = None
    if cfg.telegram_chat_id:
        notifier = Telegram(
            cfg.telegram_token,
            cfg.telegram_chat_id,
            cfg.telegram_thread_id,
            cfg.notify.max_per_minute,
        )
    runner = Runner(cfg, store, client, notifier)
    if not args.once and cfg.telegram_chat_id:
        from .bot import BotRunner

        BotRunner(cfg, cfg.data_dir / "avito.db").start()
        log.info("telegram bot polling started")
    try:
        if args.once:
            runner.run_once()
        else:
            runner.run_forever()
    finally:
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
