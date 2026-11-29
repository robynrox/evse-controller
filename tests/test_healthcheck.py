"""Container health probe tries the normal and fallback web ports."""

from unittest.mock import patch

from evse_controller import healthcheck


class _Response:
    def __init__(self, status: int = 200) -> None:
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_probe_returns_true_for_http_200():
    with patch("urllib.request.urlopen", return_value=_Response(200)):
        assert healthcheck.probe(5000) is True


def test_probe_returns_false_for_non_200():
    with patch("urllib.request.urlopen", return_value=_Response(503)):
        assert healthcheck.probe(5000) is False


def test_check_falls_back_to_5001():
    def fake_urlopen(url, timeout=0):
        if ":5000/" in url:
            raise ConnectionError("refused")
        return _Response(200)

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        assert healthcheck.check((5000, 5001)) is True


def test_check_fails_when_both_ports_are_down():
    with patch(
        "urllib.request.urlopen", side_effect=ConnectionError("refused")
    ):
        assert healthcheck.check((5000, 5001)) is False


def test_ports_can_be_overridden(monkeypatch):
    monkeypatch.setenv("EVSE_HEALTH_PORTS", "6000, 6001")
    assert healthcheck.ports() == (6000, 6001)


def test_invalid_overrides_fall_back_to_defaults(monkeypatch):
    monkeypatch.setenv("EVSE_HEALTH_PORTS", "not-a-port")
    assert healthcheck.ports() == healthcheck.DEFAULT_PORTS
