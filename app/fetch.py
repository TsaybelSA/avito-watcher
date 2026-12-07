from __future__ import annotations

import base64
import hashlib
import json
import logging
import random
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from curl_cffi import requests as creq

log = logging.getLogger(__name__)

AVITO = "https://www.avito.ru"

BROWSER_HEADERS = {
    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
    "image/avif,image/webp,*/*;q=0.8",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "same-origin",
    "Sec-Fetch-User": "?1",
    "Upgrade-Insecure-Requests": "1",
    "Referer": AVITO + "/",
}


def normalize_avito_url(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    if host in ("avito.ru", "m.avito.ru"):
        host = "www.avito.ru"
    if not host:
        return url
    query = parsed.query
    if "s" not in parse_qs(query, keep_blank_values=True):
        query = f"{query}&s=104" if query else "s=104"
    return parsed._replace(netloc=host, query=query).geturl()


class FetchError(Exception):
    pass


class BlockedError(FetchError):
    def __init__(self, message: str, retry_after: int = 300):
        super().__init__(message)
        self.retry_after = retry_after


def _jwt_payload(jwt: str) -> dict:
    part = jwt.split(".")[1]
    part += "=" * (-len(part) % 4)
    return json.loads(base64.urlsafe_b64decode(part))


def _solve_nonce(target: str, complexity: int, max_seconds: int) -> int:
    prefix = "0" * complexity
    deadline = time.monotonic() + max_seconds
    nonce = 0
    while True:
        digest = hashlib.sha256(f"{target}:{nonce}".encode()).hexdigest()
        if digest.startswith(prefix):
            return nonce
        nonce += 1
        if nonce % 50000 == 0 and time.monotonic() > deadline:
            raise BlockedError("proof-of-work time limit exceeded")


class AvitoClient:
    def __init__(
        self,
        cookies_path: Path,
        timeout: int = 40,
        max_pow_seconds: int = 120,
    ):
        self.timeout = timeout
        self.max_pow_seconds = max_pow_seconds
        self.cookies_path = cookies_path
        self.session = self._new_session()
        self._load_cookies()

    def _new_session(self) -> creq.Session:
        session = creq.Session(impersonate="chrome")
        session.headers.update(BROWSER_HEADERS)
        return session

    def _reset_session(self) -> None:
        try:
            self.session.close()
        except Exception:
            pass
        self.session = self._new_session()
        try:
            self.cookies_path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("cannot remove cookies: %s", exc)
        log.info("session reset: cookies cleared")

    def _load_cookies(self) -> None:
        try:
            data = json.loads(self.cookies_path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data:
                self.session.cookies.update(data)
        except FileNotFoundError:
            return
        except Exception as exc:
            log.warning("cannot load cookies: %s", exc)

    def _save_cookies(self) -> None:
        try:
            self.cookies_path.parent.mkdir(parents=True, exist_ok=True)
            self.cookies_path.write_text(
                json.dumps(self.session.cookies.get_dict()), encoding="utf-8"
            )
        except Exception as exc:
            log.warning("cannot save cookies: %s", exc)

    def get_html(self, url: str) -> str:
        url = normalize_avito_url(url)
        parsed = urlparse(url)
        base = f"{parsed.scheme}://{parsed.netloc}"
        last_status = None
        rotated = False
        for attempt in range(5):
            try:
                response = self.session.get(url, timeout=self.timeout)
            except Exception as exc:
                raise FetchError(f"request failed: {exc}") from exc
            last_status = response.status_code
            if response.status_code == 200:
                self._save_cookies()
                return response.text
            if response.status_code == 439:
                log.warning("firewall challenge (439), attempt %s", attempt + 1)
                self._solve_pow(base)
                continue
            if response.status_code in (403, 429):
                if not rotated:
                    rotated = True
                    log.warning(
                        "blocked with HTTP %s: rotating session",
                        response.status_code,
                    )
                    self._reset_session()
                    time.sleep(random.uniform(1.0, 3.0))
                    continue
                retry_after = int(response.headers.get("retry-after") or 300)
                raise BlockedError(
                    f"blocked with HTTP {response.status_code}"
                    f" (retry-after {retry_after}s)",
                    retry_after,
                )
            raise FetchError(f"unexpected HTTP {response.status_code}")
        raise BlockedError(f"could not pass firewall (last status {last_status})")

    def _solve_pow(self, base: str) -> None:
        challenge = self.session.cookies.get("pow_challenge")
        if not challenge:
            raise BlockedError("no pow_challenge cookie")
        response = self.session.post(
            base + "/web/3/firewallPow/get",
            json={"challenge": challenge},
            timeout=self.timeout,
        )
        if response.status_code != 200:
            raise BlockedError(f"pow get failed: HTTP {response.status_code}")
        try:
            jwt = response.json()["success"]["result"]["challenge_jwt"]
            payload = _jwt_payload(jwt)
            target = str(payload["id"])
            complexity = int(payload["compl"])
        except Exception as exc:
            raise BlockedError(f"bad pow payload: {exc}") from exc
        if complexity > 8:
            raise BlockedError(f"pow complexity too high: {complexity}")
        nonce = _solve_nonce(target, complexity, self.max_pow_seconds)
        response = self.session.post(
            base + "/web/3/firewallPow/verify",
            json={"challenge": jwt, "nonce": nonce},
            timeout=self.timeout,
        )
        if response.status_code != 200:
            raise BlockedError(f"pow verify failed: HTTP {response.status_code}")
        try:
            verified = bool(response.json()["success"]["result"]["verified"])
        except Exception:
            verified = False
        if not verified:
            raise BlockedError("pow not verified")
        self._save_cookies()
        log.info("firewall solved (complexity=%s, nonce=%s)", complexity, nonce)

    def get_bytes(self, url: str) -> bytes | None:
        try:
            response = self.session.get(url, timeout=self.timeout)
        except Exception as exc:
            log.warning("image download failed: %s", exc)
            return None
        if response.status_code == 200 and response.content:
            return response.content
        log.warning("image download HTTP %s", response.status_code)
        return None
