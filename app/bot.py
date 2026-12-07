from __future__ import annotations

import html
import json
import logging
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

from curl_cffi import requests as creq

from .config import Config
from .fetch import AvitoClient, FetchError, normalize_avito_url
from .parse import ParseError, extract_items, extract_search_meta
from .store import Store

log = logging.getLogger(__name__)

API = "https://api.telegram.org/bot{token}/{method}"
DEFAULT_INTERVALS = (5, 10, 15, 30, 60)


def _esc(value: str | None) -> str:
    return html.escape(value or "")


def _fmt_ts(value: str | None) -> str:
    if not value:
        return "ещё не было"
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%d.%m.%Y %H:%M")
    except ValueError:
        return value


class BotApi:
    def __init__(self, token: str):
        self.token = token
        self.session = creq.Session(impersonate="chrome")

    def call(self, method: str, data: dict | None = None) -> dict:
        url = API.format(token=self.token, method=method)
        last_error: object = None
        for _ in range(3):
            try:
                response = self.session.post(url, data=data, timeout=60)
            except Exception as exc:
                last_error = exc
                log.warning("telegram %s error: %s", method, exc)
                time.sleep(2)
                continue
            if response.status_code == 200:
                payload = response.json()
                if payload.get("ok"):
                    return payload
                description = str(payload.get("description") or "")
                if "message is not modified" in description.lower():
                    return {"ok": True}
                last_error = description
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
                try:
                    description = str(response.json().get("description") or "")
                except Exception:
                    description = response.text[:200]
                if "message is not modified" in description.lower():
                    return {"ok": True}
                last_error = f"HTTP {response.status_code}: {description[:200]}"
                if response.status_code == 400 and (
                    "message to edit not found" in description.lower()
                    or "message can't be edited" in description.lower()
                    or "message to delete not found" in description.lower()
                    or "message can't be deleted" in description.lower()
                ):
                    raise RuntimeError(f"telegram {method} failed: {last_error}")
                log.warning("telegram %s failed: %s", method, last_error)
                time.sleep(1)
        raise RuntimeError(f"telegram {method} failed: {last_error}")

    def send(self, chat_id, text: str, markup: dict | None = None) -> dict:
        data = {
            "chat_id": chat_id,
            "text": text[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }
        if markup is not None:
            data["reply_markup"] = json.dumps(markup, ensure_ascii=False)
        return self.call("sendMessage", data)

    def edit(
        self, chat_id, message_id, text: str, markup: dict | None = None
    ) -> dict:
        data = {
            "chat_id": chat_id,
            "message_id": message_id,
            "text": text[:4096],
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
        }
        if markup is not None:
            data["reply_markup"] = json.dumps(markup, ensure_ascii=False)
        return self.call("editMessageText", data)

    def answer(self, callback_id, text: str = "") -> dict:
        data = {"callback_query_id": callback_id}
        if text:
            data["text"] = text[:200]
        return self.call("answerCallbackQuery", data)

    def delete(self, chat_id, message_id) -> dict:
        return self.call(
            "deleteMessage",
            {"chat_id": chat_id, "message_id": message_id},
        )

    def get_updates(self, offset: int, timeout: int = 25) -> list[dict]:
        response = self.session.post(
            API.format(token=self.token, method="getUpdates"),
            data={
                "offset": offset,
                "timeout": timeout,
                "allowed_updates": json.dumps(["message", "callback_query"]),
            },
            timeout=timeout + 20,
        )
        payload = response.json()
        if not payload.get("ok"):
            raise RuntimeError(payload.get("description") or "getUpdates failed")
        return payload.get("result") or []

    def set_commands(self) -> None:
        commands = [
            {"command": "start", "description": "Меню"},
            {"command": "list", "description": "Мои поиски"},
            {"command": "cancel", "description": "Отмена"},
        ]
        self.call(
            "setMyCommands",
            {"commands": json.dumps(commands, ensure_ascii=False)},
        )


class BotRunner(threading.Thread):
    def __init__(
        self,
        cfg: Config,
        db_path: Path,
        api: BotApi | None = None,
        avito: AvitoClient | None = None,
    ):
        super().__init__(name="telegram-bot", daemon=True)
        self.cfg = cfg
        self.chat_id = str(cfg.telegram_chat_id or "")
        self.api = api or BotApi(cfg.telegram_token)
        self.store = Store(db_path, cfg.storage.retention_days)
        self.avito = avito or AvitoClient(
            cfg.data_dir / "cookies_bot.json",
            timeout=cfg.poll.request_timeout_sec,
            max_pow_seconds=cfg.poll.max_pow_seconds,
        )
        self._pending: dict[str, dict] = {}
        self._panel_ids: dict[str, int] = {}
        self._fresh_panels: set[str] = set()

    def run(self) -> None:
        try:
            self.api.set_commands()
        except Exception as exc:
            log.warning("setMyCommands failed: %s", exc)
        offset = int(self.store.get_meta("tg_offset") or 0)
        log.info("telegram bot polling started (offset=%s)", offset)
        while True:
            try:
                updates = self.api.get_updates(offset)
            except Exception as exc:
                log.warning("getUpdates failed: %s", exc)
                time.sleep(5)
                continue
            for update in updates:
                offset = int(update["update_id"]) + 1
                self.store.set_meta("tg_offset", str(offset))
                try:
                    self.handle(update)
                except Exception:
                    log.exception("telegram update failed")

    # -- single editable UI message -------------------------------------

    def _panel_id(self, chat_id: str) -> int | None:
        if chat_id not in self._panel_ids:
            stored = self.store.get_meta(f"panel:{chat_id}")
            if stored and stored.isdigit():
                self._panel_ids[chat_id] = int(stored)
        return self._panel_ids.get(chat_id)

    def _set_panel(self, chat_id: str, message_id) -> None:
        try:
            value = int(message_id)
        except (TypeError, ValueError):
            return
        self._panel_ids[chat_id] = value
        self.store.set_meta(f"panel:{chat_id}", str(value))

    def _forget_panel(self, chat_id: str) -> None:
        self._panel_ids.pop(chat_id, None)
        self.store.set_meta(f"panel:{chat_id}", "")

    def _show(self, chat_id: str, text: str, markup: dict | None = None) -> None:
        fresh = chat_id in self._fresh_panels
        self._fresh_panels.discard(chat_id)
        message_id = self._panel_id(chat_id)
        if message_id is not None and fresh:
            try:
                self.api.delete(chat_id, message_id)
            except Exception as exc:
                log.warning("panel delete failed: %s", exc)
            self._forget_panel(chat_id)
            message_id = None
        if message_id is not None:
            try:
                self.api.edit(chat_id, message_id, text, markup)
                return
            except Exception as exc:
                log.warning("panel edit failed: %s", exc)
                self._forget_panel(chat_id)
        result = self.api.send(chat_id, text, markup) or {}
        new_id = (result.get("result") or {}).get("message_id")
        if new_id:
            self._set_panel(chat_id, new_id)

    # -- update handling ------------------------------------------------

    def handle(self, update: dict) -> None:
        callback = update.get("callback_query")
        if callback:
            self.handle_callback(callback)
            return
        message = update.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id") or "")
        if not self._allowed(chat_id):
            return
        text = (message.get("text") or "").strip()
        self._fresh_panels.add(chat_id)
        try:
            if text.startswith("/"):
                command = text.split()[0].split("@")[0].lower()
                if command in ("/start", "/menu", "/search"):
                    self._pending.pop(chat_id, None)
                    self.send_menu(chat_id)
                elif command in ("/list", "/searches"):
                    self._pending.pop(chat_id, None)
                    self.send_list(chat_id)
                elif command == "/cancel":
                    self._pending.pop(chat_id, None)
                    self.send_menu(chat_id)
                else:
                    self.send_menu(chat_id)
                return
            state = self._pending.get(chat_id)
            if state:
                self.handle_text(chat_id, state, text)
                return
            self.send_menu(chat_id)
        finally:
            self._fresh_panels.discard(chat_id)

    def _allowed(self, chat_id: str) -> bool:
        return bool(self.chat_id) and chat_id == self.chat_id

    def _cancel_markup(self, callback_data: str) -> dict:
        return {
            "inline_keyboard": [[{"text": "Отмена", "callback_data": callback_data}]]
        }

    def send_menu(self, chat_id: str) -> None:
        markup = {
            "inline_keyboard": [
                [{"text": "Добавить поиск", "callback_data": "add"}],
                [{"text": "Мои поиски", "callback_data": "list"}],
            ]
        }
        self._show(
            chat_id,
            "<b>Авито-вотчер</b>\nСлежу за новыми объявлениями по твоим поискам.",
            markup,
        )

    def send_list(self, chat_id: str) -> None:
        searches = self.store.list_searches()
        if not searches:
            markup = {
                "inline_keyboard": [
                    [{"text": "Добавить поиск", "callback_data": "add"}]
                ]
            }
            self._show(chat_id, "Пока нет отслеживаемых поисков.", markup)
            return
        keyboard = []
        for row in searches:
            status = "вкл" if row["enabled"] else "выкл"
            keyboard.append(
                [
                    {
                        "text": f"{row['name']} · {row['interval_min']} мин · {status}",
                        "callback_data": f"s:{row['id']}",
                    }
                ]
            )
        keyboard.append([{"text": "Добавить поиск", "callback_data": "add"}])
        self._show(
            chat_id,
            f"<b>Мои поиски</b> ({len(searches)})",
            {"inline_keyboard": keyboard},
        )

    def _card(self, row) -> tuple[str, dict]:
        state = self.store.query_state(row["name"])
        status = "активен" if row["enabled"] else "выключен"
        lines = [
            f"<b>{_esc(row['name'])}</b>",
            f"<code>{_esc(row['url'])}</code>",
            f"Интервал: {row['interval_min']} мин",
            f"Статус: {status}",
        ]
        if state:
            lines.append(f"Последний опрос: {_fmt_ts(state['last_run_at'])}")
            if state["last_error"]:
                lines.append(f"Ошибка: {_esc(state['last_error'])}")
            elif state["last_ok_at"]:
                lines.append(f"Успешный опрос: {_fmt_ts(state['last_ok_at'])}")
        markup = {
            "inline_keyboard": [
                [
                    {
                        "text": "Переименовать",
                        "callback_data": f"ren:{row['id']}",
                    },
                    {"text": "Изменить URL", "callback_data": f"url:{row['id']}"},
                ],
                [
                    {"text": "Интервал", "callback_data": f"int:{row['id']}"},
                    {
                        "text": "Выключить" if row["enabled"] else "Включить",
                        "callback_data": f"toggle:{row['id']}",
                    },
                ],
                [{"text": "Удалить", "callback_data": f"del:{row['id']}"}],
                [{"text": "Назад", "callback_data": "list"}],
            ]
        }
        return "\n".join(line for line in lines if line), markup

    def send_card(self, chat_id: str, search_id: int) -> None:
        row = self.store.get_search(search_id)
        if row is None:
            self.send_list(chat_id)
            return
        text, markup = self._card(row)
        self._show(chat_id, text, markup)

    def _edit_card(self, chat_id: str, message_id, search_id: int) -> None:
        if message_id:
            self._set_panel(chat_id, message_id)
        self.send_card(chat_id, search_id)

    def handle_callback(self, callback: dict) -> None:
        callback_id = callback.get("id")
        message = callback.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id") or "")
        message_id = message.get("message_id")
        data = str(callback.get("data") or "")
        if not self._allowed(chat_id):
            try:
                self.api.answer(callback_id, "Нет доступа")
            except Exception:
                pass
            return
        if message_id:
            self._set_panel(chat_id, message_id)
        parts = data.split(":")
        action = parts[0]
        toast = ""
        try:
            if action not in ("add_save", "url_save"):
                self._pending.pop(chat_id, None)
            if action == "menu":
                self.send_menu(chat_id)
            elif action == "list":
                self.send_list(chat_id)
            elif action == "add":
                self._pending[chat_id] = {"action": "add_url"}
                self._show(
                    chat_id,
                    "Отправь ссылку на поисковую выдачу Авито.\n"
                    "Например: https://www.avito.ru/moskovskaya_oblast/...?s=104",
                    self._cancel_markup("menu"),
                )
            elif action == "s":
                self._edit_card(chat_id, message_id, int(parts[1]))
            elif action == "ren":
                search_id = int(parts[1])
                row = self.store.get_search(search_id)
                if row is None:
                    self.send_list(chat_id)
                    return
                self._pending[chat_id] = {
                    "action": "rename",
                    "search_id": search_id,
                }
                self._show(
                    chat_id,
                    f"Отправь новое название для «{_esc(row['name'])}».",
                    self._cancel_markup(f"s:{search_id}"),
                )
            elif action == "url":
                search_id = int(parts[1])
                row = self.store.get_search(search_id)
                if row is None:
                    self.send_list(chat_id)
                    return
                self._pending[chat_id] = {
                    "action": "url",
                    "search_id": search_id,
                }
                self._show(
                    chat_id,
                    "Отправь новый URL поиска Авито. "
                    "Первый сбор по нему пройдёт тихо.",
                    self._cancel_markup(f"s:{search_id}"),
                )
            elif action == "int":
                self._send_intervals(chat_id, int(parts[1]))
            elif action == "si":
                search_id = int(parts[1])
                minutes = int(parts[2])
                self.store.update_search(search_id, interval_min=minutes)
                log.info("bot: search %s interval -> %s min", search_id, minutes)
                self._edit_card(chat_id, message_id, search_id)
                toast = "Интервал обновлён"
            elif action == "toggle":
                search_id = int(parts[1])
                row = self.store.get_search(search_id)
                if row is None:
                    self.send_list(chat_id)
                    return
                enabled = 0 if row["enabled"] else 1
                self.store.update_search(search_id, enabled=enabled)
                log.info("bot: search %s enabled=%s", search_id, bool(enabled))
                self._edit_card(chat_id, message_id, search_id)
                toast = "Включено" if enabled else "Выключено"
            elif action == "del":
                search_id = int(parts[1])
                row = self.store.get_search(search_id)
                if row is None:
                    self.send_list(chat_id)
                    return
                markup = {
                    "inline_keyboard": [
                        [
                            {
                                "text": "Удалить",
                                "callback_data": f"delok:{search_id}",
                            },
                            {
                                "text": "Отмена",
                                "callback_data": f"s:{search_id}",
                            },
                        ]
                    ]
                }
                self._show(
                    chat_id,
                    f"Удалить поиск «{_esc(row['name'])}»?\n"
                    "История объявлений останется в базе.",
                    markup,
                )
            elif action == "delok":
                deleted = self.store.delete_search(int(parts[1]))
                if deleted:
                    log.info("bot: deleted search %r", deleted["name"])
                    toast = "Удалено"
                self.send_list(chat_id)
            elif action == "add_save":
                self._save_new(chat_id)
                toast = "Поиск добавлен"
            elif action == "url_save":
                self._save_url_change(chat_id)
                toast = "URL обновлён"
            else:
                self.send_menu(chat_id)
        except (ValueError, KeyError) as exc:
            log.warning("bad callback %r: %s", data, exc)
            self.send_menu(chat_id)
        finally:
            try:
                self.api.answer(callback_id, toast)
            except Exception as exc:
                log.warning("answer callback failed: %s", exc)

    def _send_intervals(self, chat_id: str, search_id: int) -> None:
        row = self.store.get_search(search_id)
        if row is None:
            self.send_list(chat_id)
            return
        buttons = [
            {
                "text": f"{minutes} мин",
                "callback_data": f"si:{search_id}:{minutes}",
            }
            for minutes in DEFAULT_INTERVALS
        ]
        keyboard = [
            buttons[:3],
            buttons[3:],
            [{"text": "Назад", "callback_data": f"s:{search_id}"}],
        ]
        self._show(
            chat_id,
            f"Интервал для «{_esc(row['name'])}»:",
            {"inline_keyboard": keyboard},
        )

    def handle_text(self, chat_id: str, state: dict, text: str) -> None:
        action = state.get("action")
        if action == "add_url":
            self._preview_new(chat_id, text)
        elif action == "rename":
            self._rename(chat_id, state, text)
        elif action == "url":
            self._preview_url_change(chat_id, state, text)
        else:
            self._pending.pop(chat_id, None)
            self.send_menu(chat_id)

    def _valid_url(self, url: str) -> bool:
        if not url.startswith(("http://", "https://")):
            return False
        host = (urlparse(url).hostname or "").lower()
        return host == "avito.ru" or host.endswith(".avito.ru")

    def _guess_name(self, url: str) -> str:
        parts = [part for part in urlparse(url).path.split("/") if part]
        slug = unquote(parts[-1]) if parts else "Поиск Авито"
        slug = (
            slug.replace("category-", "")
            .replace("_", " ")
            .replace("-", " ")
            .strip()
        )
        return (slug or "Поиск Авито")[:80]

    def _probe(self, url: str) -> tuple[str, str, bool, str]:
        try:
            page = self.avito.get_html(url)
            meta = extract_search_meta(page)
            count = meta.get("count") or len(extract_items(page))
            extra = int(meta.get("extra_count") or 0)
            count_text = str(count)
            if extra:
                count_text += f" (из них {extra} в других городах)"
            name = meta.get("name") or self._guess_name(url)
            return name[:80], count_text, True, ""
        except (FetchError, ParseError) as exc:
            return self._guess_name(url), "0", False, str(exc)
        except Exception as exc:
            return self._guess_name(url), "0", False, str(exc)

    def _unique_name(self, base: str) -> str:
        base = (base or "Поиск").strip()[:80]
        name = base
        index = 2
        while self.store.get_search_by_name(name):
            suffix = f" ({index})"
            name = base[: 80 - len(suffix)] + suffix
            index += 1
        return name

    def _preview_new(self, chat_id: str, url: str) -> None:
        url = normalize_avito_url(url.strip())
        if not self._valid_url(url):
            self._pending[chat_id] = {"action": "add_url"}
            self._show(
                chat_id,
                "Это не похоже на ссылку Авито. Пришли URL вида "
                "https://www.avito.ru/...",
                self._cancel_markup("menu"),
            )
            return
        self._show(chat_id, "Проверяю ссылку…")
        name, count, verified, error = self._probe(url)
        self._pending[chat_id] = {
            "action": "add_confirm",
            "url": url,
            "name": name,
        }
        if verified:
            text = (
                f"Нашёл поиск:\n<b>{_esc(name)}</b>\n"
                f"Объявлений сейчас: {count}\n<code>{_esc(url)}</code>"
            )
            save_text = "Сохранить"
        else:
            text = (
                f"Не смог проверить ссылку ({_esc(error)}).\n"
                f"Название: <b>{_esc(name)}</b>\n<code>{_esc(url)}</code>"
            )
            save_text = "Сохранить без проверки"
        self._show(
            chat_id,
            text,
            {
                "inline_keyboard": [
                    [
                        {"text": save_text, "callback_data": "add_save"},
                        {"text": "Отмена", "callback_data": "menu"},
                    ]
                ]
            },
        )

    def _save_new(self, chat_id: str) -> None:
        state = self._pending.pop(chat_id, None) or {}
        url = state.get("url")
        if not url:
            self.send_menu(chat_id)
            return
        name = self._unique_name(state.get("name") or self._guess_name(url))
        search_id = self.store.add_search(
            name=name,
            url=url,
            interval_min=max(1, self.cfg.poll.default_interval_min),
        )
        log.info("bot: added search id=%s name=%r url=%s", search_id, name, url)
        self.send_card(chat_id, search_id)

    def _rename(self, chat_id: str, state: dict, text: str) -> None:
        search_id = int(state["search_id"])
        row = self.store.get_search(search_id)
        if row is None:
            self._pending.pop(chat_id, None)
            self.send_list(chat_id)
            return
        name = text.strip()
        if not name or len(name) > 80:
            self._pending[chat_id] = state
            self._show(
                chat_id,
                "Название должно быть от 1 до 80 символов. Пришли другое.",
                self._cancel_markup(f"s:{search_id}"),
            )
            return
        existing = self.store.get_search_by_name(name)
        if existing and existing["id"] != search_id:
            self._pending[chat_id] = state
            self._show(
                chat_id,
                "Такое название уже занято. Пришли другое.",
                self._cancel_markup(f"s:{search_id}"),
            )
            return
        if not self.store.rename_search(search_id, name):
            self._pending[chat_id] = state
            self._show(
                chat_id,
                "Не получилось переименовать. Пришли другое название.",
                self._cancel_markup(f"s:{search_id}"),
            )
            return
        self._pending.pop(chat_id, None)
        log.info("bot: renamed search id=%s to %r", search_id, name)
        self.send_card(chat_id, search_id)

    def _preview_url_change(self, chat_id: str, state: dict, text: str) -> None:
        search_id = int(state["search_id"])
        row = self.store.get_search(search_id)
        if row is None:
            self._pending.pop(chat_id, None)
            self.send_list(chat_id)
            return
        url = normalize_avito_url(text.strip())
        if not self._valid_url(url):
            self._pending[chat_id] = state
            self._show(
                chat_id,
                "Это не похоже на ссылку Авито. Пришли URL вида "
                "https://www.avito.ru/...",
                self._cancel_markup(f"s:{search_id}"),
            )
            return
        self._show(chat_id, "Проверяю ссылку…")
        name, count, verified, error = self._probe(url)
        self._pending[chat_id] = {
            "action": "url_confirm",
            "search_id": search_id,
            "url": url,
        }
        if verified:
            text_out = (
                f"Новый URL для «{_esc(row['name'])}»:\n"
                f"<code>{_esc(url)}</code>\nОбъявлений сейчас: {count}"
            )
            save_text = "Сохранить"
        else:
            text_out = (
                f"Не смог проверить ссылку ({_esc(error)}).\n"
                f"<code>{_esc(url)}</code>"
            )
            save_text = "Сохранить без проверки"
        self._show(
            chat_id,
            text_out,
            {
                "inline_keyboard": [
                    [
                        {"text": save_text, "callback_data": "url_save"},
                        {
                            "text": "Отмена",
                            "callback_data": f"s:{search_id}",
                        },
                    ]
                ]
            },
        )

    def _save_url_change(self, chat_id: str) -> None:
        state = self._pending.pop(chat_id, None) or {}
        search_id = int(state.get("search_id") or 0)
        url = state.get("url")
        row = self.store.get_search(search_id) if search_id else None
        if row is None or not url:
            self.send_menu(chat_id)
            return
        self.store.update_search(search_id, url=url)
        self.store.reset_query_state(row["name"])
        log.info("bot: url changed for search id=%s", search_id)
        self.send_card(chat_id, search_id)
