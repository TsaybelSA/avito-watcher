from __future__ import annotations

import html
import logging
import time
from collections import deque
from datetime import datetime

from curl_cffi import CurlMime, requests as creq

log = logging.getLogger(__name__)

API = "https://api.telegram.org/bot{token}/{method}"


def _fmt_time(value: str | None) -> str:
    if not value:
        return ""
    try:
        return datetime.fromisoformat(value).strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return ""


def _details_line(item: dict) -> str:
    parts = [html.escape(item.get("price_full") or "цена не указана")]
    if item.get("location"):
        parts.append(html.escape(item["location"]))
    when = _fmt_time(item.get("published_at"))
    if when:
        parts.append(when)
    return " · ".join(parts)


def _link(item: dict) -> str:
    url = html.escape(item.get("url") or "", quote=True)
    return f'<a href="{url}">Открыть на Авито</a>'


def format_new(query_name: str, item: dict) -> str:
    lines = [
        f"<b>Новое объявление</b> · {html.escape(query_name)}",
        f"<b>{html.escape(item.get('title') or '')}</b>",
        _details_line(item),
        _link(item),
    ]
    return "\n".join(line for line in lines if line)


def format_drop(query_name: str, item: dict) -> str:
    old_price = item.get("old_price")
    old_text = f"{old_price:,} ₽".replace(",", " ") if old_price is not None else "?"
    new_text = html.escape(item.get("price_full") or "?")
    location = f" · {html.escape(item['location'])}" if item.get("location") else ""
    lines = [
        f"<b>Цена снижена</b> · {html.escape(query_name)}",
        f"<b>{html.escape(item.get('title') or '')}</b>",
        f"{old_text} → {new_text}{location}",
        _link(item),
    ]
    return "\n".join(line for line in lines if line)


class Telegram:
    def __init__(
        self,
        token: str,
        chat_id: str,
        thread_id: int | None = None,
        max_per_minute: int = 20,
    ):
        self.token = token
        self.chat_id = chat_id
        self.thread_id = thread_id
        self.max_per_minute = max(1, max_per_minute)
        self.session = creq.Session(impersonate="chrome")
        self._sent: deque[float] = deque()

    def _throttle(self) -> None:
        now = time.monotonic()
        while self._sent and now - self._sent[0] > 60:
            self._sent.popleft()
        if len(self._sent) >= self.max_per_minute:
            wait = 60 - (now - self._sent[0]) + 0.1
            if wait > 0:
                time.sleep(wait)
            now = time.monotonic()
            while self._sent and now - self._sent[0] > 60:
                self._sent.popleft()
        self._sent.append(time.monotonic())

    def _call(
        self,
        method: str,
        data: dict | None = None,
        multipart: CurlMime | None = None,
    ) -> dict:
        url = API.format(token=self.token, method=method)
        last_error: object = None
        for _ in range(3):
            self._throttle()
            try:
                if multipart is not None:
                    response = self.session.post(
                        url, multipart=multipart, timeout=40
                    )
                else:
                    response = self.session.post(url, data=data, timeout=40)
            except Exception as exc:
                last_error = exc
                log.warning("telegram %s error: %s", method, exc)
                time.sleep(2)
                continue
            if response.status_code == 200:
                payload = response.json()
                if payload.get("ok"):
                    return payload
                last_error = payload.get("description")
            elif response.status_code == 429:
                try:
                    retry_after = int(
                        (response.json().get("parameters") or {}).get("retry_after")
                        or 5
                    )
                except Exception:
                    retry_after = 5
                log.warning("telegram flood wait %ss", retry_after)
                time.sleep(min(retry_after, 60))
                last_error = "flood wait"
            else:
                last_error = f"HTTP {response.status_code}: {response.text[:200]}"
                log.warning("telegram %s failed: %s", method, last_error)
                time.sleep(2)
        raise RuntimeError(f"telegram {method} failed: {last_error}")

    def _payload(self, extra: dict) -> dict:
        payload = {"chat_id": self.chat_id, **extra}
        if self.thread_id:
            payload["message_thread_id"] = self.thread_id
        return payload

    def send_text(self, text: str) -> None:
        self._call(
            "sendMessage",
            self._payload(
                {
                    "text": text[:4096],
                    "parse_mode": "HTML",
                    "disable_web_page_preview": "true",
                }
            ),
        )

    def _send_with_caption(self, text: str, photo: bytes | None) -> None:
        if not photo:
            self.send_text(text)
            return
        multipart = CurlMime()
        multipart.addpart(name="chat_id", data=str(self.chat_id).encode())
        if self.thread_id:
            multipart.addpart(
                name="message_thread_id", data=str(self.thread_id).encode()
            )
        multipart.addpart(name="caption", data=text[:1024].encode())
        multipart.addpart(name="parse_mode", data=b"HTML")
        multipart.addpart(
            name="photo",
            filename="photo.jpg",
            content_type="image/jpeg",
            data=photo,
        )
        try:
            self._call("sendPhoto", multipart=multipart)
        except Exception as exc:
            log.warning("sendPhoto failed, fallback to text: %s", exc)
            self.send_text(text)
        finally:
            multipart.close()

    def send_new(self, query_name: str, item: dict, photo: bytes | None = None) -> None:
        self._send_with_caption(format_new(query_name, item), photo)

    def send_price_drop(
        self, query_name: str, item: dict, photo: bytes | None = None
    ) -> None:
        self._send_with_caption(format_drop(query_name, item), photo)
