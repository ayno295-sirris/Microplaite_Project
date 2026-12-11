import logging
import threading
from pathlib import Path

from microplaite_ui.services import heartbeat as heartbeat_module
from microplaite_ui.services.heartbeat import Heartbeat


def test_heartbeat_stays_off_without_a_valid_url_file(tmp_path: Path) -> None:
    assert Heartbeat.from_file(tmp_path / "missing") is None
    bad = tmp_path / "bad"
    bad.write_text("hc-ping.com/abc\n", encoding="utf-8")
    assert Heartbeat.from_file(bad) is None
    good = tmp_path / "good"
    good.write_text("https://hc-ping.com/abc\n", encoding="utf-8")
    assert Heartbeat.from_file(good).url == "https://hc-ping.com/abc"


def test_ping_gets_the_url_in_the_background() -> None:
    calls = []
    Heartbeat("https://hc-ping.com/abc", get=calls.append).ping().join()
    assert calls == ["https://hc-ping.com/abc"]


def test_a_slow_ping_is_not_stacked() -> None:
    release = threading.Event()
    heartbeat = Heartbeat("https://hc-ping.com/abc", get=lambda url: release.wait(5))
    first = heartbeat.ping()
    assert heartbeat.ping() is None
    release.set()
    first.join()


def test_failures_are_logged_once_then_recovery(caplog) -> None:
    caplog.set_level(logging.INFO)
    results = [OSError("network unreachable"), OSError("network unreachable"), None]

    def get(url: str) -> None:
        result = results.pop(0)
        if result is not None:
            raise result

    heartbeat = Heartbeat("https://hc-ping.com/abc", get=get)
    for _ in range(3):
        heartbeat.ping().join()
    assert caplog.text.count("Heartbeat ping failed: network unreachable") == 1
    assert "Heartbeat ping works again" in caplog.text


def test_get_url_raises_on_a_non_200_answer(monkeypatch) -> None:
    class Response:
        status = 404

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(heartbeat_module.urllib.request, "urlopen", lambda url, timeout: Response())
    try:
        heartbeat_module.get_url("https://hc-ping.com/abc")
    except OSError as exc:
        assert "HTTP 404" in str(exc)
    else:
        raise AssertionError("a 404 must fail the ping")
