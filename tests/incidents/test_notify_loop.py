"""Tests for the notify loop: rate limit, per-run cap and durable marks.

The fake database has real transaction semantics (marks vanish unless
committed). The loop would act on every pending incident, so it must not
run against a live database here.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from telcoscope.incidents import notifier, run


class FakeDB:
    """Stands in for a psycopg connection and its cursor."""

    def __init__(self, n):
        self.pending = [{"incident_id": i} for i in range(n)]
        self.staged, self.committed = [], []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, *_):
        if exc_type is None:
            self.commit()
        self.staged = []

    def cursor(self):
        cur = MagicMock()
        cur.__enter__.return_value = cur
        cur.__exit__.return_value = False
        cur.execute = self.execute
        cur.fetchall = lambda: self.pending
        return cur

    def execute(self, sql, params=None):
        if sql == run._MARK_NOTIFIED:
            self.staged.append(params["incident_id"])

    def commit(self):
        self.committed += self.staged
        self.staged = []


@pytest.fixture
def loop(monkeypatch):
    """Return a runner: loop(n) processes n pending incidents."""
    monkeypatch.delenv("INCIDENT_NOTIFY_SLEEP_SECONDS", raising=False)
    monkeypatch.delenv("INCIDENT_NOTIFY_MAX_PER_RUN", raising=False)
    monkeypatch.setattr(notifier, "_WEBHOOK_URL", "http://stub.invalid/")
    monkeypatch.setattr(run, "verify_endpoint", MagicMock())
    monkeypatch.setattr(run, "notify", MagicMock(return_value=True))
    monkeypatch.setattr(run.time, "sleep", MagicMock())

    def go(n):
        go.db = FakeDB(n)
        monkeypatch.setattr(run.psycopg, "connect", lambda *a, **k: go.db)
        run.notify_unnotified("dsn")
        return go.db

    return go


def _sent():
    return [c.args[0]["incident_id"] for c in run.notify.call_args_list]


@pytest.mark.parametrize("error", [KeyboardInterrupt, RuntimeError])
def test_interrupted_run_keeps_earlier_marks(loop, error):
    run.notify.side_effect = [True, True, error]
    with pytest.raises(error):
        loop(5)
    assert loop.db.committed == [0, 1]


def test_interrupted_sleep_keeps_every_sent_mark(loop):
    run.time.sleep.side_effect = [None, KeyboardInterrupt]
    with pytest.raises(KeyboardInterrupt):
        loop(5)
    assert loop.db.committed == _sent() == [0, 1]


def test_failed_sends_are_not_marked(loop):
    run.notify.side_effect = [True, False, True]
    assert loop(3).committed == [0, 2]


def test_default_cap_sends_the_oldest_100(loop):
    assert loop(250).committed == list(range(100))
    assert run.notify.call_count == 100


@pytest.mark.parametrize(
    ("cap", "n", "expected"), [("3", 5, 3), ("5", 5, 5), ("9", 5, 5), ("0", 250, 250)]
)
def test_cap(loop, monkeypatch, cap, n, expected):
    monkeypatch.setenv("INCIDENT_NOTIFY_MAX_PER_RUN", cap)
    assert len(loop(n).committed) == expected


def test_cap_counts_failed_attempts(loop, monkeypatch):
    monkeypatch.setenv("INCIDENT_NOTIFY_MAX_PER_RUN", "3")
    run.notify.return_value = False
    assert loop(5).committed == []
    assert run.notify.call_count == 3


@pytest.mark.parametrize(("value", "seconds"), [(None, 0.5), ("", 0.5), ("2", 2.0)])
def test_sleeps_between_posts_only(loop, monkeypatch, value, seconds):
    if value is not None:
        monkeypatch.setenv("INCIDENT_NOTIFY_SLEEP_SECONDS", value)
    loop(3)
    assert [c.args for c in run.time.sleep.call_args_list] == [(seconds,), (seconds,)]


def test_zero_sleep_disables_the_rate_limit(loop, monkeypatch):
    monkeypatch.setenv("INCIDENT_NOTIFY_SLEEP_SECONDS", "0")
    loop(3)
    run.time.sleep.assert_not_called()


@pytest.mark.parametrize(
    ("name", "value"),
    [("INCIDENT_NOTIFY_SLEEP_SECONDS", v) for v in ("fast", "-1", "nan", "inf")]
    + [("INCIDENT_NOTIFY_MAX_PER_RUN", v) for v in ("many", "-1", "1.5")],
)
def test_invalid_settings_stop_before_anything_is_sent(loop, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(run.NotifyConfigError):
        loop(3)
    run.verify_endpoint.assert_not_called()
    run.notify.assert_not_called()


def test_no_webhook_attempts_nothing(loop, monkeypatch):
    monkeypatch.setattr(notifier, "_WEBHOOK_URL", "")
    assert loop(3).committed == []
    run.verify_endpoint.assert_not_called()
    run.notify.assert_not_called()
    run.time.sleep.assert_not_called()


def test_summary_reports_what_is_left(loop, monkeypatch):
    messages = []
    sink = run.logger.add(lambda m: messages.append(m.record["message"]))
    monkeypatch.setenv("INCIDENT_NOTIFY_MAX_PER_RUN", "3")
    run.notify.side_effect = [True, False, True]
    loop(10)
    run.logger.remove(sink)
    assert "Notification pass done: 2 sent, 1 failed, 7 not attempted" in messages


def test_main_exits_nonzero_on_invalid_setting(monkeypatch):
    monkeypatch.setattr(run.psycopg, "connect", MagicMock())
    monkeypatch.setattr(run, "group_anomalies", MagicMock(return_value=[]))
    monkeypatch.setattr(run, "write_incidents", MagicMock(return_value=0))
    monkeypatch.setattr(
        run, "notify_unnotified", MagicMock(side_effect=run.NotifyConfigError("bad"))
    )
    with pytest.raises(SystemExit) as exc:
        run.main()
    assert exc.value.code == 1
