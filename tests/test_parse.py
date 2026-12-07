from pathlib import Path

from app.parse import extract_items

FIXTURE = Path(__file__).parent / "fixtures" / "search_homepod2.html"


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
