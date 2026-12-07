from pathlib import Path

from app.bot import BotRunner
from app.config import Config, NotifyConfig, PollConfig, StorageConfig

FIXTURE = Path(__file__).parent / "fixtures" / "search_homepod2.html"
URL = (
    "https://www.avito.ru/moskovskaya_oblast/audio_i_video/"
    "category-apple-homepod-2?s=104"
)


class FakeApi:
    def __init__(self):
        self.calls: list[dict] = []
        self._next_message_id = 10

    def send(self, chat_id, text, markup=None):
        self.calls.append(
            {
                "type": "send",
                "chat": str(chat_id),
                "text": text,
                "markup": markup,
            }
        )
        message_id = self._next_message_id
        self._next_message_id += 1
        return {"ok": True, "result": {"message_id": message_id}}

    def edit(self, chat_id, message_id, text, markup=None):
        self.calls.append(
            {
                "type": "edit",
                "chat": str(chat_id),
                "message_id": message_id,
                "text": text,
                "markup": markup,
            }
        )
        return {"ok": True}

    def answer(self, callback_id, text=""):
        self.calls.append(
            {"type": "answer", "callback_id": str(callback_id), "text": text}
        )
        return {"ok": True}

    def delete(self, chat_id, message_id):
        self.calls.append(
            {
                "type": "delete",
                "chat": str(chat_id),
                "message_id": message_id,
            }
        )
        return {"ok": True}

    def get_updates(self, offset, timeout=25):
        return []

    def set_commands(self):
        self.calls.append({"type": "commands"})


class FakeAvito:
    def __init__(self, page: str):
        self.page = page

    def get_html(self, url: str) -> str:
        return self.page


def make_bot(tmp_path: Path):
    cfg = Config(
        timezone="Europe/Moscow",
        poll=PollConfig(),
        notify=NotifyConfig(),
        storage=StorageConfig(),
        queries=[],
        telegram_token="token",
        telegram_chat_id="100",
        telegram_thread_id=None,
        data_dir=tmp_path,
    )
    api = FakeApi()
    bot = BotRunner(
        cfg,
        tmp_path / "bot.db",
        api=api,
        avito=FakeAvito(FIXTURE.read_text(encoding="utf-8")),
    )
    return bot, api


def message(chat_id, text):
    return {"message": {"chat": {"id": chat_id}, "text": text}}


def callback(chat_id, data, message_id=10):
    return {
        "callback_query": {
            "id": "cb",
            "data": data,
            "message": {"chat": {"id": chat_id}, "message_id": message_id},
        }
    }


def texts(api: FakeApi) -> str:
    return "\n".join(call.get("text") or "" for call in api.calls)


def test_start_and_add_search_uses_single_message(tmp_path: Path):
    bot, api = make_bot(tmp_path)
    bot.handle(message(100, "/start"))
    assert "Авито-вотчер" in texts(api)

    bot.handle(callback(100, "add"))
    bot.handle(message(100, URL))
    assert "Нашёл поиск" in texts(api)

    bot.handle(callback(100, "add_save", message_id=11))
    searches = bot.store.list_searches()
    assert len(searches) == 1
    assert searches[0]["url"] == URL
    assert "Apple homepod 2" in searches[0]["name"]

    sends = [call for call in api.calls if call["type"] == "send"]
    deletes = [call for call in api.calls if call["type"] == "delete"]
    assert len(sends) == 2
    assert len(deletes) == 1
    assert deletes[0]["message_id"] == 10
    assert bot.store.get_meta("panel:100") == "11"
    assert any(call["type"] == "edit" for call in api.calls)
    bot.store.close()


def test_command_moves_panel_to_end(tmp_path: Path):
    bot, api = make_bot(tmp_path)
    bot.handle(message(100, "/start"))
    first_id = bot.store.get_meta("panel:100")
    assert first_id == "10"

    bot.handle(message(100, "/list"))
    deletes = [call for call in api.calls if call["type"] == "delete"]
    sends = [call for call in api.calls if call["type"] == "send"]
    assert len(deletes) == 1
    assert str(deletes[0]["message_id"]) == first_id
    assert len(sends) == 2
    assert bot.store.get_meta("panel:100") == "11"
    assert "Пока нет" in sends[-1]["text"]
    bot.store.close()


def test_rename_interval_toggle_url_delete(tmp_path: Path):
    bot, api = make_bot(tmp_path)
    search_id = bot.store.add_search("Старый", URL, interval_min=5)

    bot.handle(callback(100, f"ren:{search_id}"))
    bot.handle(message(100, "Новый поиск"))
    assert bot.store.get_search(search_id)["name"] == "Новый поиск"

    bot.handle(callback(100, f"int:{search_id}"))
    bot.handle(callback(100, f"si:{search_id}:15"))
    assert bot.store.get_search(search_id)["interval_min"] == 15

    bot.handle(callback(100, f"toggle:{search_id}"))
    assert bot.store.get_search(search_id)["enabled"] == 0

    bot.store.set_query_state("Новый поиск", baseline_done=1)
    new_url = URL + "&p=2"
    bot.handle(callback(100, f"url:{search_id}"))
    bot.handle(message(100, new_url))
    assert "Новый URL" in texts(api)
    bot.handle(callback(100, "url_save"))
    assert bot.store.get_search(search_id)["url"] == new_url
    assert not bot.store.baseline_done("Новый поиск")

    bot.handle(callback(100, f"delok:{search_id}"))
    assert bot.store.get_search(search_id) is None
    bot.store.close()


def test_other_chat_is_ignored(tmp_path: Path):
    bot, api = make_bot(tmp_path)
    bot.handle(message(999, "/start"))
    assert api.calls == []
    bot.store.close()
