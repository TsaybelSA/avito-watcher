import time
from pathlib import Path

from app.config import Config, NotifyConfig, PollConfig, StorageConfig
from app.fetch import BlockedError
from app.scheduler import Runner
from app.store import Store

URL = "https://www.avito.ru/moskovskaya_oblast/test?s=104"


class BlockedAvito:
    def get_html(self, url):
        raise BlockedError("blocked with HTTP 429", retry_after=300)


def make_runner(tmp_path: Path):
    cfg = Config(
        timezone="UTC",
        poll=PollConfig(),
        notify=NotifyConfig(with_photo=False),
        storage=StorageConfig(),
        queries=[],
        telegram_token="token",
        telegram_chat_id=None,
        telegram_thread_id=None,
        data_dir=tmp_path,
    )
    store = Store(tmp_path / "scheduler.db")
    store.add_search("q", URL, interval_min=5)
    return Runner(cfg, store, BlockedAvito(), None), store, cfg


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
