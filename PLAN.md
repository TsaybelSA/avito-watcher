# Авито-вотчер на NAS — план

## 1. Выбор решения

**Стек: Python 3.12 + curl_cffi + SQLite + Telegram Bot API, запуск в Docker на NAS (docker compose, restart unless-stopped).**

Почему так:
- **curl_cffi, а не requests**: Авито проверяет TLS/HTTP2-фингерпринт; `requests` (OpenSSL) палится, `curl_cffi` с `impersonate="chrome"` выглядит как браузер. Это главный фактор проходимости с домашнего IP.
- **SQLite**: нулевое администрирование, файл в volume, хватает на сотни тысяч объявлений.
- **Telegram Bot API напрямую** (без aiogram): меньше зависимостей, для отправки сообщений достаточно одного POST.
- **Docker**: одинаково ставится на Synology/QNAP/TrueNAS/Unraid, изолирует зависимости, автозапуск после ребута NAS.
- **Playwright — только fallback** (отдельный образ), т.к. официальные образы Playwright — amd64, на ARM-NAS проблемны.

Почему не альтернативы:
- постоянный Playwright: тяжело (RAM/диск), медленно, на ARM рискованно;
- неофициальный мобильный API: ключи/эндпоинты меняются, тоже банится;
- SaaS/Apify: платно и данные уходят наружу.

## 2. Архитектура

```
docker container (loop) / cron --once
  |
  fetch(query.url)  [curl_cffi impersonate=chrome, cookies, warm-up, jitter]
  |-- 200 + SSR JSON --> parse items
  |-- 403/429/captcha --> backoff, один алерт в Telegram
  |-- нет JSON ---------> fallback: DOM-парсинг / мобильный API (v1.1)
  |
  normalize: id, title, price, currency, url, location, published_at, photo
  |
  local filters: exclude_words, min/max price
  |
  SQLite diff: новые id (глобально по id, дубли между запросами исключены)
  |
  notify: Telegram sendMessage/sendPhoto (per_item или digest)
  |
  heartbeat/logs -> stdout + data/app.log
```

## 3. Структура репозитория

```
avito-watcher/
  PLAN.md
  docker-compose.yml
  Dockerfile               # python:3.12-slim, curl_cffi
  Dockerfile.browser       # опционально, Playwright amd64
  .env.example             # TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, TZ
  config.yaml              # запросы, интервал, фильтры, уведомления
  app/
    __main__.py            # CLI: --once | --loop | --baseline | --check-config
    config.py              # загрузка/валидация yaml + env
    fetch.py               # curl_cffi, cookies, warm-up, детект блокировки
    parse.py               # извлечение SSR JSON, нормализация
    store.py               # SQLite: schema, дифф, история цен, ретеншн
    notify.py              # Telegram, ретраи, форматирование, rate limit
    scheduler.py           # цикл, per-query интервал, jitter, SIGTERM
  tests/
    fixtures/*.html        # снапшоты страниц для парсера
    test_parse.py
    test_store.py
  data/                    # volume: avito.db, cookies.json, debug/, app.log
```

## 4. Конфиг (config.yaml)

```yaml
timezone: Europe/Moscow

poll:
  default_interval_min: 10     # базовый интервал опроса
  jitter_sec: 120              # разброс, чтобы не долбить ровно по часам
  max_pages: 1                 # больше 1-2 не нужно и рискованно
  quiet_hours: "23:00-08:00"   # уведомления копятся до утра

notify:
  mode: per_item               # per_item | digest
  with_photo: false
  digest_every_min: 60         # для digest
  max_per_minute: 20           # защита от флуда Telegram

queries:
  - name: "iphone-13"
    url: "https://www.avito.ru/<город>/telefony?q=iphone+13&s=104"
    enabled: true
    interval_min: 10
    exclude_words: ["обмен", "битый", "на запчасти"]
    min_price: 20000
    max_price: 60000
    require_photo: false
```

Секреты только в `.env` (не в конфиге и не в git):
`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `TELEGRAM_THREAD_ID` (опционально для групп).

## 5. Схема БД

```sql
CREATE TABLE items (
  id            TEXT PRIMARY KEY,
  title         TEXT,
  price         INTEGER,
  currency      TEXT,
  url           TEXT,
  location      TEXT,
  published_at  TEXT,
  photo_url     TEXT,
  first_seen_at TEXT,
  last_seen_at  TEXT,
  notified_at   TEXT,          -- NULL = ещё не уведомляли
  raw           TEXT           -- исходный JSON (для отладки, ретеншн)
);

CREATE TABLE price_history (
  item_id TEXT,
  price   INTEGER,
  seen_at TEXT
);

CREATE TABLE queries_state (
  name          TEXT PRIMARY KEY,
  last_run_at   TEXT,
  last_ok_at    TEXT,
  last_error    TEXT,
  baseline_done INTEGER DEFAULT 0
);
```

## 6. Логика работы

- **Baseline**: первый прогон по запросу записывает всё в БД и помечает `notified_at=now` (тихо, без спама). Дальше уведомляются только новые id.
- **Дедупликация**: глобально по id; одно объявление, подходящее под два запроса, придёт один раз.
- **«Новое»** = id, которого не было в БД (не по дате публикации — надёжнее при перепубликациях).
- **Блокировки**: 403/429/капча -> экспоненциальный backoff (15 мин -> 1 ч -> 3 ч), HTML-дамп в `data/debug/`, один алерт админу в Telegram (не чаще раза в час).
- **Cookie-сессия**: warm-up GET на главную, cookies сохраняются в `data/cookies.json` и переживают рестарт.
- **Ретеншн**: `raw` и `price_history` чистить по возрасту (настраиваемо, по умолчанию 90 дней), чтобы БД не росла на NAS.
- **Формат уведомления**:

```
Новое объявление [iphone-13]
iPhone 13 128GB, отличное состояние
12 500 ₽ · Москва
https://www.avito.ru/...
```

- **Heartbeat**: раз в сутки (опционально) статус «жив, новых за сутки: N, ошибок: M» в тот же чат.

## 7. Этапы работ

| # | Этап | Результат |
|---|------|-----------|
| 1 | Каркас: конфиг, CLI, логирование | `--check-config`, `--once` |
| 2 | Fetch: curl_cffi, cookies, warm-up, детект блокировок, ретраи | стабильный GET поиска |
| 3 | Парсер SSR JSON (`window.__initialData__`), фикстуры | нормализованные items |
| 4 | SQLite: schema, baseline, дифф, история цен, ретеншн | корректный «только новое» |
| 5 | Telegram: формат, photo, ретраи, лимиты, admin-алерты | уведомления в чат |
| 6 | Планировщик: loop, jitter, per-query интервалы, graceful shutdown | сервис живёт сам |
| 7 | Docker: образ, compose, TZ, volume, healthcheck | запуск на NAS |
| 8 | Тест на реальных URL, тюнинг задержек | подтверждённые уведомления |
| 9 | Деплой на NAS + инструкция, наблюдение 24 ч | рабочий сервис |

Оценка: этапы 1–7 — 1–2 рабочих дня; деплой — 30–60 мин.

## 8. Деплой на NAS

```yaml
# docker-compose.yml
services:
  avito-watcher:
    build: .
    container_name: avito-watcher
    restart: unless-stopped
    env_file: .env
    environment:
      - TZ=Europe/Moscow
    volumes:
      - ./data:/app/data
      - ./config.yaml:/app/config.yaml:ro
    logging:
      driver: json-file
      options: { max-size: "10m", max-file: "3" }
```

- Synology DSM 7.2: Container Manager -> Project -> путь `/volume1/docker/avito-watcher`, `docker compose up -d --build`.
- QNAP: Container Station -> Application (compose).
- TrueNAS SCALE: Apps -> Custom App / docker compose.
- Unraid: Docker -> Compose Manager.
- Вариант без Docker (если нет): Python venv + Task Scheduler (`python -m app --once` каждые 10 мин). Менее удобно, но рабочий.

## 9. Риски и митигации

| Риск | Митигация |
|------|-----------|
| 403/капча с IP NAS | домашний IP обычно ок; задержки+jitter, cookies, curl_cffi; при проблемах — мобильный API или прокси |
| Бан по ToS (автосбор запрещён) | 1–2 страницы за цикл, интервал 5–15 мин, без авторизации; понимаем риск блокировки IP |
| Изменился формат SSR JSON | фикстуры + тесты, fallback DOM, алерт админу при поломке парсинга |
| ARM-NAS и Playwright | основной режим без браузера; browser-fallback только x86_64 |
| Флуд Telegram (30 msg/s) | `max_per_minute`, батчинг/дайджест |
| Рост БД на NAS | ретеншн `raw`/`price_history`, VACUUM по расписанию |
| Пропуск объявления | сортировка по дате (s=104), интервал 5–15 мин; объявления обычно живут дольше |

## 10. Границы v1 и что позже

v1: N запросов, baseline, дифф по id, фильтры слов/цены, уведомления (поток или дайджест), алерты о блокировках/поломках, Docker, ретеншн.

v1.1 (по желанию): алерт на снижение цены, несколько чатов/тем, фото в уведомлении, мобильный API как fallback, простая статистика.

## 11. Что нужно от тебя перед стартом

1. **Запросы** — по одному на строку: короткое имя + полный URL из адресной строки Авито после настройки фильтров (город/район, категория, цена от/до, «только с фото», частные/компании).
   Пример: `iphone-13 = https://www.avito.ru/moskva/telefony?q=iphone+13&pmin=20000&pmax=60000&s=104`
2. **Telegram**: токен бота от @BotFather; chat_id и тип (личка/группа/канал). Для группы — бот добавлен и имеет право писать; для канала — админ. Для лички достаточно написать боту `/start` и прислать `getUpdates`-id (найду сам, если дашь токен).
3. **NAS**: модель и ОС/версия, есть ли Docker/Container Manager, архитектура CPU (x86_64 или ARM64), свободное место, путь для данных, часовой пояс, нужен ли SSH-доступ (или я даю 3 команды, запускаешь сам).
4. **Режим**: интервал опроса (5/10/15 мин), тихие часы, поток или дайджест, лимит уведомлений.
5. **Формат**: нужен ли текст + фото, слова-исключения, ограничения по цене на стороне бота.
6. **История цен**: нужно ли отслеживать снижение цены; сколько дней хранить данные.
7. **Прокси**: есть ли (не обязательно с домашним IP); готовность к browser-fallback (~1 ГБ образ), если x86_64.
8. **Тестовый чат** для первых прогонов (можно тот же, что рабочий).

Секреты (токен) после настройки лучше перевыпустить или держать только в `.env` на NAS; в переписку пароли NAS не нужны.

## 12. Критерии приёмки

- Первый прогон тихий (baseline), без шквала сообщений.
- Новое объявление приходит не позже интервал + 2 мин, без дублей, ссылка рабочая.
- 403/капча не роняют сервис: backoff + алерт, после восстановления работа продолжается.
- Контейнер поднимается автоматически после перезагрузки NAS.
- Логи читаемые, БД не растёт бесконтрольно.
