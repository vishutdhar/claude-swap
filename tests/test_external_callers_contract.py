"""What the three local callers of cswap depend on, pinned where cswap lives.

Three programs on the owner's machine call cswap and are not changed when
cswap is: the rotation job (runs ``cswap auto --once`` every minute, then
``switch``, ``disable`` and ``enable``), the renew helper (``cswap run N --
auth login`` and a short script that imports cswap's modules) and the usage
widget (``cswap list --json``, ``--fresh`` on a press). Each test here names
the caller that depends on it, so a sync that breaks one says which program
it breaks. Rows C1 to C7, I1 and W1 are the specification's section 8.

Every account is synthetic and lives in the test's own home, on the file
backend (as the engine's own tests run). The CLI builds its own switcher, the
one the caller gets, over the same files. No request leaves the process: the
usage endpoint is a stand-in that answers per token, and anything else is
refused as the network guard would.

Every JSON document a test reads from cswap goes through the helper for its
kind, which checks the type of each value the row names; a line of an event
stream is checked also when the test does not ask for its kind, and then in
whichever shape the engine prints that kind. ``==`` cannot: true, 1.0 and 1
compare equal in Python and are three different things to a caller. The test
then compares each of those values that its fixture fixes.
"""

from __future__ import annotations

import email.message
import inspect
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
import urllib.response
from datetime import datetime, timezone
from pathlib import Path
from types import MethodType, SimpleNamespace
from unittest.mock import patch

import pytest

from claude_swap import (
    cli,
    fsutil,
    locking,
    macos_keychain,
    models,
    oauth,
    paths,
    process_detection,
    session,
    usage_store,
)
from claude_swap.autoswitch import AutoSwitchEngine, TickOutcome
from claude_swap.models import Platform
from claude_swap.settings import AutoSwitchSettings, parse_model_names, set_setting
from claude_swap.switcher import ClaudeAccountSwitcher
from claude_swap.usage_store import UsageEntry

# Captured at import, before conftest's keychain guard swaps it for a fake in
# every test: I1 checks the signature of the real function.
_REAL_GET_PASSWORD = macos_keychain.get_password

HOUR = 3600.0
DAY = 24 * HOUR
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"

# The rotation job's two command lines (phase 1, then phase 2 after a block).
ROTATION_PHASE_1 = [
    "auto", "--once", "--json", "--model", "Fable",
    "--strategy", "consume-first", "--threshold", "99.9",
]
ROTATION_PHASE_2 = [
    "auto", "--once", "--json", "--model", "",
    "--strategy", "consume-first", "--threshold", "99.9",
]


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _far_future_ms() -> int:
    return int((time.time() + 30 * DAY) * 1000)


def _text_of(path: Path) -> str:
    """The text of a file just written, read with cswap's own retrying reader.

    On Windows a scanner can refuse the first open of such a file.
    """
    return fsutil.read_text_with_retry(path)


_REFUSAL_TRIES = 20


def _past_a_refusal(change) -> None:
    """``change()``, a test's own removal or overwrite of a file just written.

    On Windows the same scanner can refuse these. It lets go within
    milliseconds, so there the change is tried ``_REFUSAL_TRIES`` times, over
    about a second, before its error is raised. On any other system a refusal
    is a real one, and the first is raised, as cswap's own helpers do.
    """
    for attempt in range(_REFUSAL_TRIES):
        try:
            change()
            return
        except PermissionError:
            if sys.platform != "win32" or attempt == _REFUSAL_TRIES - 1:
                raise
            time.sleep(0.05)


class _Refused:
    """A change whose first ``times`` calls raise ``error``, each with the number of its call."""

    def __init__(self, times: int, error: type[OSError] = PermissionError):
        self.times, self.error, self.calls = times, error, 0

    def __call__(self) -> None:
        self.calls += 1
        if self.calls <= self.times:
            raise self.error(self.calls)


class TestPastARefusal:
    """The helper above, not a caller: when it tries again and when it gives up."""

    @pytest.fixture
    def on(self, monkeypatch):
        """Puts this module, not the process, on a system; returns the sleeps, which take no time."""

        def run_on(platform: str) -> list[float]:
            slept: list[float] = []
            monkeypatch.setitem(globals(), "sys", SimpleNamespace(platform=platform))
            monkeypatch.setitem(globals(), "time", SimpleNamespace(sleep=slept.append))
            return slept

        return run_on

    @pytest.mark.parametrize("refusals", [1, 2, 5])
    def test_on_windows_the_first_success_is_the_last_call(self, on, refusals):
        slept = on("win32")
        change = _Refused(refusals)
        _past_a_refusal(change)
        assert change.calls == refusals + 1
        assert len(slept) == refusals

    def test_on_windows_the_last_try_can_succeed(self, on):
        slept = on("win32")
        change = _Refused(_REFUSAL_TRIES - 1)
        _past_a_refusal(change)
        assert change.calls == _REFUSAL_TRIES
        assert len(slept) == _REFUSAL_TRIES - 1

    def test_on_windows_the_last_refusal_is_raised(self, on):
        slept = on("win32")
        change = _Refused(_REFUSAL_TRIES)  # one more try would go through
        with pytest.raises(PermissionError) as refusal:
            _past_a_refusal(change)
        assert refusal.value.args == (_REFUSAL_TRIES,)
        assert change.calls == _REFUSAL_TRIES
        assert len(slept) == _REFUSAL_TRIES - 1  # none after the last try
        assert sum(slept) == pytest.approx(1, abs=0.1)

    @pytest.mark.parametrize("platform", ["darwin", "linux"])
    def test_off_windows_the_first_refusal_is_raised(self, on, platform):
        slept = on(platform)
        change = _Refused(1)
        with pytest.raises(PermissionError):
            _past_a_refusal(change)
        assert change.calls == 1
        assert slept == []

    @pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
    def test_another_error_is_raised_at_once(self, on, platform):
        slept = on(platform)
        change = _Refused(1, FileNotFoundError)
        with pytest.raises(FileNotFoundError):
            _past_a_refusal(change)
        assert change.calls == 1
        assert slept == []


# --- a synthetic fleet --------------------------------------------------------------


class Fleet:
    """Accounts in a throwaway home, written by cswap's own writers."""

    def __init__(self, home: Path):
        self.home = home
        self.switcher = ClaudeAccountSwitcher()
        self.switcher._setup_directories()
        self.switcher._init_sequence_file()
        self.stored: dict[int, tuple[str, str]] = {}  # number -> login and config, as ``add`` stored them

    @staticmethod
    def credentials(num: int) -> str:
        return json.dumps({
            "claudeAiOauth": {
                "accessToken": f"sk-{num}",
                "refreshToken": f"rt-{num}",
                # An hour apart, so that no account's can stand in for another's.
                "expiresAt": _far_future_ms() + num * 3_600_000,
            }
        })

    def add(self, num: int, email: str, credentials: str | None = None) -> None:
        sw = self.switcher
        login = credentials or self.credentials(num)
        config = json.dumps({"oauthAccount": {"emailAddress": email, "accountUuid": f"uuid-{num}"}})
        sw._write_account_credentials(str(num), email, login)
        sw._write_account_config(str(num), email, config)
        self.stored[num] = login, config
        data = sw._get_sequence_data()
        data["accounts"][str(num)] = {
            "email": email,
            "uuid": f"uuid-{num}",
            "organizationUuid": "",
            "organizationName": "",
            "added": "2026-01-01T00:00:00Z",
        }
        if num not in data["sequence"]:
            data["sequence"].append(num)
            data["sequence"].sort()
        sw._write_json(sw.sequence_file, data)

    def log_in(self, num: int, email: str) -> None:
        """The live login, as Claude Code leaves it after a switch to ``num``."""
        (self.home / ".claude" / ".credentials.json").write_text(self.credentials(num))
        (self.home / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": email, "accountUuid": f"uuid-{num}"},
        }))
        data = self.switcher._get_sequence_data()
        data["activeAccountNumber"] = num
        self.switcher._write_json(self.switcher.sequence_file, data)

    def sequence(self) -> dict:
        return json.loads(_text_of(self.switcher.sequence_file))


@pytest.fixture
def fleet(temp_home, monkeypatch):
    # The file backend for every switcher built in the test, the CLI's too.
    monkeypatch.setattr(Platform, "detect", staticmethod(lambda: Platform.LINUX))
    return Fleet(temp_home)


class UsageApi:
    """The usage endpoint, per bearer token; every other request is refused."""

    def __init__(self):
        self.answers: dict[str, object] = {}  # token -> body dict or HTTP status
        self.requests: list[str] = []  # tokens, in order

    def urlopen(self, req, *args, **kwargs):
        url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
        if not isinstance(req, urllib.request.Request) or url != USAGE_URL:
            raise urllib.error.URLError("network blocked under test")
        token = (req.get_header("Authorization") or "").removeprefix("Bearer ")
        self.requests.append(token)
        answer = self.answers.get(token)
        if answer is None:
            raise urllib.error.URLError("no answer for this token")
        headers = email.message.Message()
        if isinstance(answer, int):
            raise urllib.error.HTTPError(url, answer, "synthetic failure", headers, io.BytesIO(b"{}"))
        body = io.BytesIO(json.dumps(answer).encode())
        return urllib.response.addinfourl(body, headers, url, 200)


@pytest.fixture(autouse=True)
def usage_api(monkeypatch):
    api = UsageApi()
    monkeypatch.setattr(urllib.request, "urlopen", api.urlopen)
    return api


def usage_body(h5: float | None, d7: float, fable: float, spend: float, limit: float) -> dict:
    """The endpoint's answer, ``spend`` percent of ``limit`` used (it states amounts in hundredths)."""
    now = time.time()
    return {
        # null: the account has no such limit (oauth._reported_window reads a missing key or {} the same).
        "five_hour": None if h5 is None else {"utilization": h5, "resets_at": _iso(now + 3 * HOUR)},
        "seven_day": {"utilization": d7, "resets_at": _iso(now + 3 * DAY)},
        "extra_usage": {
            # Not in USD, which cswap fills in when the answer names no currency.
            "is_enabled": True, "used_credits": spend * limit, "monthly_limit": limit * 100,
            "utilization": spend, "currency": "EUR", "resets_at": _iso(now + 20 * DAY),
        },
        "limits": [{
            "scope": {"model": {"display_name": "Fable"}},
            "percent": fable, "resets_at": _iso(now + 3 * DAY),
        }],
    }


def _cswap(argv: list[str]) -> int:
    """Run ``cswap <argv>`` in this process; the exit code (0 when it returns)."""
    with patch.object(sys, "argv", ["cswap", *argv]), \
         patch("os.geteuid", return_value=1000, create=True), \
         patch("claude_swap.update_check.check_for_update", return_value=None):
        try:
            cli.main()
        except SystemExit as exc:
            if exc.code is None:
                return 0  # a bare exit, as the shell sees it
            return exc.code if isinstance(exc.code, int) else 1
    return 0


def _json_lines(out: str) -> list[dict]:
    """The rotation job's reader: one object per non-empty stdout line.

    Every line of a kind row C4 names is checked here, whether the test asks
    for the kind or not (``_LINE_CHECKS``).
    """
    lines = [line for line in out.splitlines() if line.strip()]
    events = [json.loads(line) for line in lines]
    assert all(isinstance(e, dict) for e in events)
    for event in events:
        check = _LINE_CHECKS.get(event.get("event"))
        if check is not None:
            check(event)
    return events


# --- C1, C2: the rotation job's two auto command lines parse -------------------------


@pytest.fixture
def recording_engine(monkeypatch):
    """Stands in for the engine: records what the CLI built it with."""
    made: list = []

    class Engine:
        def __init__(self, switcher, settings, on_event, *, dry_run=False, **kwargs):
            self.settings, self.dry_run = settings, dry_run
            made.append(self)

        def tick(self):
            return TickOutcome.NO_ACTION

        def run_loop(self):
            return 0

        def stop(self):
            pass

    monkeypatch.setattr("claude_swap.autoswitch.AutoSwitchEngine", Engine)
    return made


class TestRotationJobAutoCommandLines:
    @pytest.mark.parametrize("dry_run", [False, True])
    def test_rotation_job_auto_once_argv_parses(self, fleet, recording_engine, capsys, dry_run):
        argv = ROTATION_PHASE_1 + (["--dry-run"] if dry_run else [])
        assert _cswap(argv) == TickOutcome.NO_ACTION.value
        assert "error:" not in capsys.readouterr().err  # argparse also exits 2
        (engine,) = recording_engine
        assert engine.settings.threshold == 99.9  # inside the range: not clamped
        assert engine.settings.strategy == "consume-first"
        assert parse_model_names(engine.settings.model) == ("Fable",)
        assert engine.dry_run is dry_run

    @pytest.mark.parametrize("dry_run", [False, True])
    def test_rotation_job_phase_2_empty_model_clears_the_configured_model(
        self, fleet, recording_engine, capsys, dry_run
    ):
        set_setting(fleet.switcher.backup_dir, "autoswitch.model", "Fable")
        assert _cswap(ROTATION_PHASE_2 + (["--dry-run"] if dry_run else [])) == 2
        assert "error:" not in capsys.readouterr().err
        assert _cswap(["auto", "--once", "--json"]) == 2  # without the flag it applies
        phase_2, plain = recording_engine
        assert parse_model_names(phase_2.settings.model) == ()
        assert phase_2.settings.threshold == 99.9
        assert phase_2.settings.strategy == "consume-first"
        assert phase_2.dry_run is dry_run
        assert parse_model_names(plain.settings.model) == ("Fable",)


# --- C3, C4: exit codes and the JSON event stream, through the real engine ------------


def _entries_for(readings: dict[str, dict | None]):
    """``usage_entries_by_account`` answering ``readings``, read just now."""

    def entries(self, fetch=None, *args, **kwargs):
        now = time.time()
        return {
            num: (UsageEntry(last_good=value, fetched_at=now, age_s=0.0)
                  if value is not None else UsageEntry())
            for num, value in readings.items()
        }

    return entries


def _reading(d7: float, d7_reset_in: float, fable: float, *, h5: float | None = None) -> dict:
    now = time.time()
    usage = {
        "seven_day": {"pct": float(d7), "resets_at": _iso(now + d7_reset_in)},
        "scoped": [{"name": "Fable", "pct": float(fable), "resets_at": _iso(now + d7_reset_in)}],
    }
    if h5 is not None:
        usage["five_hour"] = {"pct": float(h5), "resets_at": _iso(now + 3 * HOUR)}
    return usage


@pytest.fixture
def three_accounts(fleet):
    fleet.add(1, "a@example.com")
    fleet.add(2, "b@example.com")
    fleet.add(3, "c@example.com")
    fleet.log_in(1, "a@example.com")
    return fleet


def _serve(monkeypatch, readings):
    monkeypatch.setattr(ClaudeAccountSwitcher, "usage_entries_by_account", _entries_for(readings))


def _name_in_config(fleet: Fleet, email: str) -> None:
    """The live config names ``email``, an account cswap does not manage; the login stays as it is."""
    config = json.dumps({"oauthAccount": {"emailAddress": email, "accountUuid": "uuid-x"}})
    _past_a_refusal(lambda: (fleet.home / ".claude.json").write_text(config))


def _is_integer(value) -> bool:
    return type(value) is int  # not true and not 1.0, which compare equal to 1


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_account_ref(value) -> bool:
    """An account as cswap names one: an integer ``number`` and an ``email``."""
    return isinstance(value, dict) and _is_integer(value["number"]) and isinstance(value["email"], str)


def _is_unmanaged_ref(value) -> bool:
    """An account cswap does not manage, as it names one: null for its number."""
    return isinstance(value, dict) and value["number"] is None and isinstance(value["email"], str)


def _check_poll_line(poll: dict) -> None:
    """A ``poll`` in any shape the engine prints, every value of its type.

    The rotation job uses the active number as an integer and every
    percentage as a number, a headroom also as null. ``active`` is null when
    no managed login is live, and then no account is read. ``windowsPct`` has
    the accounts whose headroom is known and is left out when there is none;
    ``fetchErrors`` and ``weeklyThreshold`` are left out too, never empty.
    """
    active, headroom = poll["active"], poll["headroomPct"]
    assert active is None or _is_account_ref(active), active
    assert isinstance(headroom, dict)
    assert active is not None or headroom == {}, headroom
    for num, left in headroom.items():
        assert isinstance(num, str) and (left is None or _is_number(left)), (num, left)
    known = {num for num, left in headroom.items() if left is not None}
    assert ("windowsPct" in poll) is bool(known), poll
    if known:
        windows = poll["windowsPct"]
        assert isinstance(windows, dict) and windows.keys() == known, windows
        for num, window in windows.items():
            assert isinstance(window, dict) and window, (num, window)
            for label, pct in window.items():
                assert isinstance(label, str) and _is_number(pct), (num, label, pct)
    if "fetchErrors" in poll:
        errors = poll["fetchErrors"]
        assert isinstance(errors, dict) and errors, errors
        assert errors.keys() <= headroom.keys() - known, errors
        assert all(isinstance(error, str) and error for error in errors.values()), errors
    assert _is_number(poll["threshold"]), poll["threshold"]
    assert _is_number(poll.get("weeklyThreshold", 0)), poll["weeklyThreshold"]


def _check_switch_line(switch: dict) -> None:
    """A ``switch`` in any shape the engine prints, every value of its type.

    ``from`` is null when no login was live any more. A live switch can also
    leave an account cswap does not manage; a dry run never names one.
    """
    left = switch["from"]
    assert isinstance(switch["dryRun"], bool)
    assert left is None or _is_account_ref(left) or (
        _is_unmanaged_ref(left) and not switch["dryRun"]
    ), switch
    assert _is_account_ref(switch["to"]), switch["to"]
    assert isinstance(switch["trigger"], str)
    assert isinstance(switch["warnings"], list)
    assert all(isinstance(warning, str) for warning in switch["warnings"]), switch["warnings"]


def _check_no_switch_line(no_switch: dict) -> None:
    """A ``no-switch``, which has one shape: ``reason`` and ``detail`` are text."""
    assert isinstance(no_switch["reason"], str)
    assert isinstance(no_switch["detail"], str)  # free wording, and it may be empty


def _check_quarantine_line(quarantined: dict) -> None:
    """An ``account-quarantined``, which has one shape: its number is text, unlike a switch's."""
    for field in ("number", "email", "reason"):
        assert isinstance(quarantined[field], str), (field, quarantined[field])


# The kinds row C4 names. ``_json_lines`` leaves every other line alone, since
# the row says nothing about it: ``account-unquarantined``, ``all-exhausted``,
# ``sleep``, ``error`` and ``config-warning``, and the line of a refused run,
# which has an ``error`` object and no ``event``.
_LINE_CHECKS = {
    "poll": _check_poll_line,
    "switch": _check_switch_line,
    "no-switch": _check_no_switch_line,
    "account-quarantined": _check_quarantine_line,
}


def _the_event(events: list[dict], kind: str) -> dict:
    """The stream's one event of ``kind``, in any shape the engine prints it."""
    (event,) = [e for e in events if e["event"] == kind]
    _LINE_CHECKS[kind](event)
    return event


def _poll_event(events: list[dict]) -> dict:
    """The stream's one ``poll`` event, populated: an active account and the windows read."""
    poll = _the_event(events, "poll")
    assert _is_account_ref(poll["active"]), poll["active"]
    assert isinstance(poll["windowsPct"], dict)
    return poll


def _switch_event(events: list[dict]) -> dict:
    """The stream's one ``switch`` event, from one managed account to another."""
    switch = _the_event(events, "switch")
    assert _is_integer(switch["from"]["number"]), switch["from"]
    return switch


def _no_switch_event(events: list[dict]) -> dict:
    """The stream's one ``no-switch`` event."""
    return _the_event(events, "no-switch")


def _quarantine_event(events: list[dict]) -> dict:
    """The stream's one ``account-quarantined`` event."""
    return _the_event(events, "account-quarantined")


def _assert_polled_at_50_20_30(events: list[dict]) -> None:
    """The poll of accounts 1 to 3 at 50, 20 and 30 of their week and 40, 15 and 25 of the model's.

    No two of an account's windows share a figure, so neither can stand in
    for the other. The headroom is 100 less the fuller of the two.
    """
    poll = _poll_event(events)
    assert poll["active"] == {"number": 1, "email": "a@example.com"}
    assert poll["headroomPct"] == {"1": 50.0, "2": 80.0, "3": 70.0}
    assert poll["windowsPct"] == {
        "1": {"7d": 50.0, "Fable": 40.0},
        "2": {"7d": 20.0, "Fable": 15.0},
        "3": {"7d": 30.0, "Fable": 25.0},
    }


def _assert_moved_from_1_to_2(events: list[dict], *, dry_run: bool) -> None:
    """The switch event of a consume-first move, live or only decided."""
    switch = _switch_event(events)
    assert switch["from"]["number"] == 1
    assert switch["to"] == {"number": 2, "email": "b@example.com"}
    assert switch["trigger"] == "consume-first"
    assert switch["dryRun"] is dry_run


def _in_one_order(text: str) -> str:
    """A JSON document with its keys sorted, as text: ``==`` then keeps 1, 1.0 and true apart."""
    return json.dumps(json.loads(text), sort_keys=True)


def _assert_signed_in_as_2(fleet: Fleet) -> None:
    """The live login is the whole one stored for account 2, and the config's account the whole one there."""
    login, config = fleet.stored[2]
    live = _text_of(fleet.home / ".claude" / ".credentials.json")
    assert _in_one_order(live) == _in_one_order(login)
    live_config = json.loads(_text_of(fleet.home / ".claude.json"))
    assert live_config["oauthAccount"] == json.loads(config)["oauthAccount"]


class TestRotationJobExitCodes:
    def test_rotation_job_exit_codes_are_the_tick_outcomes(self):
        codes = {o.name: o.value for o in TickOutcome}
        assert codes == {"SWITCHED": 0, "ERROR": 1, "NO_ACTION": 2, "BLOCKED": 3}
        # Python exits 1 for sys.exit(0.0): a code must be an integer to be the code.
        assert all(_is_integer(code) for code in codes.values()), codes

    def test_rotation_job_exit_0_when_it_switches(self, three_accounts, monkeypatch, capsys):
        _serve(monkeypatch, {
            "1": _reading(50, 5 * DAY, 40),
            "2": _reading(20, 1 * DAY, 15),  # resets sooner, plenty of room
            "3": _reading(30, 4 * DAY, 25),
        })
        assert _cswap(ROTATION_PHASE_1 + ["--dry-run"]) == 0
        events = _json_lines(capsys.readouterr().out)
        _assert_polled_at_50_20_30(events)
        _assert_moved_from_1_to_2(events, dry_run=True)
        assert events[-1]["event"] == "switch"

    def test_rotation_job_exit_2_when_nothing_is_to_do(self, three_accounts, monkeypatch, capsys):
        _serve(monkeypatch, {
            "1": _reading(50, 1 * DAY, 40),  # already the soonest reset
            "2": _reading(20, 4 * DAY, 15),
            "3": _reading(30, 5 * DAY, 25),
        })
        assert _cswap(ROTATION_PHASE_1) == 2
        events = _json_lines(capsys.readouterr().out)
        _assert_polled_at_50_20_30(events)
        assert _no_switch_event(events)["reason"] == "already-consuming-soonest"
        assert events[-1]["event"] == "no-switch"
        assert three_accounts.switcher.current_account_number() == "1"

    def test_rotation_job_exit_3_when_blocked(self, three_accounts, monkeypatch, capsys):
        _serve(monkeypatch, {  # each full on one window, whichever it is
            "1": _reading(100, 2 * DAY, 97),
            "2": _reading(98, 1 * DAY, 100),
            "3": _reading(100, 3 * DAY, 96),
        })
        assert _cswap(ROTATION_PHASE_1) == 3
        # The poll is how the job sees why: no headroom anywhere, a number 0
        # and not null (unknown) or false.
        poll = _poll_event(_json_lines(capsys.readouterr().out))
        assert poll["active"] == {"number": 1, "email": "a@example.com"}
        assert poll["headroomPct"] == {"1": 0.0, "2": 0.0, "3": 0.0}
        assert poll["windowsPct"] == {
            "1": {"7d": 100.0, "Fable": 97.0},
            "2": {"7d": 98.0, "Fable": 100.0},
            "3": {"7d": 100.0, "Fable": 96.0},
        }
        assert three_accounts.switcher.current_account_number() == "1"

    def test_rotation_job_exit_1_on_an_error(self, three_accounts, capsys):
        sequence = three_accounts.switcher.sequence_file
        _past_a_refusal(lambda: sequence.write_text('{"accounts": {"1": '))  # torn
        assert _cswap(ROTATION_PHASE_1) == 1
        # No poll event: the store is refused before any usage is read, and the
        # stream is the error alone, which row C4 does not name.
        _json_lines(capsys.readouterr().out)  # still one object per line


class TestRotationJobEventStream:
    def test_rotation_job_reads_poll_and_switch_events(self, three_accounts, monkeypatch, capsys):
        three_accounts.add(4, "d@example.com")
        _serve(monkeypatch, {
            "1": _reading(50, 5 * DAY, 40, h5=10),
            "2": _reading(20, 1 * DAY, 15, h5=5),
            "3": _reading(30, 4 * DAY, 25, h5=0),
            "4": None,  # unknown this tick
        })
        assert _cswap(ROTATION_PHASE_1 + ["--dry-run"]) == 0
        events = _json_lines(capsys.readouterr().out)
        poll = _poll_event(events)
        assert poll["active"] == {"number": 1, "email": "a@example.com"}
        # Every managed account: 100 less its fullest window, Fable's among
        # them (50, 20 and 30 used), and null for the one not known.
        assert poll["headroomPct"] == {"1": 50.0, "2": 80.0, "3": 70.0, "4": None}
        assert poll["windowsPct"] == {  # in any order; nothing for the one not known
            "1": {"5h": 10.0, "7d": 50.0, "Fable": 40.0},
            "2": {"5h": 5.0, "7d": 20.0, "Fable": 15.0},
            "3": {"5h": 0.0, "7d": 30.0, "Fable": 25.0},
        }
        _assert_moved_from_1_to_2(events, dry_run=True)

    def test_rotation_job_switches_live_with_its_phase_1_line(self, three_accounts, monkeypatch, capsys):
        # The job's every-minute call as it runs, with no --dry-run: the
        # switch is made, the exit code says so, and the event says it was live.
        _serve(monkeypatch, {
            "1": _reading(50, 5 * DAY, 40),
            "2": _reading(20, 1 * DAY, 15),  # resets sooner, plenty of room
            "3": _reading(30, 4 * DAY, 25),
        })
        assert _cswap(ROTATION_PHASE_1) == 0
        events = _json_lines(capsys.readouterr().out)
        _assert_polled_at_50_20_30(events)
        _assert_moved_from_1_to_2(events, dry_run=False)
        assert three_accounts.switcher.current_account_number() == "2"
        # That number also comes from the config's account when no login is
        # live, so the login and the account it belongs to are read as well.
        _assert_signed_in_as_2(three_accounts)

    def test_rotation_job_reads_each_five_hour_window_shape_and_an_integer_active_number(
        self, three_accounts, monkeypatch, capsys
    ):
        # The owner's accounts report no five-hour window: no "5h" key at
        # all, never a made-up 0. A reported window at 0 keeps its key and
        # its 0. ``_poll_event`` refuses an active number of true or 1.0 and a
        # percentage of false. The order of the keys is not part of the contract.
        _serve(monkeypatch, {
            "1": _reading(50, 5 * DAY, 40),  # no five-hour window
            "2": _reading(20, 1 * DAY, 15, h5=0),  # a five-hour window at 0
            "3": _reading(30, 4 * DAY, 25, h5=7),
        })
        assert _cswap(ROTATION_PHASE_1 + ["--dry-run"]) == 0
        events = _json_lines(capsys.readouterr().out)
        poll = _poll_event(events)
        assert poll["active"] == {"number": 1, "email": "a@example.com"}
        assert poll["headroomPct"] == {"1": 50.0, "2": 80.0, "3": 70.0}
        windows = poll["windowsPct"]
        assert "5h" not in windows["1"]
        assert windows == {
            "1": {"7d": 50.0, "Fable": 40.0},
            "2": {"5h": 0.0, "7d": 20.0, "Fable": 15.0},
            "3": {"5h": 7.0, "7d": 30.0, "Fable": 25.0},
        }
        _assert_moved_from_1_to_2(events, dry_run=True)

    def test_rotation_job_reads_the_no_switch_reason_and_detail(
        self, three_accounts, monkeypatch, capsys
    ):
        _serve(monkeypatch, {
            "1": _reading(50, 1 * DAY, 40),  # already the soonest reset
            "2": _reading(20, 4 * DAY, 15),
            "3": _reading(30, 5 * DAY, 25),
        })
        _cswap(ROTATION_PHASE_1)
        events = _json_lines(capsys.readouterr().out)
        _assert_polled_at_50_20_30(events)
        no_switch = _no_switch_event(events)
        assert no_switch["reason"] == "already-consuming-soonest"
        assert no_switch["detail"]  # says something here

    def test_rotation_job_reads_the_quarantine_event(self, fleet, monkeypatch, capsys):
        fleet.add(1, "a@example.com")
        fleet.add(2, "b@example.com", credentials=json.dumps({"note": "no login in here"}))
        fleet.log_in(1, "a@example.com")
        _serve(monkeypatch, {"1": _reading(100, 2 * DAY, 97), "2": _reading(20, 1 * DAY, 15)})
        assert _cswap(ROTATION_PHASE_1) == 3
        events = _json_lines(capsys.readouterr().out)
        poll = _poll_event(events)
        assert poll["active"] == {"number": 1, "email": "a@example.com"}
        assert poll["headroomPct"] == {"1": 0.0, "2": 80.0}
        assert poll["windowsPct"] == {
            "1": {"7d": 100.0, "Fable": 97.0},
            "2": {"7d": 20.0, "Fable": 15.0},
        }
        quarantined = _quarantine_event(events)
        assert quarantined["number"] == "2"
        assert quarantined["email"] == "b@example.com"
        assert quarantined["reason"] == "invalid_grant"  # no login stored reads as a dead one
        assert _no_switch_event(events)["reason"] == "no-viable-target"

    # The shapes the engine prints when it has less to say. The reader takes
    # them, and each is a real line of the job's own command.

    @pytest.mark.parametrize("live_email, reason", [
        (None, "no-active-account"),
        ("x@example.com", "unmanaged-active-account"),
    ])
    def test_rotation_job_reads_a_poll_with_no_managed_login_live(self, fleet, capsys, live_email, reason):
        fleet.add(1, "a@example.com")
        if live_email is not None:
            _name_in_config(fleet, live_email)
        assert _cswap(ROTATION_PHASE_1) == 2
        events = _json_lines(capsys.readouterr().out)
        poll = _the_event(events, "poll")
        assert poll["active"] is None
        assert poll["headroomPct"] == {}  # no account is read, the managed ones neither
        assert "windowsPct" not in poll
        assert _no_switch_event(events)["reason"] == reason

    def test_rotation_job_reads_a_poll_with_no_known_windows(self, three_accounts, usage_api, capsys):
        set_setting(three_accounts.switcher.backup_dir, "autoswitch.weeklyThreshold", 97)
        usage_api.answers = {"sk-1": 500, "sk-2": 500, "sk-3": 500}
        assert _cswap(ROTATION_PHASE_1) == 2
        events = _json_lines(capsys.readouterr().out)
        poll = _the_event(events, "poll")
        assert poll["active"] == {"number": 1, "email": "a@example.com"}
        assert poll["headroomPct"] == {"1": None, "2": None, "3": None}
        assert "windowsPct" not in poll
        assert {"fetchErrors", "weeklyThreshold"} <= poll.keys()  # the other two a poll may leave out
        assert _no_switch_event(events)["reason"] == "active-usage-unknown"

    @pytest.mark.parametrize("dry_run, left", [
        (False, {"number": None, "email": "x@example.com"}),
        (True, {"number": 1, "email": "a@example.com"}),
    ])
    def test_rotation_job_reads_a_switch_from_an_account_that_has_no_number(
        self, three_accounts, monkeypatch, capsys, dry_run, left
    ):
        # The login is account 1's while the config names an account cswap
        # does not manage. A live switch says it left the config's; a dry run
        # asks whose the login is, so it never names one with no number.
        _name_in_config(three_accounts, "x@example.com")
        _serve(monkeypatch, {
            "1": _reading(50, 5 * DAY, 40),
            "2": _reading(20, 1 * DAY, 15),  # resets sooner, plenty of room
            "3": _reading(30, 4 * DAY, 25),
        })
        assert _cswap(ROTATION_PHASE_1 + (["--dry-run"] if dry_run else [])) == 0
        switch = _the_event(_json_lines(capsys.readouterr().out), "switch")
        assert switch["from"] == left
        assert switch["to"] == {"number": 2, "email": "b@example.com"}
        assert switch["dryRun"] is dry_run

    @pytest.mark.parametrize("dry_run", [False, True])
    @pytest.mark.parametrize("credential_gone", [False, True])
    def test_rotation_job_reads_a_switch_from_no_account(
        self, three_accounts, monkeypatch, capsys, credential_gone, dry_run
    ):
        # Signed out while the engine was reading the usage: the config is
        # gone, and in a full sign out the credential with it.
        config = three_accounts.home / ".claude.json"
        credential = three_accounts.home / ".claude" / ".credentials.json"
        left_behind = _text_of(credential)
        read = _entries_for({
            "1": _reading(50, 5 * DAY, 40),
            "2": _reading(20, 1 * DAY, 15),  # resets sooner, plenty of room
            "3": _reading(30, 4 * DAY, 25),
        })

        signed_out = []

        def entries(self, *args, **kwargs):
            # Once, at the first of the tick's reads: a sign out at each of
            # them would remove again what the command itself had written.
            if not signed_out:
                signed_out.append(True)
                _past_a_refusal(config.unlink)
                if credential_gone:
                    _past_a_refusal(credential.unlink)
            return read(self, *args, **kwargs)

        monkeypatch.setattr(ClaudeAccountSwitcher, "usage_entries_by_account", entries)
        assert _cswap(ROTATION_PHASE_1 + (["--dry-run"] if dry_run else [])) == 0
        switch = _the_event(_json_lines(capsys.readouterr().out), "switch")
        assert switch["from"] is None
        assert switch["to"] == {"number": 2, "email": "b@example.com"}
        assert switch["dryRun"] is dry_run
        # A live switch signs in account 2; a dry run leaves the login and the
        # config as the sign out left them. The safety copy of a credential
        # left behind is not read here. tests/test_switcher.py pins its text
        # (test_unmanaged_live_login_stashed_before_activation) and that it is
        # kept when no config names an account
        # (test_orphaned_live_login_without_config_identity_is_stashed).
        if dry_run:
            assert not config.exists()
            now = _text_of(credential) if credential.exists() else None
            assert now == (None if credential_gone else left_behind)
        else:
            _assert_signed_in_as_2(three_accounts)


# --- C5: switch N --json --------------------------------------------------------------


def _switch_answer(out: str) -> dict:
    """``switch N --json``'s one object, every value of the type row C5 states."""
    answer = json.loads(out)
    assert isinstance(answer["switched"], bool)
    for side in ("from", "to"):
        assert _is_account_ref(answer[side]), (side, answer[side])
    assert isinstance(answer["warnings"], list)
    assert all(isinstance(warning, str) for warning in answer["warnings"]), answer["warnings"]
    return answer


class TestRotationJobSwitchCommand:
    @pytest.fixture
    def two_accounts(self, fleet):
        fleet.add(1, "a@example.com")
        fleet.add(2, "b@example.com")
        fleet.log_in(1, "a@example.com")
        return fleet

    def test_rotation_job_switch_json_payload(self, two_accounts, capsys):
        assert _cswap(["switch", "2", "--json"]) == 0
        payload = _switch_answer(capsys.readouterr().out)
        assert payload["switched"] is True
        assert payload["from"] == {"number": 1, "email": "a@example.com"}
        assert payload["to"] == {"number": 2, "email": "b@example.com"}
        assert payload["warnings"] == []
        assert two_accounts.switcher.current_account_number() == "2"

    def test_rotation_job_sees_live_session_in_the_switch_warning(self, two_accounts, capsys):
        records = two_accounts.switcher._session_dir("2", "b@example.com") / "sessions"
        records.mkdir(parents=True)
        (records / f"{os.getpid()}.json").write_text(json.dumps({"pid": os.getpid()}))
        assert _cswap(["switch", "2", "--json"]) == 0
        payload = _switch_answer(capsys.readouterr().out)
        assert payload["switched"] is True
        assert payload["from"] == {"number": 1, "email": "a@example.com"}
        assert payload["to"] == {"number": 2, "email": "b@example.com"}
        assert any("live session" in w for w in payload["warnings"])


# --- C6: disable N, enable N ------------------------------------------------------------


def _stored_disabled(fleet: Fleet) -> dict[str, bool]:
    """Every ``accounts[N].disabled`` in the stored file: a Boolean, or no key when it is clear."""
    flags = {num: row.get("disabled", False) for num, row in fleet.sequence()["accounts"].items()}
    assert all(isinstance(flag, bool) for flag in flags.values()), flags
    return flags


def test_rotation_job_disable_and_enable_write_the_disabled_flag(fleet):
    fleet.add(1, "a@example.com")
    fleet.add(2, "b@example.com")
    fleet.log_in(1, "a@example.com")
    assert _cswap(["disable", "2"]) == 0
    assert _stored_disabled(fleet) == {"1": False, "2": True}
    assert _cswap(["enable", "2"]) == 0
    assert _stored_disabled(fleet) == {"1": False, "2": False}


# --- C7: run N -- auth login --email X ------------------------------------------------------


def test_renew_helper_run_login_splits_at_the_double_dash(temp_home, monkeypatch):
    launched = []

    class Manager:
        def __init__(self, switcher, *args, **kwargs):
            pass

        def run(self, account, claude_args, *args, **kwargs):
            launched.append((account, list(claude_args)))

    monkeypatch.setattr("claude_swap.session.SessionManager", Manager)
    _cswap(["run", "2", "--", "auth", "login", "--email", "a@example.com"])
    assert launched == [("2", ["auth", "login", "--email", "a@example.com"])]


# --- I1: the renew helper's imports -----------------------------------------------------


def _accepts(fn, *args, **kwargs) -> None:
    inspect.signature(fn).bind(*args, **kwargs)  # raises TypeError when it would not


class TestRenewHelperImports:
    def test_renew_helper_keychain_names(self):
        _accepts(_REAL_GET_PASSWORD, "service", "account")
        assert isinstance(macos_keychain.keychain_account_name(), str)
        _accepts(macos_keychain.keychain_account_name)
        assert isinstance(macos_keychain.KEYCHAIN_ERRORS, tuple)
        assert all(issubclass(e, BaseException) for e in macos_keychain.KEYCHAIN_ERRORS)

    def test_renew_helper_path_names(self, temp_home):
        assert isinstance(paths.get_backup_root(), Path)
        assert isinstance(paths.get_default_global_config_path(), Path)

    def test_renew_helper_session_names(self, temp_home):
        root = temp_home / "backup"
        d = session.session_dir_for(root, "2", "b@example.com")
        assert isinstance(d, Path)
        assert isinstance(session.keychain_service_name(str(d)), str)
        assert session.read_session_identity(d) is None
        assert session.is_session_stale(d) is False  # no marker; 0 is in (True, False) too
        assert isinstance(session.stale_marker_for(d), Path)
        assert session.STALE_MARKER == ".cswap-stale-credentials"
        _accepts(session.read_session_credentials, d)
        assert session.session_identity_drifted(d, "b@example.com", "") is False

    def test_renew_helper_lock_names(self, tmp_path):
        lock = locking.FileLock(tmp_path / ".lock", timeout=30.0)
        assert lock.acquire() is True
        lock.release()

    def test_renew_helper_model_oauth_and_process_names(self):
        assert isinstance(models.Platform.detect(), models.Platform)
        assert isinstance(models.Platform.MACOS, models.Platform)
        assert oauth.credential_fingerprint(Fleet.credentials(1)).startswith("sha256:")
        assert process_detection.is_pid_alive(os.getpid()) is True

    def test_renew_helper_usage_store_names(self):
        assert _is_integer(usage_store.AUTH_DEAD_STRIKES) and usage_store.AUTH_DEAD_STRIKES == 1
        assert _is_integer(usage_store.SCHEMA_VERSION) and usage_store.SCHEMA_VERSION == 2
        row = {"email": "b@example.com", "organizationUuid": ""}
        assert usage_store.UsageStore._matches(row, ("b@example.com", "")) is True
        assert usage_store.UsageStore._matches(row, ("c@example.com", "")) is False

    def test_renew_helper_switcher_names(self, temp_home):
        sw = ClaudeAccountSwitcher()
        _accepts(ClaudeAccountSwitcher)  # built with no arguments
        assert isinstance(sw.backup_dir, Path)
        assert isinstance(sw.lock_file, Path)
        _accepts(sw._get_sequence_data)
        assert isinstance(sw._usage_store.path, Path)
        _accepts(sw._usage_store.entries, {"2": ("b@example.com", "")})
        lock = sw._usage_store._lock()
        assert lock.acquire() is True
        lock.release()
        _accepts(sw._store._backup_enc_path, "2", "b@example.com")
        _accepts(sw._store._read_account_credentials, "2", "b@example.com", [])
        _accepts(sw.write_account_credentials, "2", "b@example.com", "{}")
        strikes = sw._usage_store.entries({"2": ("b@example.com", "")})["2"].auth_dead_strikes
        assert _is_integer(strikes) and strikes == 0


# --- W1: the usage widget's list --json and list --json --fresh ------------------------------


# What a usage window holds, by type. ``_usage_figures`` returns the ones a
# fixture fixes, to be compared; the rest depends on the clock, so its type is
# checked and its value is not compared.
_WINDOW_NUMBERS = ("pct", "expectedPct", "used", "limit")
_WINDOW_TEXTS = ("resetsAt", "countdown", "clock", "projectedExhaustionAt", "name", "currency")
_WINDOW_BOOLEANS = ("aheadOfPace", "willLastToReset")
_PACE_KEYS = {"expectedPct", "aheadOfPace"}  # what the widget draws the pace tick from


def _usage_figures(usage: dict) -> dict:
    """Each window of one W1 reading with its own figures, every value of its type.

    The row names four windows, each with ``pct`` and ``resetsAt``, a scoped
    one also with a ``name`` and the spend with its amounts and currency. The
    pace is a weekly window's alone. It is typed when it is there, as the
    countdown and the clock are: not every reading has one.

    A reading with no ``fiveHour`` gives figures with none. Whether it may
    be left out is for the test to compare, account by account (``_five_hour``).
    """
    assert isinstance(usage, dict) and isinstance(usage["scoped"], list), usage
    session = [usage["fiveHour"]] if "fiveHour" in usage else []
    for window in (*session, usage["sevenDay"], usage["spend"], *usage["scoped"]):
        assert isinstance(window, dict) and {"pct", "resetsAt"} <= window.keys(), window
        for name, value in window.items():
            if name in _WINDOW_NUMBERS:
                assert _is_number(value), (name, value)
            elif name in _WINDOW_TEXTS:
                assert isinstance(value, str), (name, value)
            elif name in _WINDOW_BOOLEANS:
                assert isinstance(value, bool), (name, value)
        assert 0 <= window.get("expectedPct", 0) <= 100, window
    for window in (*session, usage["spend"]):
        assert _PACE_KEYS.isdisjoint(window), window
    assert all(window["name"] for window in usage["scoped"]), usage["scoped"]
    return {
        **{"fiveHour": window["pct"] for window in session},
        "sevenDay": usage["sevenDay"]["pct"],
        "scoped": [(window["name"], window["pct"]) for window in usage["scoped"]],
        "spend": {key: usage["spend"][key] for key in ("pct", "used", "limit", "currency")},
    }


def _five_hour(pct: float | None) -> dict:
    """The five-hour part of an account's figures: no key where no window is reported, 0 for one at 0."""
    return {} if pct is None else {"fiveHour": pct}


def _list_answer(out: str) -> dict:
    """``list --json``'s one object, every value of the type row W1 states.

    It has no ``error`` object: the widget refuses the whole answer when it
    sees one, so only a refused list has it (``_assert_refused``).
    """
    answer = json.loads(out)
    assert "error" not in answer, answer["error"]
    assert _is_integer(answer["schemaVersion"]), answer["schemaVersion"]
    assert _is_integer(answer["activeAccountNumber"]), answer["activeAccountNumber"]
    assert isinstance(answer["accounts"], list)
    for row in answer["accounts"]:
        assert _is_account_ref(row), row
        assert isinstance(row["active"], bool), row["active"]
        assert isinstance(row["usageStatus"], str)
        assert isinstance(row.get("alias", ""), str)  # there when one is set
        if row["usage"] is not None:
            _usage_figures(row["usage"])
            assert isinstance(row["usageFetchedAt"], str)
        else:
            _usage_figures(row["lastGoodUsage"])
            assert isinstance(row["lastGoodFetchedAt"], str)
        if row["usageStatus"] == "unavailable":
            assert isinstance(row["usageError"], str)
    return answer


def _assert_refused(out: str) -> None:
    """A refused ``list --json`` prints one object whose ``error`` has a type and a message, both text.

    It is the whole output, over several lines, where the rotation job's
    stream has an object per line. The wording is not part of the contract.
    """
    error = json.loads(out)["error"]
    for field in ("type", "message"):
        assert isinstance(error[field], str) and error[field], (field, error[field])


class TestUsageWidgetList:
    @pytest.fixture
    def five_hours(self):
        """The five-hour figure of slots 1 to 3, None for no such window; a test may parametrize it."""
        return 8, 12, 17

    @pytest.fixture
    def widget_fleet(self, fleet, usage_api, five_hours):
        # Slot 2 is the live one, the middle of three, so that its number is
        # not the schema's 1, nor the first or the last of the roster.
        fleet.add(1, "a@example.com")
        fleet.add(2, "b@example.com")
        fleet.add(3, "c@example.com")
        fleet.log_in(2, "b@example.com")
        fleet.switcher.set_alias("2", "work")
        fleet.switcher.set_alias("3", "home")
        usage_api.answers = {
            "sk-1": usage_body(five_hours[0], 10, 15, spend=3, limit=700),
            "sk-2": usage_body(five_hours[1], 40, 30, spend=5, limit=900),
            "sk-3": usage_body(five_hours[2], 23, 27, spend=4, limit=600),
        }
        # All read two days ago, as the store keeps them, then slot 1's
        # token starts failing: its row carries last good usage and an error.
        real_clock = fleet.switcher._usage_store.clock
        fleet.switcher._usage_store.clock = lambda: real_clock() - 2 * DAY
        fleet.switcher.list_accounts(json_output=True)
        fleet.switcher._usage_store.clock = real_clock
        usage_api.answers["sk-1"] = 500
        return fleet

    @staticmethod
    def _assert_lists(capsys, argv: list[str], five_hours, *, live: dict) -> None:
        """``argv`` lists the widget fleet: slot 1 failing, slot 2 live at ``live``, slot 3 neither.

        Slot 1's last good reading is compared whole. No figure appears in
        two windows, so none can stand in for another. ``five_hours`` is
        the fixture's: slots 1 and 3 have that window or not, each by its
        own figure there, and slot 2 by ``live``.
        """
        assert _cswap(argv) == 0
        answer = _list_answer(capsys.readouterr().out)
        assert answer["schemaVersion"] == 1
        assert answer["activeAccountNumber"] == 2
        one, two, three = sorted(answer["accounts"], key=lambda row: row["number"])

        # Each its own; slot 1, which has none, has no such key and not an empty one.
        assert {row["number"]: row["alias"] for row in answer["accounts"] if "alias" in row} == {
            2: "work", 3: "home",
        }

        assert (two["number"], two["email"], two["active"]) == (2, "b@example.com", True)
        assert two["usageStatus"] == "ok"
        assert _usage_figures(two["usage"]) == live

        assert (one["number"], one["email"], one["active"]) == (1, "a@example.com", False)
        assert one["usage"] is None
        assert one["usageStatus"] == "unavailable"
        assert one["usageError"] == "http-500"
        assert _usage_figures(one["lastGoodUsage"]) == {
            **_five_hour(five_hours[0]), "sevenDay": 10, "scoped": [("Fable", 15)],
            "spend": {"pct": 3, "used": 21, "limit": 700, "currency": "EUR"},
        }

        assert (three["number"], three["email"], three["active"]) == (3, "c@example.com", False)
        assert three["usageStatus"] == "ok"
        assert _usage_figures(three["usage"]) == {
            **_five_hour(five_hours[2]), "sevenDay": 23, "scoped": [("Fable", 27)],
            "spend": {"pct": 4, "used": 24, "limit": 600, "currency": "EUR"},
        }

        for usage in (
            two["usage"],  # four days into its week: compute_pace gives none in the first 24 hours
            three["usage"],
            one["lastGoodUsage"],  # two days in, as a pace is measured at the fetch and not now
        ):
            for window in (usage["sevenDay"], *usage["scoped"]):
                assert _PACE_KEYS <= window.keys(), window

    @pytest.mark.parametrize("fresh", [False, True])
    def test_usage_widget_list_json_keys(self, widget_fleet, five_hours, capsys, fresh):
        argv = ["list", "--json"] + (["--fresh"] if fresh else [])
        self._assert_lists(capsys, argv, five_hours, live={
            "fiveHour": 12, "sevenDay": 40, "scoped": [("Fable", 30)],
            "spend": {"pct": 5, "used": 45, "limit": 900, "currency": "EUR"},
        })

    @pytest.mark.parametrize("fresh", [False, True])
    @pytest.mark.parametrize("five_hours", [
        (None, None, None),  # as the owner's accounts are
        (8, None, 0),  # one with the window, the live one without, one at 0, which is a reading
    ], ids=["no-five-hour", "mixed"])
    def test_usage_widget_list_leaves_out_a_window_not_reported(
        self, widget_fleet, five_hours, capsys, fresh
    ):
        # A made-up window at 0 would draw a wrong session row, and a window
        # left out because another account has none would draw no row at all.
        argv = ["list", "--json"] + (["--fresh"] if fresh else [])
        self._assert_lists(capsys, argv, five_hours, live={
            "sevenDay": 40, "scoped": [("Fable", 30)],
            "spend": {"pct": 5, "used": 45, "limit": 900, "currency": "EUR"},
        })

    def test_usage_widget_fresh_measures_again(self, widget_fleet, five_hours, usage_api, capsys):
        first = {
            "fiveHour": 12, "sevenDay": 40, "scoped": [("Fable", 30)],
            "spend": {"pct": 5, "used": 45, "limit": 900, "currency": "EUR"},
        }
        self._assert_lists(capsys, ["list", "--json"], five_hours, live=first)
        before = usage_api.requests.count("sk-2")
        usage_api.answers["sk-2"] = usage_body(13, 41, 31, spend=6, limit=900)
        # A reading this new is served; the press measures now.
        self._assert_lists(capsys, ["list", "--json"], five_hours, live=first)
        assert usage_api.requests.count("sk-2") == before
        self._assert_lists(capsys, ["list", "--json", "--fresh"], five_hours, live={
            "fiveHour": 13, "sevenDay": 41, "scoped": [("Fable", 31)],
            "spend": {"pct": 6, "used": 54, "limit": 900, "currency": "EUR"},
        })
        assert usage_api.requests.count("sk-2") == before + 1

    @pytest.mark.parametrize("fresh", [False, True])
    def test_usage_widget_reads_the_error_of_a_refused_list(self, widget_fleet, capsys, fresh):
        sequence = widget_fleet.switcher.sequence_file
        _past_a_refusal(lambda: sequence.write_text('{"accounts": {"1": '))  # torn
        code = _cswap(["list", "--json"] + (["--fresh"] if fresh else []))
        assert _is_integer(code) and code == 1
        _assert_refused(capsys.readouterr().out)


# --- section 9: the rotation job's settings with the margin at 0 (E1 to E3) --------------
#
# The install writes autoswitch.hysteresisPct 0, so that at the rotation job's
# line (99.9) and strategy (consume-first) every account is spent to its limit,
# the soonest-expiring quota first. These run the engine's own candidate
# ranking with those settings, whole-number percentages and no five-hour
# window (the owner's accounts report none), and check where it lands. The
# margin is set here, not read from a file, so the case says what it assumes.

ROTATION_SETTINGS_MARGIN_0 = AutoSwitchSettings(
    threshold=99.9, strategy="consume-first", model="Fable", hysteresis_pct=0.0,
)


class TestRotationJobEngineAtMarginZero:
    @pytest.fixture
    def tick(self, three_accounts, monkeypatch):
        """One tick of a real engine over ``readings``; the outcome and the events."""

        def run(readings):
            sw = three_accounts.switcher
            monkeypatch.setattr(sw, "usage_entries_by_account", MethodType(_entries_for(readings), sw))
            events: list = []
            engine = AutoSwitchEngine(sw, ROTATION_SETTINGS_MARGIN_0, events.append)
            assert engine.settings.hysteresis_pct == 0.0
            return engine.tick(), events

        return run

    @staticmethod
    def _switches(events):
        return [e for e in events if e.kind == "switch"]

    def test_rotation_job_e1_moves_below_the_line_to_a_sooner_peer_at_99(self, three_accounts, tick):
        outcome, events = tick({
            "1": _reading(50, 5 * DAY, 40),
            "2": _reading(99, 1 * DAY, 60),  # tightest window 99, resets sooner
            "3": _reading(30, 6 * DAY, 30),  # resets later: never a consume-first target
        })
        assert outcome is TickOutcome.SWITCHED
        (switch,) = self._switches(events)
        assert switch.trigger == "consume-first"
        assert switch.to_ref["number"] == 2
        assert three_accounts.switcher.current_account_number() == "2"

    def test_rotation_job_e2_escapes_a_full_account_to_the_soonest_reset(self, three_accounts, tick):
        outcome, events = tick({
            "1": _reading(100, 2 * DAY, 100),
            "2": _reading(60, 1 * DAY, 95),  # A: 95 on Fable, resets tomorrow
            "3": _reading(30, 5 * DAY, 20),  # B: plenty of room, resets in five days
        })
        assert outcome is TickOutcome.SWITCHED
        (switch,) = self._switches(events)
        assert switch.trigger == "at-limit"
        assert switch.to_ref["number"] == 2
        assert three_accounts.switcher.current_account_number() == "2"

    def test_rotation_job_e3_is_blocked_when_every_account_is_full(self, three_accounts, tick):
        outcome, events = tick({
            "1": _reading(100, 2 * DAY, 100),
            "2": _reading(100, 1 * DAY, 100),
            "3": _reading(100, 5 * DAY, 100),
        })
        assert outcome is TickOutcome.BLOCKED
        assert outcome.value == 3  # the rotation job's "blocked" exit code
        assert self._switches(events) == []
        assert three_accounts.switcher.current_account_number() == "1"


# --- section 9, E4: the same fleets at upstream's default margin ---------------------
#
# Proves that the setting, not the engine, restores the old rule: with
# autoswitch.hysteresisPct left at its default (10) the 1.7.0 engine keeps
# upstream's room rule.

ROTATION_SETTINGS_DEFAULT_MARGIN = AutoSwitchSettings(
    threshold=99.9, strategy="consume-first", model="Fable",
)


class TestRotationJobEngineAtTheDefaultMargin:
    @pytest.fixture
    def tick(self, three_accounts, monkeypatch):
        def run(readings):
            sw = three_accounts.switcher
            monkeypatch.setattr(sw, "usage_entries_by_account", MethodType(_entries_for(readings), sw))
            events: list = []
            engine = AutoSwitchEngine(sw, ROTATION_SETTINGS_DEFAULT_MARGIN, events.append)
            assert engine.settings.hysteresis_pct == 10.0
            return engine.tick(), events

        return run

    @staticmethod
    def _switches(events):
        return [e for e in events if e.kind == "switch"]

    def test_rotation_job_e4_no_move_below_the_line_to_a_peer_with_no_room(self, three_accounts, tick):
        outcome, events = tick({
            "1": _reading(50, 5 * DAY, 40),
            "2": _reading(99, 1 * DAY, 60),  # resets sooner, but 0.9 points of room
            "3": _reading(30, 6 * DAY, 30),
        })
        assert outcome is TickOutcome.NO_ACTION
        assert self._switches(events) == []
        assert three_accounts.switcher.current_account_number() == "1"

    def test_rotation_job_e4_escape_prefers_the_peer_with_room(self, three_accounts, tick):
        outcome, events = tick({
            "1": _reading(100, 2 * DAY, 100),
            "2": _reading(60, 1 * DAY, 95),  # A: resets tomorrow, 4.9 points of room on Fable
            "3": _reading(30, 5 * DAY, 20),  # B: room on every window
        })
        assert outcome is TickOutcome.SWITCHED
        (switch,) = self._switches(events)
        assert switch.trigger == "at-limit"
        assert switch.to_ref["number"] == 3
        assert three_accounts.switcher.current_account_number() == "3"
