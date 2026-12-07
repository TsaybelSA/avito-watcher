from pathlib import Path

from app.store import Store


def make_item(item_id: str = "1", price: int = 100) -> dict:
    return {
        "id": item_id,
        "title": f"item {item_id}",
        "price": price,
        "price_full": f"{price} ₽",
        "url": f"https://www.avito.ru/{item_id}",
        "location": "Москва",
        "published_at": "2026-01-01T00:00:00+03:00",
        "photo_url": "https://example.com/p.jpg",
        "has_photo": True,
    }


def test_baseline_is_silent(tmp_path: Path):
    store = Store(tmp_path / "test.db", retention_days=30)
    new, drops = store.process("q", [make_item("1")], baseline=True)
    assert new == [] and drops == []
    store.mark_baseline("q")
    assert store.baseline_done("q")
    assert store.pending_notifications() == []
    store.close()


def test_new_item_and_dedupe(tmp_path: Path):
    store = Store(tmp_path / "test.db", 30)
    store.process("q", [make_item("1")], baseline=True)
    store.mark_baseline("q")

    new, drops = store.process("q", [make_item("1"), make_item("2")])
    assert [item["id"] for item in new] == ["2"]
    assert drops == []
    store.mark_notified(["2"])

    new, drops = store.process("q", [make_item("1"), make_item("2")])
    assert new == [] and drops == []
    store.close()


def test_price_drop_detected(tmp_path: Path):
    store = Store(tmp_path / "test.db", 30)
    store.process("q", [make_item("1", 100)], baseline=True)
    store.mark_baseline("q")

    new, drops = store.process("q", [make_item("1", 90)])
    assert new == []
    assert len(drops) == 1
    assert drops[0]["old_price"] == 100
    assert drops[0]["price"] == 90
    store.close()


def test_search_crud(tmp_path: Path):
    store = Store(tmp_path / "test.db", 30)
    search_id = store.add_search(
        "q1", "https://www.avito.ru/x?s=104", interval_min=10
    )
    assert store.count_searches() == 1
    assert store.get_search(search_id)["interval_min"] == 10

    store.update_search(search_id, interval_min=15, enabled=0)
    row = store.get_search(search_id)
    assert row["interval_min"] == 15
    assert row["enabled"] == 0

    store.set_query_state("q1", baseline_done=1)
    assert store.rename_search(search_id, "q2")
    assert store.baseline_done("q2")
    assert store.get_search_by_name("q2") is not None

    store.add_search("q3", "https://www.avito.ru/y")
    assert not store.rename_search(search_id, "q3")

    deleted = store.delete_search(search_id)
    assert deleted is not None and deleted["name"] == "q2"
    assert store.get_search(search_id) is None
    assert store.query_state("q2") is None
    store.close()

