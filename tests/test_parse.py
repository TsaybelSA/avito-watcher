from pathlib import Path
import json

from app.parse import extract_items, extract_search_meta

FIXTURE = Path(__file__).parent / "fixtures" / "search_homepod2.html"


def make_page(items, extra=None, total=0, main=0, extra_count=0):
    data = {
        "totalCount": total,
        "mainCount": main,
        "extraCount": extra_count,
        "seo": {"h1": "Test search"},
        "searchCore": {},
        "catalog": {"items": items, "extraBlockItems": extra or []},
    }
    state = {"loaderData": {"data": data}}
    return f'<script data-mfe-state="true">{json.dumps(state)}</script>'


def make_item(item_id, title="Item", timestamp=1765000000000):
    return {
        "id": item_id,
        "type": "item",
        "title": title,
        "urlPath": f"/moskva/item_{item_id}",
        "sortTimeStamp": timestamp,
    }


def test_extract_items():
    items = extract_items(FIXTURE.read_text(encoding="utf-8"))
    assert len(items) == 50
    first = items[0]
    assert first["id"] == "8521674075"
    assert "HomePod" in first["title"]
    assert first["price"] == 16000
    assert first["url"].startswith("https://www.avito.ru/")
    assert first["photo_url"].startswith("https://")
    assert first["published_at"]


def test_extract_items_includes_other_cities():
    html = make_page(
        [make_item(1)],
        extra=[
            {"type": "placeholder", "title": "53 объявления есть в других городах"},
            make_item(2),
        ],
        total=56,
        main=1,
        extra_count=53,
    )
    items = extract_items(html)
    assert [item["id"] for item in items] == ["1", "2"]


def test_extract_items_deduplicates_and_skips_placeholder():
    html = make_page(
        [make_item(1)],
        extra=[make_item(1), {"type": "placeholder", "title": "x"}, make_item(2)],
    )
    assert [item["id"] for item in extract_items(html)] == ["1", "2"]


def test_extract_search_meta_counts():
    html = make_page(
        [make_item(1)], extra=[make_item(2)], total=56, main=3, extra_count=53
    )
    meta = extract_search_meta(html)
    assert meta["count"] == 56
    assert meta["main_count"] == 3
    assert meta["extra_count"] == 53

