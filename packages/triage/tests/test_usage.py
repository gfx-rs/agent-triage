import json
import logging
import subprocess
from types import SimpleNamespace

import pytest

from conftest import NOW
from triage import store, usage

# The output of `codexbar usage --provider claude --format json`, with a made-up account.
SAMPLE = [
    {
        "pace": {
            "primary": {
                "deltaPercent": 4,
                "stage": "slightlyAhead",
                "summary": "4% in deficit | Expected 1% used | Projected empty in 3h 10m",
                "willLastToReset": False,
            },
            "secondary": {
                "stage": "behind",
                "summary": "30% in reserve | Expected 42% used | Lasts until reset",
                "willLastToReset": True,
            },
        },
        "provider": "claude",
        "rateWindowLabels": {"primary": "Session", "secondary": "Weekly"},
        "source": "web",
        "usage": {
            "accountEmail": "someone@example.com",
            "accountOrganization": "Example Org",
            "details": [{"rows": [{"label": "Limit Reset Credits", "value": "9 available"}]}],
            "extraRateWindows": [
                {
                    "id": "claude-weekly-scoped-fable",
                    "title": "Fable only",
                    "window": {
                        "resetsAt": "2026-12-30T08:00:00Z",
                        "usedPercent": 21,
                        "windowMinutes": 10080,
                    },
                }
            ],
            "identity": {"loginMethod": "Claude Example", "providerID": "claude"},
            "loginMethod": "Claude Example",
            "primary": {
                "resetDescription": "Dec 24 at 1:00PM",
                "resetsAt": "2026-12-24T13:00:00Z",
                "usedPercent": 5,
                "windowMinutes": 300,
            },
            "providerCost": {
                "currencyCode": "USD",
                "limit": 100,
                "period": "Monthly cap",
                "updatedAt": "2026-12-24T10:00:00Z",
                "used": 12,
            },
            "secondary": {
                "resetsAt": "2026-12-30T08:00:00.250+00:00",
                "usedPercent": 12.5,
                "windowMinutes": 10080,
            },
            "tertiary": None,
            "updatedAt": "2026-12-24T10:00:00Z",
        },
        "version": "2.1.346",
    }
]


def fake(stdout="", code=0, error=None):
    """A fake `subprocess.run` that gives `stdout` and `code`, or raises `error`."""

    def run(cmd, **kwargs):
        assert cmd == usage.COMMAND and kwargs["timeout"] == usage.TIMEOUT
        if error:
            raise error
        return SimpleNamespace(returncode=code, stdout=stdout)

    return run


@pytest.fixture(autouse=True)
def codexbar(monkeypatch):
    """The CodexBar CLI is installed."""
    monkeypatch.setattr(usage.shutil, "which", lambda name: f"/bin/{name}")


def test_parse_keeps_the_fixed_shape():
    window = {"resets_at": "2026-12-30T08:00:00Z", "window_minutes": 10080}
    assert usage.parse(SAMPLE) == {
        "plan": "Claude Example",
        "updated_at": "2026-12-24T10:00:00Z",
        "windows": [
            {
                "key": "primary",
                "label": "Session",
                "used_percent": 5,
                "resets_at": "2026-12-24T13:00:00Z",
                "window_minutes": 300,
                "pace_stage": "slightlyAhead",
                "pace_summary": "4% in deficit | Expected 1% used | Projected empty in 3h 10m",
            },
            window
            | {
                "key": "secondary",
                "label": "Weekly",
                "used_percent": 12.5,
                "pace_stage": "behind",
                "pace_summary": "30% in reserve | Expected 42% used | Lasts until reset",
            },
            window
            | {
                "key": None,
                "label": "Fable only",
                "used_percent": 21,
                "pace_stage": None,
                "pace_summary": None,
            },
        ],
        "cost": {"used": 12, "limit": 100, "currency": "USD", "period": "Monthly cap"},
    }


def test_parse_drops_values_that_are_not_valid():
    entry = {
        "provider": "claude",
        "usage": {
            "primary": {"usedPercent": 5, "resetsAt": "soon", "windowMinutes": -1},
            "secondary": {"usedPercent": -1},
            "tertiary": {"usedPercent": True},
            "extraRateWindows": "no",
            "loginMethod": "x" * 500,
            "providerCost": {"used": float("nan"), "limit": "100"},
        },
    }
    found = usage.parse(entry)
    assert found["windows"] == [
        {
            "key": "primary",
            "label": "Primary",
            "used_percent": 5,
            "resets_at": None,
            "window_minutes": None,
            "pace_stage": None,
            "pace_summary": None,
        }
    ]
    assert found["plan"] == "x" * usage.TEXT_CHARS and found["updated_at"] is None
    assert found["cost"] == {"used": None, "limit": None, "currency": None, "period": None}
    for data in ([], {}, [{"provider": "codex", "usage": SAMPLE[0]["usage"]}], "text"):
        with pytest.raises(ValueError):
            usage.parse(data)


def test_a_percent_over_100_is_100():
    entry = {"provider": "claude", "usage": {"primary": {"usedPercent": 101.5}}}
    [window] = usage.parse(entry)["windows"]
    assert window["used_percent"] == 100


def test_update_stores_the_read_without_the_account(db, monkeypatch):
    monkeypatch.setattr(store, "now", lambda: NOW)
    assert usage.update(db, None, fake(json.dumps(SAMPLE))) is None
    row = db.execute("SELECT * FROM usage").fetchone()
    assert row["read_at"] == store.ts(NOW)
    assert json.loads(row["data"]) == usage.parse(SAMPLE)
    for secret in ("someone@example.com", "Example Org", "Limit Reset Credits"):
        assert secret not in row["data"]


@pytest.mark.parametrize(
    ("run", "error"),
    [
        (fake(error=subprocess.TimeoutExpired("codexbar", 60)), "codexbar took over 60 s"),
        (fake(code=1), "codexbar exited with code 1"),
        (fake("not json"), "codexbar gave no JSON"),
        (fake("[]"), "no usage window of claude"),
        (fake(error=PermissionError("denied")), "PermissionError('denied')"),
    ],
)
def test_update_keeps_the_last_good_row(db, monkeypatch, caplog, run, error):
    monkeypatch.setattr(store, "now", lambda: NOW)
    usage.update(db, None, fake(json.dumps(SAMPLE)))
    before = db.execute("SELECT * FROM usage").fetchone()
    monkeypatch.setattr(store, "now", lambda: NOW.replace(hour=23))
    assert usage.update(db, None, run) == error
    assert dict(db.execute("SELECT * FROM usage").fetchone()) == dict(before)
    assert f"no Claude usage: {error}" in caplog.text


def test_update_logs_a_change_of_state_only(db, caplog):
    caplog.set_level(logging.INFO)
    missing = fake(code=1)
    last = usage.update(db, None, missing)
    last = usage.update(db, last, missing)
    assert caplog.text.count("no Claude usage") == 1
    assert usage.update(db, last, fake(json.dumps(SAMPLE))) is None
    assert "Claude usage: read again" in caplog.text


# The `rate_limit_info` of a `rate_limit_event` of the CLI 2.1.354.
EVENT = {
    "status": "allowed",
    "resetsAt": 1798507200,
    "rateLimitType": "five_hour",
    "overageStatus": "allowed",
    "overageResetsAt": 1798761600,
    "isUsingOverage": False,
    "unifiedWindows": {
        "five_hour": {"utilization": 0.07, "resetsAt": 1798507200, "status": "allowed"},
        "seven_day": {"utilization": 0.57, "resetsAt": 1798513200, "status": "allowed"},
    },
    "usageScopes": {"others": {"264d": {"utilization": 0, "resets_at": 1, "at_limit": False}}},
}


def test_report_stores_the_usage_of_a_run(db, monkeypatch, caplog):
    monkeypatch.setattr(store, "now", lambda: NOW)
    # With the CodexBar CLI, it is the only source.
    usage.report(db, EVENT)
    assert db.execute("SELECT * FROM usage").fetchone() is None
    monkeypatch.setattr(usage.shutil, "which", lambda name: None)
    assert usage.update(db, None, fake(error=FileNotFoundError())) is None
    usage.report(db, EVENT)
    row = db.execute("SELECT * FROM usage").fetchone()
    window = {"pace_stage": None, "pace_summary": None}
    assert row["read_at"] == store.ts(NOW) and json.loads(row["data"]) == {
        "plan": None,
        "updated_at": None,
        "windows": [
            window
            | {"key": "primary", "label": "Session", "used_percent": 7, "window_minutes": 300}
            | {"resets_at": "2026-12-29T01:20:00Z"},
            window
            | {"key": "secondary", "label": "Weekly", "used_percent": 57, "window_minutes": 10080}
            | {"resets_at": "2026-12-29T03:00:00Z"},
        ],
        "cost": None,
    }
    assert "no Claude usage" not in caplog.text
    # An event with no window, or one that is not valid, keeps the row and does not raise.
    reset = {"five_hour": {"utilization": 0.1, "resetsAt": 1e300}}
    for info in (None, "x", {"status": "allowed"}, {"unifiedWindows": reset}):
        caplog.clear()
        usage.report(db, info)
        assert "no Claude usage from the run" in caplog.text
    assert dict(db.execute("SELECT * FROM usage").fetchone()) == dict(row)
    # An event with one window keeps the other one.
    five = {"five_hour": {"utilization": 0.2, "resetsAt": 1798507200}}
    usage.report(db, {"unifiedWindows": five})
    data = json.loads(db.execute("SELECT data FROM usage").fetchone()["data"])
    assert [(w["key"], w["used_percent"]) for w in data["windows"]] == [
        ("primary", 20),
        ("secondary", 57),
    ]
