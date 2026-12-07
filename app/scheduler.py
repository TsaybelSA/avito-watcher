from __future__ import annotations

import logging
import random
import signal
import threading
import time
from datetime import datetime, timedelta, timezone

from .config import Config, QueryConfig
from .fetch import AvitoClient, BlockedError, FetchError
from .notify import Telegram
from .parse import ParseError, extract_items
from .store import Store

log = logging.getLogger(__name__)


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Runner:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        client: AvitoClient,
        notifier: Telegram | None,
    ):
        self.cfg = cfg
        self.store = store
        self.client = client
        self.notifier = notifier
        self.stop = threading.Event()
        self._backoff: dict[str, float] = {}
        self._jitter: dict[str, int] = {}
        self._last_hb = 0.0
        self._pending_next = 0.0
        self._last_cleanup = 0.0

    def run_once(self) -> None:
        self._warn_no_notifier()
        for query in self._queries():
            self.process(query)
        self._flush_pending(force=True)
        self._heartbeat(force=True)

    def run_forever(self) -> None:
        self._warn_no_notifier()
        self._install_signals()
        names = ", ".join(query.name for query in self._queries()) or "none"
        log.info("started; queries: %s", names)
        while not self.stop.is_set():
            self._tick()
            self.stop.wait(1)
        log.info("stopped")

    def _warn_no_notifier(self) -> None:
        if self.notifier is None:
            log.warning("TELEGRAM_CHAT_ID is empty: notifications disabled")

    def _install_signals(self) -> None:
        def handle(signum, _frame):
            log.info("signal %s received, stopping", signum)
            self.stop.set()

        signal.signal(signal.SIGINT, handle)
        signal.signal(signal.SIGTERM, handle)

    def _queries(self) -> list[QueryConfig]:
        return [
            self._to_query(row)
            for row in self.store.list_searches(enabled_only=True)
        ]

    def _to_query(self, row) -> QueryConfig:
        words = [
            word.strip()
            for word in (row["exclude_words"] or "").split(",")
            if word.strip()
        ]
        return QueryConfig(
            name=row["name"],
            url=row["url"],
            enabled=bool(row["enabled"]),
            interval_min=int(row["interval_min"]),
            exclude_words=words,
            min_price=row["min_price"],
            max_price=row["max_price"],
            require_photo=bool(row["require_photo"]),
        )

    def _backoff_until(self, name: str) -> float:
        if name in self._backoff:
            return self._backoff[name]
        raw = self.store.get_meta(f"backoff:{name}") or "0"
        try:
            ts = float(raw)
        except ValueError:
            ts = 0.0
        self._backoff[name] = ts
        return ts

    def _schedule_retry(self, name: str, delay: float) -> None:
        raw = self.store.get_meta(f"fails:{name}") or "0"
        try:
            fails = int(raw) + 1
        except ValueError:
            fails = 1
        wait = min(max(float(delay), 60.0) * (2 ** (fails - 1)), 3600.0)
        self._backoff[name] = time.time() + wait
        self.store.set_meta(f"fails:{name}", str(fails))
        self.store.set_meta(f"backoff:{name}", str(self._backoff[name]))
        log.warning("%s: retry in %.0f min", name, wait / 60)

    def _clear_retry(self, name: str) -> None:
        self._backoff.pop(name, None)
        if self.store.get_meta(f"fails:{name}") not in (None, "0"):
            self.store.set_meta(f"fails:{name}", "0")
            self.store.set_meta(f"backoff:{name}", "0")

    def _tick(self) -> None:
        now = time.time()
        for query in self._queries():
            state = self.store.query_state(query.name)
            last_ts = 0.0
            if state and state["last_run_at"]:
                try:
                    last_ts = datetime.fromisoformat(state["last_run_at"]).timestamp()
                except ValueError:
                    last_ts = 0.0
            due = (
                last_ts
                + max(1, query.interval_min) * 60
                + self._jitter.get(query.name, 0)
            )
            if now < due or now < self._backoff_until(query.name):
                continue
            delay = self.process(query)
            self._jitter[query.name] = random.randint(
                0, max(0, self.cfg.poll.jitter_sec)
            )
            if delay is None:
                self._clear_retry(query.name)
            else:
                self._schedule_retry(query.name, delay)
        self._flush_pending()
        self._heartbeat()
        if time.time() - self._last_cleanup > 86400:
            self.store.cleanup()
            self._last_cleanup = time.time()

    def _match(self, query: QueryConfig, item: dict) -> bool:
        title = (item.get("title") or "").lower()
        for word in query.exclude_words:
            if word and word in title:
                return False
        price = item.get("price")
        if query.min_price is not None and (price is None or price < query.min_price):
            return False
        if query.max_price is not None and (price is None or price > query.max_price):
            return False
        if query.require_photo and not item.get("photo_url"):
            return False
        return True

    def _split_stale(self, items: list[dict]) -> tuple[list[dict], list[dict]]:
        hours = self.cfg.notify.max_age_hours
        if not hours:
            return items, []
        cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
        fresh: list[dict] = []
        stale: list[dict] = []
        for item in items:
            published = item.get("published_at")
            if not published:
                fresh.append(item)
                continue
            try:
                dt = datetime.fromisoformat(published)
            except ValueError:
                fresh.append(item)
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt < cutoff:
                stale.append(item)
            else:
                fresh.append(item)
        return fresh, stale

    def process(self, query: QueryConfig) -> float | None:
        html = ""
        self.store.set_query_state(query.name, last_run_at=utcnow())
        try:
            html = self.client.get_html(query.url)
            items = [i for i in extract_items(html) if self._match(query, i)]
            baseline = not self.store.baseline_done(query.name)
            new_items, drops = self.store.process(query.name, items, baseline)
            if baseline:
                self.store.mark_baseline(query.name)
                log.info(
                    "%s: baseline stored %s items (silent)", query.name, len(items)
                )
            else:
                fresh, stale = self._split_stale(new_items)
                if stale:
                    self.store.mark_notified([item["id"] for item in stale])
                    log.info(
                        "%s: skipped %s stale new items (published more than %s h ago)",
                        query.name,
                        len(stale),
                        self.cfg.notify.max_age_hours,
                    )
                log.info(
                    "%s: %s items, %s new (%s stale), %s price drops",
                    query.name,
                    len(items),
                    len(fresh),
                    len(stale),
                    len(drops),
                )
                for item in fresh:
                    self._notify_new(query.name, item)
                for item in drops:
                    self._notify_drop(query.name, item)
            self.store.set_query_state(
                query.name, last_ok_at=utcnow(), last_error=None
            )
            return None
        except BlockedError as exc:
            log.warning("%s: blocked: %s", query.name, exc)
            self.store.set_query_state(query.name, last_error=str(exc))
            self._alert(f"Авито ограничил доступ ({query.name}): {exc}")
            return float(max(exc.retry_after, 60))
        except ParseError as exc:
            log.error("%s: parse error: %s", query.name, exc)
            self.store.set_query_state(query.name, last_error=str(exc))
            self._dump_debug(query.name, html)
            self._alert(f"Не удалось разобрать выдачу ({query.name}): {exc}")
            return None
        except FetchError as exc:
            log.error("%s: fetch error: %s", query.name, exc)
            self.store.set_query_state(query.name, last_error=str(exc))
            return None
        except Exception as exc:
            log.exception("%s: unexpected error", query.name)
            self.store.set_query_state(query.name, last_error=str(exc))
            self._alert(f"Сбой при опросе ({query.name}): {exc}")
            return None

    def _photo(self, item: dict) -> bytes | None:
        if not self.cfg.notify.with_photo or not item.get("photo_url"):
            return None
        return self.client.get_bytes(item["photo_url"])

    def _notify_new(self, query_name: str, item: dict) -> None:
        if self.notifier is None:
            log.info("notification skipped (no chat_id): %s", item.get("url"))
            return
        try:
            self.notifier.send_new(query_name, item, self._photo(item))
            self.store.mark_notified([item["id"]])
        except Exception as exc:
            log.error("notify failed for %s: %s", item["id"], exc)
            self._pending_next = time.time() + 60

    def _notify_drop(self, query_name: str, item: dict) -> None:
        if self.notifier is None:
            return
        try:
            self.notifier.send_price_drop(query_name, item, self._photo(item))
        except Exception as exc:
            log.error("price drop notify failed for %s: %s", item["id"], exc)

    def _flush_pending(self, force: bool = False) -> None:
        if self.notifier is None:
            return
        now = time.time()
        if not force and now < self._pending_next:
            return
        sent = 0
        for row in self.store.pending_notifications(limit=20):
            item = dict(row)
            try:
                self.notifier.send_new(
                    item.get("query_name") or "query", item, self._photo(item)
                )
                self.store.mark_notified([item["id"]])
                sent += 1
            except Exception as exc:
                log.error("pending notify failed for %s: %s", item["id"], exc)
                self._pending_next = time.time() + 60
                break
        if sent:
            log.info("pending notifications sent: %s", sent)
        self._pending_next = time.time() + 1

    def _alert(self, text: str) -> None:
        if self.notifier is None:
            return
        now = time.time()
        last = self.store.get_meta("last_alert_ts")
        if last:
            try:
                if now - float(last) < 3600:
                    return
            except ValueError:
                pass
        self.store.set_meta("last_alert_ts", str(now))
        try:
            self.notifier.send_text(f"<b>avito-watcher</b>\n{text}")
        except Exception as exc:
            log.error("alert failed: %s", exc)

    def _dump_debug(self, name: str, html: str) -> None:
        try:
            debug_dir = self.cfg.data_dir / "debug"
            debug_dir.mkdir(parents=True, exist_ok=True)
            path = debug_dir / f"{name}-{int(time.time())}.html"
            path.write_text(html or "", encoding="utf-8")
            files = sorted(debug_dir.glob("*.html"))
            for old in files[:-5]:
                old.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("cannot dump debug html: %s", exc)

    def _heartbeat(self, force: bool = False) -> None:
        now = time.time()
        if not force and now - self._last_hb < 30:
            return
        self._last_hb = now
        try:
            (self.cfg.data_dir / "heartbeat").write_text(
                str(int(now)), encoding="utf-8"
            )
        except OSError as exc:
            log.warning("heartbeat write failed: %s", exc)
