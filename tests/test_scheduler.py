import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.config import Config, NotifyConfig, PollConfig, StorageConfig
from app.fetch import BlockedError
from app.scheduler import Runner
from app.store import Store

URL = "https://www.avito.ru/moskovskaya_oblast/test?s=104"


class BlockedAvito:
    def get_html(self, url):
        raise BlockedError("blocked with HTTP 429", retry_after=300)


class FakeAvito:
    def __init__(self, html: str):
        self.html = html

    def get_html(self, url):
        return self.html


class FakeNotifier:
    def __init__(self):
        self.sent: list[str] = []

    def send_new(self, query_name, item, photo=None):
        self.sent.append(item["id"])

    def send_price_drop(self, query_name, item, photo=None):
        pass

    def send_text(self, text):
        pass


def make_runner(
    tmp_path: Path,
    client=None,
    notifier=None,
    max_age_hours: int = 24,
):
    cfg = Config(
        timezone="UTC",
        poll=PollConfig(),
        notify=NotifyConfig(with_photo=False, max_age_hours=max_age_hours),
        storage=StorageConfig(),
        queries=[],
        telegram_token="token",
        telegram_chat_id=None,
        telegram_thread_id=None,
        data_dir=tmp_path,
    )
    store = Store(tmp_path / "scheduler.db")
    store.add_search("q", URL, interval_min=5)
    return Runner(cfg, store, client or BlockedAvito(), notifier), store, cfg



def test_backoff_escalates_and_persists(tmp_path: Path):
    runner, store, cfg = make_runner(tmp_path)
    runner._schedule_retry("q", 300)
    first = float(store.get_meta("backoff:q"))
    assert store.get_meta("fails:q") == "1"
    assert first > time.time()

    fresh = Runner(cfg, store, BlockedAvito(), None)
    assert fresh._backoff_until("q") == first

    store.set_meta("backoff:q", "0")
    fresh2 = Runner(cfg, store, BlockedAvito(), None)
    fresh2._schedule_retry("q", 300)
    second = float(store.get_meta("backoff:q"))
    assert store.get_meta("fails:q") == "2"
    assert second - first > 250
    store.close()


def test_success_clears_backoff(tmp_path: Path):
    runner, store, _cfg = make_runner(tmp_path)
    runner._schedule_retry("q", 300)
    runner._clear_retry("q")
    assert store.get_meta("fails:q") == "0"
    assert store.get_meta("backoff:q") == "0"
    assert runner._backoff_until("q") == 0.0
    store.close()


def test_split_stale_items(tmp_path: Path):
    runner, store, _cfg = make_runner(tmp_path, max_age_hours=24)
    now = datetime.now(timezone.utc)
    fresh_item = {"id": "fresh", "published_at": now.isoformat()}
    old_item = {
        "id": "old",
        "published_at": (now - timedelta(hours=48)).isoformat(),
    }
    missing = {"id": "missing", "published_at": None}
    fresh, stale = runner._split_stale([fresh_item, old_item, missing])
    assert [item["id"] for item in fresh] == ["fresh", "missing"]
    assert [item["id"] for item in stale] == ["old"]
    store.close()


def test_stale_new_items_are_not_notified(tmp_path: Path):
    fixture = Path(__file__).parent / "fixtures" / "search_homepod2.html"
    notifier = FakeNotifier()
    runner, store, _cfg = make_runner(
        tmp_path,
        client=FakeAvito(fixture.read_text(encoding="utf-8")),
        notifier=notifier,
        max_age_hours=1,
    )
    store.set_query_state("q", baseline_done=1)
    runner.process(runner._queries()[0])
    assert notifier.sent == []
    assert store.pending_notifications() == []
    store.close()

