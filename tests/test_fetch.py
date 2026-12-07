from pathlib import Path

from app.fetch import AvitoClient, normalize_avito_url


def test_reset_session_clears_cookies(tmp_path: Path):
    path = tmp_path / "cookies.json"
    path.write_text("{}", encoding="utf-8")
    client = AvitoClient(path)
    old = client.session
    client._reset_session()
    assert client.session is not old
    assert not path.exists()


def test_normalize_mobile_url():
    assert (
        normalize_avito_url("https://m.avito.ru/all/x?context=1")
        == "https://www.avito.ru/all/x?context=1"
    )
    assert (
        normalize_avito_url("https://avito.ru/all/x")
        == "https://www.avito.ru/all/x"
    )
    assert (
        normalize_avito_url("https://www.avito.ru/all/x")
        == "https://www.avito.ru/all/x"
    )
