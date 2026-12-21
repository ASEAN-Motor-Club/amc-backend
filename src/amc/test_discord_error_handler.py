import logging as pylogging
import types

import pytest
from django.core.exceptions import DisallowedHost, SuspiciousOperation
from django.test import override_settings

from amc_backend import discord_error_handler as deh
from amc_backend.discord_error_handler import DiscordExceptionHandler


class FakeReporter:
    def __init__(self, *args, **kwargs):
        pass

    def get_traceback_html(self):
        return "<html>report</html>"


@pytest.fixture
def reporter(monkeypatch):
    monkeypatch.setattr(
        deh, "get_exception_reporter_class", lambda request: FakeReporter
    )


def _record(exc, msg="boom", path="/api/bot_events/"):
    rec = pylogging.LogRecord(
        "django.request",
        pylogging.ERROR,
        __file__,
        1,
        msg,
        (),
        (type(exc), exc, None),
    )
    rec.request = types.SimpleNamespace(path=path, META={"REMOTE_ADDR": "127.0.0.1"})
    return rec


def _install_clock(monkeypatch, start=1000.0):
    clock = [start]
    monkeypatch.setattr(deh, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
    return clock


def _handler(tmp_path, **overrides):
    defaults = dict(
        ERROR_REPORT_DIR=str(tmp_path / "reports"),
        DISCORD_ERRORS_WEBHOOK="https://hooks.example.invalid/webhook",
        ERROR_REPORT_DEDUPE_SECONDS=3600,
        ERROR_REPORT_MAX_PER_MINUTE=30,
        ERROR_REPORT_MAX_BYTES=2 * 1024**3,
        ERROR_REPORT_MAX_FILES=50_000,
    )
    defaults.update(overrides)
    with override_settings(**defaults):
        h = DiscordExceptionHandler()
    embeds = []
    h._send_discord_embed = lambda *a, **k: embeds.append(a)
    return h, embeds


def _files(tmp_path):
    d = tmp_path / "reports"
    return list(d.glob("*.html")) if d.exists() else []


def test_disallowed_host_is_not_reported(tmp_path, reporter):
    h, embeds = _handler(tmp_path)
    h.emit(_record(DisallowedHost("Invalid HTTP_HOST header: '100.127.35.95:9000'.")))
    assert _files(tmp_path) == []
    assert not (tmp_path / "reports").exists()
    assert embeds == []


def test_any_suspicious_operation_is_not_reported(tmp_path, reporter):
    h, embeds = _handler(tmp_path)
    h.emit(_record(SuspiciousOperation("suspicious path")))
    assert _files(tmp_path) == []
    assert embeds == []


def test_normal_error_writes_report_and_embed(tmp_path, reporter):
    h, embeds = _handler(tmp_path)
    h.emit(_record(ValueError("bad value")))
    files = _files(tmp_path)
    assert len(files) == 1
    assert files[0].read_text() == "<html>report</html>"
    assert len(embeds) == 1


def test_same_signature_deduped_within_window_then_reported(
    tmp_path, reporter, monkeypatch
):
    clock = _install_clock(monkeypatch)
    h, embeds = _handler(tmp_path, ERROR_REPORT_MAX_PER_MINUTE=100)
    h.emit(_record(ValueError("order 123 not found")))
    # digits normalised -> same signature
    h.emit(_record(ValueError("order 456 not found")))
    assert len(_files(tmp_path)) == 1
    assert len(embeds) == 1

    clock[0] += 3601
    h.emit(_record(ValueError("order 789 not found")))
    assert len(_files(tmp_path)) == 2
    assert len(embeds) == 2


def test_same_signature_different_path_is_distinct(tmp_path, reporter):
    h, embeds = _handler(tmp_path)
    h.emit(_record(ValueError("bad value"), path="/api/a/"))
    h.emit(_record(ValueError("bad value"), path="/api/b/"))
    assert len(_files(tmp_path)) == 2
    assert len(embeds) == 2


def test_per_minute_rate_cap(tmp_path, reporter, monkeypatch):
    clock = _install_clock(monkeypatch)
    h, embeds = _handler(
        tmp_path, ERROR_REPORT_MAX_PER_MINUTE=2, ERROR_REPORT_MAX_FILES=1000
    )
    for letter in "ABCDE":
        h.emit(_record(ValueError(f"err {letter}")))
    assert len(_files(tmp_path)) == 2
    assert len(embeds) == 2

    clock[0] += 61
    h.emit(_record(ValueError("err F")))
    h.emit(_record(ValueError("err G")))
    h.emit(_record(ValueError("err H")))
    assert len(_files(tmp_path)) == 4
    assert len(embeds) == 4


def test_dir_file_cap_skips_report_but_still_embeds(tmp_path, reporter):
    h, embeds = _handler(tmp_path, ERROR_REPORT_MAX_FILES=0)
    h.emit(_record(ValueError("bad value")))
    assert _files(tmp_path) == []
    assert len(embeds) == 1


def test_dir_bytes_cap_skips_report(tmp_path, reporter):
    d = tmp_path / "reports"
    d.mkdir()
    (d / "existing.html").write_text("x" * 64)
    h, embeds = _handler(tmp_path, ERROR_REPORT_MAX_BYTES=32)
    h.emit(_record(ValueError("bad value")))
    assert _files(tmp_path) == [d / "existing.html"]
    assert len(embeds) == 1
