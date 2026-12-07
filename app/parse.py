from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from urllib.parse import urljoin

log = logging.getLogger(__name__)

BASE = "https://www.avito.ru"
STATE_RE = re.compile(r'<script[^>]*data-mfe-state="true"[^>]*>(.*?)</script>', re.S)


class ParseError(Exception):
    pass


def _iter_states(html: str):
    for match in STATE_RE.finditer(html):
        body = match.group(1).strip()
        if not body.startswith("{"):
            continue
        try:
            yield json.loads(body)
        except json.JSONDecodeError:
            continue


def _is_listing(item: dict) -> bool:
    return bool(item.get("id")) and item.get("type") in (None, "item")


def extract_items(html: str) -> list[dict]:
    for state in _iter_states(html):
        try:
            catalog = state["loaderData"]["data"]["catalog"]
        except (KeyError, TypeError):
            continue
        if not isinstance(catalog, dict):
            continue
        raw_items = catalog.get("items")
        if not isinstance(raw_items, list):
            continue
        raw_extra = catalog.get("extraBlockItems")
        extra_items = raw_extra if isinstance(raw_extra, list) else []
        combined = [item for item in raw_items if _is_listing(item)]
        combined += [item for item in extra_items if _is_listing(item)]
        seen: set[str] = set()
        unique: list[dict] = []
        for item in combined:
            item_id = str(item["id"])
            if item_id in seen:
                continue
            seen.add(item_id)
            unique.append(item)
        return [normalize(item) for item in unique]
    raise ParseError("no catalog items found in page state")


def extract_search_meta(html: str) -> dict:
    for state in _iter_states(html):
        try:
            data = state["loaderData"]["data"]
        except (KeyError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        seo = data.get("seo") or {}
        core = data.get("searchCore") or {}
        name = str(seo.get("h1") or seo.get("title") or "").strip()
        if not name:
            continue
        return {
            "name": name,
            "count": data.get("totalCount") or data.get("count") or 0,
            "main_count": data.get("mainCount") or 0,
            "extra_count": data.get("extraCount") or 0,
            "query": str(core.get("query") or ""),
            "location": str(core.get("locationName") or ""),
        }
    raise ParseError("no search meta found in page state")


def _pick_cover(images) -> str | None:
    if not isinstance(images, list) or not images:
        return None
    first = images[0]
    if not isinstance(first, dict):
        return None
    best_url, best_size = None, -1
    for size, url in first.items():
        try:
            width = int(str(size).split("x")[0])
        except (TypeError, ValueError):
            width = 0
        if width > best_size:
            best_size, best_url = width, url
    return best_url


def normalize(item: dict) -> dict:
    price = item.get("priceDetailed") or {}
    location = (item.get("addressDetailed") or {}).get("locationName") or (
        item.get("location") or {}
    ).get("name") or ""
    published_at = None
    timestamp = item.get("sortTimeStamp")
    if isinstance(timestamp, (int, float)) and timestamp > 0:
        try:
            published_at = (
                datetime.fromtimestamp(timestamp / 1000, tz=timezone.utc)
                .astimezone()
                .isoformat(timespec="seconds")
            )
        except (OverflowError, OSError, ValueError):
            published_at = None
    photo_url = _pick_cover(item.get("images"))
    return {
        "id": str(item.get("id")),
        "title": str(item.get("title") or "").strip(),
        "price": price.get("value"),
        "price_full": price.get("fullString") or "",
        "url": urljoin(BASE, item.get("urlPath") or ""),
        "location": str(location),
        "published_at": published_at,
        "photo_url": photo_url,
        "has_photo": bool(photo_url),
    }
