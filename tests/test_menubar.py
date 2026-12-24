"""Tests for the menu bar module.

These tests never import or run rumps/AppKit. They exercise the pure helpers
(settings store, title/label formatting, usage/snapshot adapters, log parsing)
only — the auto-switch engine itself lives in ``claude_swap.autoswitch`` and is
tested there.
"""

from __future__ import annotations

import ast
import asyncio
import concurrent.futures
import configparser
import contextlib
import datetime as _dt
import enum
import errno
import json
import logging
import operator
import os
import plistlib
import re
import shlex
import shutil
import signal
import stat
import subprocess
import threading
import time
import sys
from collections.abc import Mapping
from dataclasses import replace
from functools import partial
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_swap import launch_agent, menubar, oauth, process_detection, spawn
from claude_swap.autoswitch import ErrorEvent
from claude_swap.exceptions import ClaudeSwitchError
from claude_swap.locking import FileLock
from claude_swap.menubar import ENGINE_ERROR_REPEAT_S, should_surface_engine_error
from claude_swap.switcher import USAGE_API_KEY, USAGE_RELOGIN_REQUIRED, LoginExpiry
from tests.conftest import RealStoreWriteBlocked


# --- notification identity -----------------------------------------------------

def test_notification_identity_creates_and_preserves_info_plist(tmp_path: Path):
    executable = tmp_path / "bin" / "python3"
    executable.parent.mkdir()
    info = executable.parent / "Info.plist"
    info.write_bytes(plistlib.dumps({"ExistingKey": "kept"}))

    result = menubar.ensure_notification_identity(executable, platform="darwin")

    assert result == info
    data = plistlib.loads(info.read_bytes())
    assert data["CFBundleIdentifier"] == "com.claude-swap.menubar"
    assert data["CFBundleName"] == "claude-swap"
    assert data["ExistingKey"] == "kept"


def test_notification_identity_heals_corrupt_info_plist(tmp_path: Path):
    executable = tmp_path / "bin" / "python3"
    executable.parent.mkdir()
    info = executable.parent / "Info.plist"
    # truncated XML plist: plistlib raises ExpatError, not InvalidFileException
    info.write_bytes(
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<plist version="1.0"><dict><key>CFBundle'
    )

    result = menubar.ensure_notification_identity(executable, platform="darwin")

    assert result == info
    data = plistlib.loads(info.read_bytes())
    assert data["CFBundleIdentifier"] == "com.claude-swap.menubar"
    assert data["CFBundleName"] == "claude-swap"
    assert not (executable.parent / "Info.plist.tmp").exists()


def test_notification_identity_is_noop_off_macos(tmp_path: Path):
    executable = tmp_path / "bin" / "python3"
    assert menubar.ensure_notification_identity(
        executable, platform="linux"
    ) is None
    assert not (executable.parent / "Info.plist").exists()


# --- settings ------------------------------------------------------------------

def test_settings_defaults_when_file_missing(tmp_path: Path):
    s = menubar.MenuBarSettings.load(tmp_path / "nope.json")
    assert s.show_account_name is True
    assert s.title_pct == "both"
    assert s.refresh_interval == 60
    assert s.auto_switch_enabled is False


def test_settings_round_trip(tmp_path: Path):
    path = tmp_path / "menubar_settings.json"
    original = menubar.MenuBarSettings(
        show_account_name=False,
        title_pct="5h",
        refresh_interval=300,
        auto_switch_enabled=True,
    )
    original.save(path)
    loaded = menubar.MenuBarSettings.load(path)
    assert loaded == original


def test_settings_save_is_atomic(tmp_path: Path, monkeypatch):
    # The CLI and the running menu bar share this file, and load() reads a
    # torn write as defaults (auto-switch off), so save() must not truncate
    # in place.
    calls = []
    monkeypatch.setattr(
        menubar, "atomic_write_text", lambda path, text, **kw: calls.append((path, kw))
    )
    path = tmp_path / "menubar_settings.json"
    menubar.MenuBarSettings(auto_switch_enabled=True).save(path)
    assert calls == [(path, {"mode": 0o600})]


def test_settings_corrupt_file_falls_back_to_defaults(tmp_path: Path):
    path = tmp_path / "menubar_settings.json"
    path.write_text("{ this is not json", encoding="utf-8")
    s = menubar.MenuBarSettings.load(path)
    assert s == menubar.MenuBarSettings()


def test_settings_ignores_unknown_and_bad_types(tmp_path: Path):
    path = tmp_path / "menubar_settings.json"
    path.write_text(
        json.dumps(
            {"refresh_interval": "fast", "bogus": 1, "show_account_name": False}
        ),
        encoding="utf-8",
    )
    s = menubar.MenuBarSettings.load(path)
    # bad-typed refresh_interval falls back to default; valid bool is kept
    assert s.refresh_interval == 60
    assert s.show_account_name is False


_USAGE = {
    "five_hour": {"pct": 42.0},
    "seven_day": {"pct": 18.0},
    "spend": {"pct": 30.0, "used": 3.0, "limit": 10.0},
}


# --- usage display helpers -----------------------------------------------------

def test_tightest_pct_uses_max_window():
    assert menubar.tightest_pct(_USAGE) == 42.0


def test_tightest_pct_none_for_non_dict_or_empty():
    assert menubar.tightest_pct("no credentials") is None
    assert menubar.tightest_pct(None) is None
    assert menubar.tightest_pct({"spend": {"pct": 90.0}}) is None  # no 5h/7d


def test_usage_summary_dict():
    assert menubar.usage_summary(_USAGE) == "5h 42% · 7d 18% · $ 30%"


def test_usage_summary_partial_windows():
    assert menubar.usage_summary({"five_hour": {"pct": 5.0}}) == "5h 5%"


def test_usage_summary_includes_scoped_model_limits():
    # Per-model weekly limits (e.g. Fable) come through as usage["scoped"], after
    # 5h/7d and before spend.
    usage = {
        "five_hour": {"pct": 82.0},
        "seven_day": {"pct": 12.0},
        "scoped": [{"name": "Fable", "pct": 4.0}],
        "spend": {"pct": 30.0},
    }
    assert menubar.usage_summary(usage) == "5h 82% · 7d 12% · Fable 4% · $ 30%"


def test_usage_summary_leads_with_a_probe_rejection():
    usage = {
        "five_hour": {"pct": 20.0},
        "seven_day": {"pct": 30.0},
        "rejected": {
            "retry_after_s": 3600.0,
            "resets_at": _dt.datetime.fromtimestamp(
                _NOW + 3600, tz=_dt.timezone.utc
            ).isoformat(),
        },
    }
    assert menubar.usage_summary(usage, _NOW) == "rejected (!) (1h 0m) · 5h 20% · 7d 30%"


def test_usage_summary_scoped_over_limit_marker():
    usage = {"scoped": [{"name": "Fable", "pct": 100.0}]}
    assert menubar.usage_summary(usage) == "Fable 100% (!)"


def test_usage_summary_scoped_multiple_and_countdown():
    usage = {
        "scoped": [
            {"name": "Fable", "pct": 4.0, "resets_at": _iso(2 * 3600)},
            {"name": "Opus", "pct": 55.0},
        ],
    }
    assert menubar.usage_summary(usage, _NOW) == "Fable 4% (2h 0m) · Opus 55%"


def test_usage_summary_string_sentinel_passthrough():
    assert menubar.usage_summary("no credentials") == "no credentials"


def test_usage_summary_none():
    assert menubar.usage_summary(None) == "usage unavailable"


def test_usage_summary_seven_day_ahead_of_pace_marker():
    # 1 day elapsed of the week, 50% used -> far ahead of the ~14% expected.
    usage = {"seven_day": {"pct": 50.0, "resets_at": _iso(6 * 86400)}}
    out = menubar.usage_summary(usage, _NOW, fetched_at=_NOW)
    assert out == "7d 50% (ahead) (6d 0h)"


def test_usage_summary_five_hour_never_shows_pace_marker():
    usage = {"five_hour": {"pct": 90.0, "resets_at": _iso(4 * 3600)}}
    out = menubar.usage_summary(usage, _NOW, fetched_at=_NOW)
    assert "ahead" not in out


def test_usage_summary_scoped_ahead_of_pace_marker():
    usage = {"scoped": [{"name": "Fable", "pct": 50.0, "resets_at": _iso(6 * 86400)}]}
    out = menubar.usage_summary(usage, _NOW, fetched_at=_NOW)
    assert out == "Fable 50% (ahead) (6d 0h)"


def test_usage_summary_maxed_scoped_marker_wins_over_pace():
    # At/over the limit shows "(!)" — the more urgent signal — not "(ahead)".
    usage = {"scoped": [{"name": "Fable", "pct": 100.0, "resets_at": _iso(6 * 86400)}]}
    out = menubar.usage_summary(usage, _NOW, fetched_at=_NOW)
    assert "(!)" in out
    assert "ahead" not in out


def test_usage_summary_no_pace_marker_without_fetched_at():
    usage = {"seven_day": {"pct": 50.0, "resets_at": _iso(6 * 86400)}}
    out = menubar.usage_summary(usage, _NOW)
    assert "ahead" not in out


def test_usage_summary_no_pace_marker_on_a_window_past_its_reset():
    # The stored 95% describes the week that ended (stale cache, not refetched
    # since the reset): no figure, so nothing to call ahead of pace.
    usage = {"seven_day": {"pct": 95.0, "resets_at": _iso(-3 * 86400)}}
    assert menubar.usage_summary(usage, _NOW, fetched_at=_NOW - 4 * 86400) == "7d ?"


def test_usage_summary_scoped_no_marker_on_a_window_past_its_reset():
    # Neither "(ahead)" nor the at-limit "(!)" outlives the window it was read in.
    for pct in (95.0, 100.0):
        usage = {"scoped": [{"name": "Fable", "pct": pct, "resets_at": _iso(-3 * 86400)}]}
        assert menubar.usage_summary(usage, _NOW, fetched_at=_NOW - 4 * 86400) == "Fable ?"


def test_format_account_label():
    label = menubar.format_account_label(2, "loc@papaya.asia", _USAGE)
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30%"


def test_format_account_label_with_alias():
    label = menubar.format_account_label(2, "loc@papaya.asia", _USAGE, alias="dev")
    assert label == "2  dev  (loc@papaya.asia)  5h 42% · 7d 18% · $ 30%"


def test_format_account_label_paused_marker():
    # Disabled with no hold of the rotation guard on it: the owner's own pause.
    label = menubar.format_account_label(2, "loc@papaya.asia", _USAGE, disabled=True)
    assert label == "2  loc@papaya.asia  (paused)  5h 42% · 7d 18% · $ 30%"


# --- held or paused: the rotation guard's hold marker ------------------------------
#
# cswap knows one disabled flag per account. The rotation daemon
# (cswap-rotate, a separate script) sets that same flag for its 5-hour guard
# and records each hold in ~/Library/Logs/cswap-rotate.hold5h as
# `N:email:<ISO release time>`, with `:releasing` / `:released` appended
# while a release is under way. These tests mirror its tolerant parser.

_HOLD_NOW = 1_800_000_000.0


def _hold_iso(delta_s):
    return _dt.datetime.fromtimestamp(_HOLD_NOW + delta_s, _dt.timezone.utc).isoformat()


def _marker(tmp_path, text):
    path = tmp_path / "cswap-rotate.hold5h"
    path.write_text(text, encoding="utf-8")
    return path


def test_hold_marker_missing_file_is_no_holds(tmp_path):
    assert menubar.read_hold_marker(tmp_path / "cswap-rotate.hold5h") == {}


def test_hold_marker_unreadable_is_unknown(tmp_path):
    # A directory where the file should be, and bytes that are not UTF-8:
    # a marker that cannot be read is unknown, never "no holds".
    assert menubar.read_hold_marker(tmp_path) is None
    bad = tmp_path / "bad.hold5h"
    bad.write_bytes(b"2:b@x.com:\xff\xfe")
    assert menubar.read_hold_marker(bad) is None


@pytest.mark.parametrize(
    "text",
    [
        "junk",
        ":b@x.com",  # no slot
        "2:b@x.com:not-a-time",
        "2:b@x.com:2026-10-23T01:10:00",  # a time with no offset, as the daemon refuses it
        "2:b@x.com:2026-10-23T01:10:00+00:00 junk",  # one bad token spoils the read
    ],
)
def test_hold_marker_garbage_is_unknown(tmp_path, text):
    assert menubar.read_hold_marker(_marker(tmp_path, text)) is None


@pytest.mark.parametrize(
    "text, expected",
    [
        ("2", {"2": (None, None, None)}),  # the first release's bare slot: no identity
        ("2:b@x.com", {"2": ("b@x.com", None, None)}),  # no release time recorded
        (f"2:b@x.com:{_hold_iso(1680)}", {"2": ("b@x.com", _HOLD_NOW + 1680, None)}),
        (f"2:b@x.com:{_hold_iso(1680)}:releasing", {"2": ("b@x.com", _HOLD_NOW + 1680, "releasing")}),
        (f"2:b@x.com:{_hold_iso(1680)}:released", {"2": ("b@x.com", _HOLD_NOW + 1680, "released")}),
        ("2:b@x.com:releasing", {"2": ("b@x.com", None, "releasing")}),
        ("2:b@x.com:2026-10-23T01:10:00Z", {"2": ("b@x.com", 1792717800.0, None)}),  # "Z" is UTC
    ],
)
def test_hold_marker_entry_forms(tmp_path, text, expected):
    assert menubar.read_hold_marker(_marker(tmp_path, text + "\n")) == expected


def test_hold_marker_reads_the_live_shape(tmp_path):
    text = "2:held@example.com:2026-10-23T01:10:00.372185+00:00\n"
    when = _dt.datetime(2026, 10, 23, 1, 10, 0, 372185, tzinfo=_dt.timezone.utc).timestamp()
    assert menubar.read_hold_marker(_marker(tmp_path, text)) == {"2": ("held@example.com", when, None)}


def test_hold_marker_two_entries(tmp_path):
    text = f"2:b@x.com:{_hold_iso(1680)}\n3:c@x.com:{_hold_iso(60)}:released\n"
    assert menubar.read_hold_marker(_marker(tmp_path, text)) == {
        "2": ("b@x.com", _HOLD_NOW + 1680, None),
        "3": ("c@x.com", _HOLD_NOW + 60, "released"),
    }


def test_hold_marker_default_path_is_the_daemons_under_home(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    path = menubar.hold_marker_path()
    assert path == tmp_path / "Library" / "Logs" / "cswap-rotate.hold5h"
    assert menubar.read_hold_marker() == {}  # not there yet
    path.parent.mkdir(parents=True)
    path.write_text(f"2:b@x.com:{_hold_iso(60)}\n", encoding="utf-8")
    assert menubar.read_hold_marker() == {"2": ("b@x.com", _HOLD_NOW + 60, None)}


_UNTIL = _HOLD_NOW + 28 * 60


_NOT_HELD = "not held"


@pytest.mark.parametrize(
    "holds, num, email, held_until",
    [
        ({"2": ("b@x.com", _UNTIL, None)}, "2", "b@x.com", _UNTIL),
        ({"2": ("b@x.com", _UNTIL, None)}, 2, "b@x.com", _UNTIL),  # an int slot
        ({"2": ("b@x.com", None, None)}, "2", "b@x.com", None),  # held, no release time recorded
        # Still the guard's while the release is under way.
        ({"2": ("b@x.com", _UNTIL, "releasing")}, "2", "b@x.com", _UNTIL),
        # The guard is done with it: a slot still disabled is the owner's.
        ({"2": ("b@x.com", _UNTIL, "released")}, "2", "b@x.com", _NOT_HELD),
        # A hold belongs to the account it was taken on, not the slot.
        ({"2": ("b@x.com", _UNTIL, None)}, "2", "other@x.com", _NOT_HELD),
        ({"2": ("b@x.com", _UNTIL, None)}, "3", "b@x.com", _NOT_HELD),
        ({"2": (None, None, None)}, "2", "b@x.com", _NOT_HELD),  # a bare slot names no account
        ({}, "2", "b@x.com", _NOT_HELD),
        (None, "2", "b@x.com", _NOT_HELD),  # unknown: never held
    ],
)
def test_guard_hold_needs_the_slot_and_the_email(holds, num, email, held_until):
    expected = None if held_until == _NOT_HELD else menubar.GuardHold(held_until)
    assert menubar.guard_hold(holds, num, email) == expected


@pytest.mark.parametrize(
    "held_until, expected",
    [
        (_UNTIL, "held · 28m"),
        (_HOLD_NOW + 2 * 3600 + 5 * 60, "held · 2h 5m"),  # the rows' countdown format
        (_HOLD_NOW + 30, "held · 0m"),
        (_HOLD_NOW, "held"),  # due now
        (_HOLD_NOW - 60, "held"),  # past: the guard releases it on its next tick
        (None, "held"),  # no release time recorded
        (_NOT_HELD, "paused"),
    ],
)
def test_out_of_rotation_word(held_until, expected):
    hold = None if held_until == _NOT_HELD else menubar.GuardHold(held_until)
    assert menubar.out_of_rotation_word(hold, _HOLD_NOW) == expected


def _held_label(holds, disabled=True, email="loc@papaya.asia"):
    return menubar.format_account_label(2, email, _USAGE, _HOLD_NOW, disabled=disabled, holds=holds)


def test_format_account_label_says_held_with_its_countdown():
    holds = {"2": ("loc@papaya.asia", _UNTIL, None)}
    assert _held_label(holds) == "2  loc@papaya.asia  (held · 28m)  5h 42% · 7d 18% · $ 30%"


def test_format_account_label_held_past_its_release_is_just_held():
    holds = {"2": ("loc@papaya.asia", _HOLD_NOW - 60, None)}
    assert _held_label(holds) == "2  loc@papaya.asia  (held)  5h 42% · 7d 18% · $ 30%"


@pytest.mark.parametrize(
    "holds",
    [
        {},  # no marker file
        None,  # a marker that cannot be read
        {"2": ("someone@else.com", _UNTIL, None)},  # the slot now holds another account
        {"2": ("loc@papaya.asia", _UNTIL, "released")},  # the guard let it go; the owner disabled it since
        {"3": ("loc@papaya.asia", _UNTIL, None)},  # another slot
    ],
)
def test_format_account_label_paused_when_the_guard_does_not_hold_it(holds):
    assert _held_label(holds) == "2  loc@papaya.asia  (paused)  5h 42% · 7d 18% · $ 30%"


def test_format_account_label_says_nothing_for_an_enabled_account_in_the_marker():
    # Not disabled: whatever the marker says, it is in rotation.
    holds = {"2": ("loc@papaya.asia", _UNTIL, None)}
    assert _held_label(holds, disabled=False) == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30%"


def test_format_account_label_login_due():
    now = 1_000_000.0
    label = menubar.format_account_label(
        2, "loc@papaya.asia", _USAGE, now=now, login_expires_at=now + 5 * 86400 + 12 * 3600
    )
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30% · re-login in 5d 12h"


def test_format_account_label_login_not_due_yet_says_nothing():
    now = 1_000_000.0
    label = menubar.format_account_label(
        2, "loc@papaya.asia", _USAGE, now=now, login_expires_at=now + 23 * 86400
    )
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30%"


def test_format_account_label_login_unknown_says_nothing():
    label = menubar.format_account_label(2, "loc@papaya.asia", _USAGE, login_expires_at=None)
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30%"


def test_format_account_label_login_past():
    now = 1_000_000.0
    label = menubar.format_account_label(
        2, "loc@papaya.asia", _USAGE, now=now, login_expires_at=now - 60
    )
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30% · re-login needed"


def test_format_account_label_quarantined_row_already_says_it():
    # The sentinel text is the row's usage summary; no second "re-login".
    now = 1_000_000.0
    label = menubar.format_account_label(
        2, "loc@papaya.asia", menubar.SENTINEL_NOTES[USAGE_RELOGIN_REQUIRED],
        now=now, login_expires_at=now - 60, quarantined=True,
    )
    assert label == "2  loc@papaya.asia  re-login needed"


def test_format_account_label_keeps_upstreams_positional_order():
    # The fork's names_only and holds come after upstream's parameters,
    # keyword-only: upstream's nine positional slots bind as upstream wrote
    # them, so a positional login expiry is never taken for names_only.
    import inspect

    params = inspect.signature(menubar.format_account_label).parameters.values()
    assert [p.name for p in params if p.kind is p.POSITIONAL_OR_KEYWORD] == [
        "num", "email", "usage", "now", "alias", "disabled", "fetched_at",
        "login_expires_at", "quarantined",
    ]
    assert {p.name for p in params if p.kind is p.KEYWORD_ONLY} == {"names_only", "holds"}
    now = 1_000_000.0
    label = menubar.format_account_label(
        2, "b@example.com", _USAGE, now, None, False, None, now + 5 * 86400 + 12 * 3600, False
    )
    assert label.endswith("· re-login in 5d 12h")


def test_format_account_label_usage_unavailable_still_carries_the_note():
    now = 1_000_000.0
    label = menubar.format_account_label(
        2, "loc@papaya.asia", None, now=now, login_expires_at=now + 5 * 3600 + 7 * 60
    )
    assert label == "2  loc@papaya.asia  usage unavailable · re-login in 5h 7m"


# --- usage logging -------------------------------------------------------------

def test_format_usage_log_full():
    usage = {
        "five_hour": {"pct": 35.0, "clock": "06:59"},
        "seven_day": {"pct": 55.0, "clock": "Jun 29 21:59"},
    }
    assert menubar.format_usage_log("a@x.com", usage) == (
        "usage a@x.com: 5h 35% (resets 06:59) · 7d 55% (resets Jun 29 21:59)"
    )


def test_format_usage_log_without_clock():
    usage = {"five_hour": {"pct": 0.0}, "seven_day": {"pct": 12.0}}
    assert menubar.format_usage_log("a@x.com", usage) == "usage a@x.com: 5h 0% · 7d 12%"


def test_format_usage_log_partial_window():
    usage = {"seven_day": {"pct": 12.0, "clock": "Jul 3"}}
    assert menubar.format_usage_log("a@x.com", usage) == "usage a@x.com: 7d 12% (resets Jul 3)"


def test_format_usage_log_none_when_no_numeric_window():
    assert menubar.format_usage_log("a@x.com", None) is None
    assert menubar.format_usage_log("a@x.com", "rate limited") is None
    assert menubar.format_usage_log("a@x.com", {"spend": {"pct": 5.0}}) is None


def test_usage_log_key_ignores_clock_tracks_pct():
    u1 = {"five_hour": {"pct": 35.0, "clock": "06:59"}, "seven_day": {"pct": 55.0}}
    u2 = {"five_hour": {"pct": 35.0, "clock": "07:59"}, "seven_day": {"pct": 55.0}}
    u3 = {"five_hour": {"pct": 36.0}, "seven_day": {"pct": 55.0}}
    assert menubar._usage_log_key(u1) == menubar._usage_log_key(u2)  # clock-only change
    assert menubar._usage_log_key(u1) != menubar._usage_log_key(u3)  # pct change
    assert menubar._usage_log_key(None) == (None, None)


# --- title ---------------------------------------------------------------------

def test_format_title_flags_a_rejected_active_account():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="5h")
    usage = {**_USAGE, "rejected": {"retry_after_s": None, "resets_at": None}}
    assert menubar.format_title("loc@papaya.asia", usage, s) == "⇄ loc · rejected (!) · 42%"


def test_format_title_name_and_5h():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="5h")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ loc · 42%"


def test_format_title_prefers_alias_over_local_part():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="off")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s, alias="dev") == "⇄ dev"


def test_format_title_name_only_when_pct_off():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="off")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ loc"


def test_format_title_5h_only():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="5h")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ 42%"


def test_format_title_7d_only():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="7d")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ 18%"


def test_format_title_both_windows():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ 42% · 18%"


def test_format_title_both_windows_with_name():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="both")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄ loc · 42% · 18%"


def test_format_title_icon_only_when_off():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="off")
    assert menubar.format_title("loc@papaya.asia", _USAGE, s) == "⇄"


def test_format_title_scoped_appends_model_limits():
    # title_pct="off" + title_scoped gives a title tracking only the scoped model
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="off", title_scoped=True)
    usage = {**_USAGE, "scoped": [{"name": "Fable", "pct": 55.0}]}
    assert menubar.format_title("loc@papaya.asia", usage, s) == "⇄ loc · Fable 55%"


def test_format_title_scoped_after_windows_multiple_models():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both", title_scoped=True)
    usage = {
        **_USAGE,
        "scoped": [{"name": "Fable", "pct": 55.0}, {"name": "Opus", "pct": 7.0}],
    }
    assert menubar.format_title("loc@papaya.asia", usage, s) == "⇄ 42% · 18% · Fable 55% · Opus 7%"


def test_format_title_scoped_off_by_default():
    # default settings ignore scoped windows entirely
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="off")
    usage = {**_USAGE, "scoped": [{"name": "Fable", "pct": 55.0}]}
    assert not s.title_scoped
    assert menubar.format_title("loc@papaya.asia", usage, s) == "⇄"


def test_format_title_icon_only_when_no_active_account():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="both")
    assert menubar.format_title(None, None, s) == "⇄"


def test_format_title_truncates_long_local_part():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="off")
    title = menubar.format_title("averylonglocalpart@example.com", None, s)
    assert title == "⇄ averylonglo*"  # 12 chars: 11 letters + asterisk marker


def test_format_title_both_drops_unavailable_windows():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    assert menubar.format_title("loc@x.com", "no credentials", s) == "⇄"


def test_format_title_both_keeps_available_window():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    # only 5h present -> 7d dropped, no trailing separator
    assert menubar.format_title("loc@x.com", {"five_hour": {"pct": 9.0}}, s) == "⇄ 9%"


def test_format_title_and_summary_with_a_null_five_hour_window():
    # Ultra accounts have no 5-hour limit; the usage API reports the window as null.
    usage = oauth.build_usage_result({"five_hour": None, "seven_day": {"utilization": 25.0}})
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    assert menubar.format_title("loc@x.com", usage, s) == "⇄ 25%"
    assert menubar.usage_summary(usage) == "7d 25%"


# --- reset-time helpers --------------------------------------------------------

def test_resets_at_ts_orders_and_handles_missing():
    early = {"resets_at": "2026-06-24T07:00:00+00:00"}
    late = {"resets_at": "2026-06-26T07:00:00+00:00"}
    assert menubar._resets_at_ts(early) < menubar._resets_at_ts(late)
    assert menubar._resets_at_ts({"pct": 5.0}) == float("inf")   # no resets_at
    assert menubar._resets_at_ts({"resets_at": "garbage"}) == float("inf")
    assert menubar._resets_at_ts(None) == float("inf")


_NOW = 1_000_000.0


def _iso(delta_s):  # ISO-8601 for _NOW + delta_s, UTC
    return _dt.datetime.fromtimestamp(_NOW + delta_s, _dt.timezone.utc).isoformat()


def test_live_countdown_formats_from_resets_at():
    assert menubar._live_countdown({"resets_at": _iso(9 * 3600 + 5 * 60)}, _NOW) == "9h 5m"
    assert menubar._live_countdown({"resets_at": _iso(86400 + 19 * 3600)}, _NOW) == "1d 19h"
    assert menubar._live_countdown({"resets_at": _iso(34 * 60)}, _NOW) == "34m"


def test_live_countdown_none_when_passed_or_missing():
    assert menubar._live_countdown({"resets_at": _iso(-60)}, _NOW) is None   # already reset
    assert menubar._live_countdown({"pct": 5.0}, _NOW) is None               # no resets_at
    assert menubar._live_countdown("no credentials", _NOW) is None


def test_usage_summary_live_countdown_from_resets_at():
    usage = {
        "five_hour": {"pct": 42.0, "resets_at": _iso(2 * 3600 + 33 * 60)},
        "seven_day": {"pct": 18.0, "resets_at": _iso(86400 + 19 * 3600)},
        "spend": {"pct": 30.0},
    }
    assert menubar.usage_summary(usage, _NOW) == "5h 42% (2h 33m) · 7d 18% (1d 19h) · $ 30%"


def test_usage_summary_omits_countdown_when_missing():
    usage = {"five_hour": {"pct": 53.0}, "seven_day": {"pct": 8.0}}
    assert menubar.usage_summary(usage, _NOW) == "5h 53% · 7d 8%"


# --- switch-history log parsing ------------------------------------------------

_SWITCH_LOG = (
    "2026-06-27 00:57:50,178 - INFO - Switched from account 1 to 3\n"
    "2026-06-27 02:06:21,302 - INFO - usage a@x.com: 5h 10%\n"
    "2026-06-27 02:10:00,000 - INFO - Switched from account 3 to 1\n"
)


def test_parse_switch_history_most_recent_first():
    assert menubar.parse_switch_history(_SWITCH_LOG) == [
        "3 → 1   2026-06-27 02:10",
        "1 → 3   2026-06-27 00:57",
    ]


def test_parse_switch_history_respects_limit():
    lines = "\n".join(
        f"2026-06-27 0{i}:00:00,000 - INFO - Switched from account 1 to 2"
        for i in range(1, 6)
    )
    out = menubar.parse_switch_history(lines, limit=2)
    assert len(out) == 2
    assert out[0] == "1 → 2   2026-06-27 05:00"  # newest first


def test_parse_switch_history_empty_or_no_matches():
    assert menubar.parse_switch_history("") == []
    assert menubar.parse_switch_history("nothing relevant here") == []


# --- snapshot adapter (fakes for AccountsSnapshot / UsageEntry) -----------------

class _FakeEntry:
    def __init__(self, sentinel=None, last_good=None, fetched_at=None):
        self.sentinel = sentinel
        self.last_good = last_good
        self.fetched_at = fetched_at


class _FakeAcct:
    def __init__(
        self, number, email, is_active, usage, alias="", disabled=False, login_expires_at=None
    ):
        self.number = number
        self.email = email
        self.is_active = is_active
        self.usage = usage
        self.alias = alias
        self.disabled = disabled
        self.login_expires_at = login_expires_at


class _FakeSnap:
    def __init__(self, accounts):
        self.accounts = accounts


def test_account_display_usage_sentinel_note_last_good_or_none():
    assert menubar._account_display_usage(
        _FakeEntry(sentinel=USAGE_API_KEY)
    ) == menubar.SENTINEL_NOTES[USAGE_API_KEY]
    lg = {"five_hour": {"pct": 5.0}}
    assert menubar._account_display_usage(_FakeEntry(last_good=lg)) == lg
    assert menubar._account_display_usage(_FakeEntry()) is None


def test_adapt_snapshot_shape_and_active_selection():
    # _adapt_snapshot is a pure transform of an AccountsSnapshot (the fetch
    # pacing now lives in SnapshotSource, tested separately).
    lg = {"five_hour": {"pct": 10.0}, "seven_day": {"pct": 20.0}}
    accts = [
        _FakeAcct(
            "1", "a@x.com", True, _FakeEntry(last_good=lg, fetched_at=123.0), login_expires_at=456.0
        ),
        _FakeAcct(
            "2", "b@x.com", False, _FakeEntry(sentinel=USAGE_API_KEY), disabled=True
        ),
        _FakeAcct(
            "3", "c@x.com", False, _FakeEntry(sentinel=USAGE_RELOGIN_REQUIRED)
        ),
    ]
    snap = menubar._adapt_snapshot(_FakeSnap(accts))
    assert snap["active_email"] == "a@x.com"
    assert snap["active_usage"] == lg
    assert snap["active_alias"] == ""
    # (num, email, is_active, display_usage, last_good, alias, disabled, fetched_at, login_expires_at, quarantined)
    assert snap["accounts"][0] == ("1", "a@x.com", True, lg, lg, "", False, 123.0, 456.0, False)
    # sentinel account: display is the human note, last_good/fetched_at are None; disabled carried through
    assert snap["accounts"][1] == (
        "2", "b@x.com", False, menubar.SENTINEL_NOTES[USAGE_API_KEY], None, "", True, None, None, False,
    )
    # the re-login sentinel is the one that marks the account quarantined
    assert snap["accounts"][2][9] is True


def test_adapt_snapshot_empty():
    assert menubar._adapt_snapshot(_FakeSnap([])) == menubar.EMPTY_SNAPSHOT


def test_adapt_snapshot_reads_the_hold_marker_once(tmp_path, monkeypatch):
    path = _marker(tmp_path, f"2:b@x.com:{_hold_iso(60)}\n")
    reads = []
    real = menubar.read_hold_marker
    monkeypatch.setattr(menubar, "read_hold_marker", lambda p=None: reads.append(p) or real(p))
    accts = [
        _FakeAcct("1", "a@x.com", True, _FakeEntry(last_good={"five_hour": {"pct": 1.0}})),
        _FakeAcct("2", "b@x.com", False, _FakeEntry(), disabled=True),
    ]
    snap = menubar._adapt_snapshot(_FakeSnap(accts), marker_path=path)
    assert reads == [path]  # once for the whole snapshot, not once per account
    assert snap["holds"] == {"2": ("b@x.com", _HOLD_NOW + 60, None)}


def test_adapt_snapshot_reads_the_daemons_marker_by_default(tmp_path, monkeypatch):
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
    path = menubar.hold_marker_path()
    path.parent.mkdir(parents=True)
    path.write_text(f"2:b@x.com:{_hold_iso(60)}\n", encoding="utf-8")
    assert menubar._adapt_snapshot(_FakeSnap([]))["holds"] == {"2": ("b@x.com", _HOLD_NOW + 60, None)}


def test_adapt_snapshot_keeps_an_unreadable_marker_unknown(tmp_path):
    assert menubar._adapt_snapshot(_FakeSnap([]), marker_path=tmp_path)["holds"] is None


def test_take_worker_snapshot_bypasses_store_only_on_explicit_refresh():
    calls = []

    class _FakeSource:
        def take(self, *, full=False, store_only=False, **_):
            calls.append((full, store_only))
            return _FakeSnap([])

    source = _FakeSource()
    _, store_only = menubar._take_worker_snapshot(
        source, full=False, has_engine=True
    )
    assert store_only is True
    assert calls[-1] == (False, True)

    _, store_only = menubar._take_worker_snapshot(
        source, full=True, has_engine=True
    )
    assert store_only is False
    assert calls[-1] == (True, False)

    _, store_only = menubar._take_worker_snapshot(
        source, full=False, has_engine=False
    )
    assert store_only is False
    assert calls[-1] == (False, False)


def test_take_worker_snapshot_carries_a_press_s_re_measure_past_the_engine():
    # Refresh now re-measures every account (``fresh``), engine or not; the
    # read is never store-only then. A routine read never asks for it.
    calls = []

    class _FakeSource:
        def take(self, **kwargs):
            calls.append(kwargs)
            return _FakeSnap([])

    _, store_only = menubar._take_worker_snapshot(
        _FakeSource(), full=True, has_engine=True, fresh=True
    )
    assert store_only is False
    assert calls[-1] == {"full": True, "store_only": False, "fresh": True}

    menubar._take_worker_snapshot(_FakeSource(), full=False, has_engine=True)
    assert calls[-1] == {"full": False, "store_only": True, "fresh": False}


# --- a window whose recorded reset has passed (issue #376) ---------------------

def test_usage_summary_shows_no_figure_for_a_window_past_its_reset():
    # The report's reading: the 5h window is over, the weekly one still open.
    usage = {
        "five_hour": {"pct": 19.0, "resets_at": _iso(-43 * 3600)},
        "seven_day": {"pct": 22.0, "resets_at": _iso(3 * 86400)},
    }
    assert menubar.usage_summary(usage, _NOW) == "5h ? · 7d 22% (3d 0h)"


def test_usage_summary_does_not_project_a_passed_weekly_reset():
    # No 0% and no next reset worked out from a 7-day cadence: nothing has
    # been read since the reset, so nothing is claimed about the new week.
    usage = {
        "five_hour": {"pct": 10.0},
        "seven_day": {"pct": 95.0, "resets_at": _iso(-86400)},
    }
    assert menubar.usage_summary(usage, _NOW) == "5h 10% · 7d ?"
    weeks_ago = {"seven_day": {"pct": 80.0, "resets_at": _iso(-10 * 86400)}}
    assert menubar.usage_summary(weeks_ago, _NOW) == "7d ?"


def test_usage_summary_passed_from_the_reset_instant_on():
    at_reset = {"five_hour": {"pct": 53.0, "resets_at": _iso(0)}}
    assert menubar.usage_summary(at_reset, _NOW) == "5h ?"
    a_minute_left = {"five_hour": {"pct": 53.0, "resets_at": _iso(60)}}
    assert menubar.usage_summary(a_minute_left, _NOW) == "5h 53% (1m)"


def test_measured_zero_and_missing_window_are_not_a_passed_reset():
    # A measured 0% is a figure, and a window the account lacks has no row;
    # neither is the "?" of a window whose reset has passed.
    usage = {"seven_day": {"pct": 0.0, "resets_at": _iso(6 * 86400)}}
    assert menubar.usage_summary(usage, _NOW) == "7d 0% (6d 0h)"
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    assert menubar.format_title("a@x.com", usage, s, _NOW) == "⇄ 0%"


def test_format_title_keeps_each_figure_in_place_past_a_reset():
    # The title tells 5h from 7d by position alone, so a window past its
    # reset leaves a placeholder instead of closing the gap.
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="both")
    five_passed = {
        "five_hour": {"pct": 19.0, "resets_at": _iso(-43 * 3600)},
        "seven_day": {"pct": 22.0, "resets_at": _iso(3 * 86400)},
    }
    assert menubar.format_title("a@x.com", five_passed, s, _NOW) == "⇄ ? · 22%"
    weekly_passed = {
        "five_hour": {"pct": 19.0, "resets_at": _iso(3600)},
        "seven_day": {"pct": 95.0, "resets_at": _iso(-86400)},
    }
    assert menubar.format_title("a@x.com", weekly_passed, s, _NOW) == "⇄ 19% · ?"


def test_format_title_scoped_past_its_reset():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="off", title_scoped=True)
    usage = {"scoped": [
        {"name": "Fable", "pct": 100.0, "resets_at": _iso(-86400)},
        {"name": "Opus", "pct": 7.0, "resets_at": _iso(86400)},
    ]}
    assert menubar.format_title("a@x.com", usage, s, _NOW) == "⇄ Fable ? · Opus 7%"


def test_format_title_fills_the_7d_slot_from_a_scoped_window_without_seven_day():
    # Team/Enterprise seats: seven_day is null, the only weekly limit is scoped (#476).
    usage = oauth.build_usage_result({
        "five_hour": {"utilization": 39.0},
        "seven_day": None,
        "limits": [{
            "kind": "weekly_scoped", "group": "weekly", "percent": 4,
            "scope": {"model": {"display_name": "Fable"}},
        }],
    })
    both = menubar.MenuBarSettings(show_account_name=True, title_pct="both")
    assert menubar.format_title("office@x.com", usage, both) == "⇄ office · 39% · Fable 4%"
    weekly = menubar.MenuBarSettings(show_account_name=False, title_pct="7d")
    assert menubar.format_title("office@x.com", usage, weekly) == "⇄ Fable 4%"


def test_format_title_scoped_stand_in_picks_the_fullest_window_still_running():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="7d")
    usage = {"scoped": [
        {"name": "Fable", "pct": 100.0, "resets_at": _iso(-86400)},
        {"name": "Opus", "pct": 30.0, "resets_at": _iso(86400)},
        {"name": "Sonnet", "pct": 12.0, "resets_at": _iso(86400)},
    ]}
    assert menubar.format_title("a@x.com", usage, s, _NOW) == "⇄ Opus 30%"


def test_format_title_scoped_stand_in_not_used_when_seven_day_exists_or_scoped_shown():
    usage = {**_USAGE, "scoped": [{"name": "Fable", "pct": 55.0}]}
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="7d")
    assert menubar.format_title("a@x.com", usage, s) == "⇄ 18%"
    no_weekly = {"five_hour": {"pct": 9.0}, "scoped": [{"name": "Fable", "pct": 55.0}]}
    shown = menubar.MenuBarSettings(show_account_name=False, title_pct="both", title_scoped=True)
    assert menubar.format_title("a@x.com", no_weekly, shown) == "⇄ 9% · Fable 55%"


# --- run() app glue ------------------------------------------------------------

def test_run_without_rumps_raises_clean_error(monkeypatch):
    """A missing menubar extra surfaces as ClaudeSwitchError, not a traceback.

    The module is import-safe without rumps, so the CLI's ImportError guard
    around ``from claude_swap.menubar import run`` can never fire — the import
    failure happens inside ``run()``. Blocking the import (a ``None`` entry in
    ``sys.modules`` makes ``import rumps`` raise) checks that ``run()`` turns
    it into the error type the CLI renders with the install hint.
    """
    monkeypatch.setitem(sys.modules, "rumps", None)
    with pytest.raises(ClaudeSwitchError, match=r"claude-swap\[menubar\]"):
        menubar.run(switcher=None)


# --- the Re-login submenu's rows ---------------------------------------------------

_NOW = 1_000_000.0
_HOUR, _DAY = 3600.0, 86400.0


def _login_row(num, left=None, alias=None, email=None, sentinel=None, kind="oauth", active=False, org=""):
    """A slot as the store reports it, its sign-in ending ``left`` seconds from now."""
    acct = _FakeAcct(
        num, email or f"user{num}@example.com", active, _FakeEntry(sentinel=sentinel), alias=alias,
        login_expires_at=None if left is None else _NOW + left,
    )
    acct.kind = kind
    acct.org_uuid = org
    return acct


def _relogin_rows(*accts, names_only=True):
    return menubar.relogin_rows(menubar._adapt_snapshot(_FakeSnap(accts)), names_only=names_only, now=_NOW)


def test_relogin_rows_name_the_account_as_the_rows_and_panels_do():
    accts = [
        _login_row("1", 30 * _DAY, alias="Mon", email="mon@example.com"),
        _login_row("2", 31 * _DAY, email="tue@example.com"),
    ]
    assert [r.account for r in _relogin_rows(*accts, names_only=True)] == ["1  Mon", "2  tue@example.com"]
    assert [r.account for r in _relogin_rows(*accts, names_only=False)] == [
        "1  Mon  (mon@example.com)", "2  tue@example.com",
    ]
    # What a click needs to know the account again, whatever the row shows.
    assert [(r.num, r.email) for r in _relogin_rows(*accts)] == [
        ("1", "mon@example.com"), ("2", "tue@example.com"),
    ]


def test_relogin_rows_carry_each_accounts_own_organization():
    # Two slots can share an address: the organization tells them apart. The
    # rows are in another order than the slots, so each must keep its own.
    rows = _relogin_rows(
        _login_row("1", 30 * _DAY, email="shared@example.com", org="org-a"),
        _login_row("2", 6 * _DAY, email="shared@example.com", org="org-b"),
        _login_row("3", 20 * _DAY, email="solo@example.com"),
    )
    assert [(r.num, r.email, r.org) for r in rows] == [
        ("2", "shared@example.com", "org-b"),
        ("3", "solo@example.com", ""),
        ("1", "shared@example.com", "org-a"),
    ]


def test_a_relogin_row_says_when_its_organization_is_not_known():
    # Not known (None) is not the same as an account with no organization ("").
    snap = menubar._adapt_snapshot(_FakeSnap([_login_row("1", org="org-a")]))
    del snap["orgs"]
    (row,) = menubar.relogin_rows(snap, names_only=True, now=_NOW)
    assert row.org is None


@pytest.mark.parametrize("left, sentinel, shown, due, note", [
    (6 * _DAY + 14 * _HOUR, None, "6d 14h", True, "re-login in 6d 14h"),
    (20 * _DAY + 15 * _HOUR, None, "20d 15h", False, "re-login in 20d 15h"),
    (5 * _HOUR + 12 * 60, None, "5h 12m", True, "re-login in 5h 12m"),
    (45 * 60, None, "45m", True, "re-login in 45m"),
    (7 * _DAY - 1, None, "6d 23h", True, "re-login in 6d 23h"),
    (7 * _DAY, None, "7d 0h", True, "re-login in 7d 0h"),      # the last moment counted as due
    (7 * _DAY + 1, None, "7d 0h", False, "re-login in 7d 0h"),  # and the first that is not
    (0.0, None, "needed", True, "re-login needed"),
    (-60.0, None, "needed", True, "re-login needed"),
    (20 * _DAY, "re-login needed", "needed", True, "re-login needed"),  # dead, whatever its time says
    (None, "re-login needed", "needed", True, "re-login needed"),
    (None, "no credentials", "needed", True, "re-login needed"),        # dead too: a blanked login
    (None, None, "", False, None),
    (None, "token expired", "", False, None),                           # not dead: it renews by itself
])
def test_relogin_row_time_state_and_spoken_text(left, sentinel, shown, due, note):
    (row,) = _relogin_rows(_login_row("4", left, alias="Fri", sentinel=sentinel))
    assert (row.time, row.due, row.divider_before) == (shown, due, False)
    assert row.spoken == ("4  Fri" if note is None else f"4  Fri, {note}")


@pytest.mark.parametrize("left", [
    6 * _DAY, 7 * _DAY - 1, 7 * _DAY, 45 * 60, 0.0, -60.0, 7 * _DAY + 1, 20 * _DAY,
])
def test_a_relogin_row_is_due_exactly_when_the_panels_note_says_so(left):
    # The divider and the note under an account carry one fact.
    (row,) = _relogin_rows(_login_row("1", left))
    note = oauth.format_login_expiry(_NOW + left, False, _NOW)
    assert row.due == (note is not None)
    if note is not None:
        assert row.spoken.endswith(f", {note}")


def test_relogin_rows_leave_out_what_cannot_be_signed_in_again():
    # The two kinds ``cswap login`` refuses.
    rows = _relogin_rows(
        _login_row("1", 3 * _DAY),
        _login_row("2", kind="api_key", sentinel=USAGE_API_KEY),
        _login_row("3", kind="api_key", sentinel="no credentials"),  # its key is gone: still no sign-in
        _login_row("4", 3 * _DAY, email="setup-token-4@token.local"),
        _login_row("5", email="setup@example.com"),  # added from a token, with an account of its own
    )
    assert [r.num for r in rows] == ["1", "5"]


def test_a_paused_account_keeps_its_relogin_row():
    # Paused is out of the rotation, not signed out: its sign-in ends as any other's.
    paused = _login_row("2", 3 * _DAY, alias="Tue")
    paused.disabled = True
    rows = _relogin_rows(_login_row("1", 20 * _DAY), paused)
    assert [(r.account, r.time, r.due) for r in rows] == [
        ("2  Tue", "3d 0h", True), ("1  user1@example.com", "20d 0h", False),
    ]


_NOT_SLOT_NUMBERS = [
    "work", "", "-2", "2.0", " 2", "2\n",
    "\u0662", "\u00b2",  # digits, not ASCII
    "02", "010", "0", "00",  # the tool numbers its slots from 1 and writes no leading zero
]


@pytest.mark.parametrize("num", _NOT_SLOT_NUMBERS)
def test_relogin_rows_leave_out_a_slot_number_the_tool_does_not_write(num):
    # A roster edited by hand: ``cswap login work`` would look for an alias.
    assert [r.num for r in _relogin_rows(_login_row(num, 3 * _DAY), _login_row("2", 4 * _DAY))] == ["2"]
    assert _relogin_rows(_login_row(num, sentinel="no credentials")) == []


def test_a_slot_number_with_a_leading_zero_does_not_disturb_the_order_of_the_rows():
    # The rows go by the length of the number, then by its text, which is the
    # order of numbers only without leading zeros: "02" would follow 9.
    rows = _relogin_rows(*(_login_row(n, 4 * _DAY) for n in ("10", "9", "02", "2")))
    assert [r.num for r in rows] == ["2", "9", "10"]


def test_a_relogin_rows_account_text_is_one_line():
    # The tool's own rename drops these; a roster edited by hand can hold
    # them, and the row's one tab is the one before its time.
    alias, email = "Mon\tday\r\n\x1b\u2028work", "fri\n@example.com"
    (row,) = _relogin_rows(_login_row("4", 20 * _DAY, alias=alias, email=email), names_only=False)
    assert row.account == "4  Mon day work  (fri @example.com)"
    assert row.spoken == "4  Mon day work  (fri @example.com), re-login in 20d 0h"
    assert row.email == email  # what the click compares with the store
    assert menubar.account_identity(email, alias) == f"{alias}  ({email})"  # the rest of the menu is as it was


def test_relogin_rows_of_no_account_are_none():
    assert _relogin_rows() == []
    assert _relogin_rows(_login_row("1", kind="api_key")) == []
    assert menubar.relogin_rows(menubar.EMPTY_SNAPSHOT, names_only=True, now=_NOW) == []


def test_relogin_rows_put_the_most_urgent_first():
    rows = _relogin_rows(
        _login_row("1"),                                   # no time known
        _login_row("2", 25 * _DAY),
        _login_row("3", 6 * _DAY),
        _login_row("4", -3 * _DAY),                        # passed
        _login_row("5", 20 * _DAY),
        _login_row("6", 2 * _HOUR),
        _login_row("7", sentinel="re-login needed"),       # dead
    )
    assert [r.num for r in rows] == ["4", "7", "6", "3", "5", "2", "1"]


def test_relogin_rows_that_are_equal_follow_the_slot_number():
    # A dead login and a passed time are equally urgent, however long ago; 10
    # comes after 9, as a number does.
    dead = [_login_row(n, sentinel="no credentials") for n in ("10", "2")] + [
        _login_row("9", -90 * _DAY), _login_row("1", -1.0),
    ]
    same = [_login_row(n, 20 * _DAY) for n in ("12", "8", "11")]
    unknown = [_login_row(n) for n in ("14", "7", "13")]
    rows = _relogin_rows(*unknown, *same, *dead)
    assert [r.num for r in rows] == ["1", "2", "9", "10", "8", "11", "12", "7", "13", "14"]


@pytest.mark.parametrize("lefts, divider_at", [
    ([2 * _DAY, 20 * _DAY, 21 * _DAY], "2"),
    ([2 * _DAY, 3 * _DAY, None], "3"),          # no time known is not due
    ([-1.0, 6 * _DAY, 7 * _DAY + 60], "3"),
    ([2 * _DAY, 3 * _DAY], None),               # every row is due
    ([20 * _DAY, 21 * _DAY, None], None),       # none is
    ([2 * _DAY], None),
    ([None], None),
])
def test_relogin_divider_only_between_two_groups_that_have_a_row(lefts, divider_at):
    rows = _relogin_rows(*(_login_row(str(i), left) for i, left in enumerate(lefts, 1)))
    assert [r.num for r in rows if r.divider_before] == ([] if divider_at is None else [divider_at])


# --- the rows while one account is being signed in ------------------------------------

def _roster():
    return [
        _login_row("1", 6 * _DAY, alias="Mon"),
        _login_row("2", 20 * _DAY, alias="Wed"),
        _login_row("3", 27 * _DAY, alias="Thu"),
        _login_row("4", sentinel="re-login needed", alias="Fri"),
        _login_row("5", alias="Sat"),
    ]


def _rows_while(signing_in, *accts, now=_NOW):
    """The rows of ``accts`` while the account of the row ``signing_in`` is signed in."""
    return menubar.relogin_rows(
        menubar._adapt_snapshot(_FakeSnap(accts)), names_only=True, now=now, signing_in=signing_in
    )


def _row_of(num, rows):
    (row,) = [r for r in rows if r.num == num]
    return row


@pytest.mark.parametrize("num", ["1", "2", "3", "4", "5"])
def test_the_running_row_keeps_its_place_and_says_so(num):
    # Whichever row was clicked: the due one, the dead one, one in the middle,
    # the last with no time at all.
    idle = _relogin_rows(*_roster())
    rows = _rows_while(_row_of(num, idle), *_roster())
    assert [r.num for r in rows] == ["4", "1", "2", "3", "5"] == [r.num for r in idle]
    assert [r.divider_before for r in rows] == [r.divider_before for r in idle]
    for row, was in zip(rows, idle):
        if row.num == num:
            assert row.time == "signing in\u2026"  # one character, as in "Open dashboard\u2026"
            assert row.spoken == f"{was.account}, signing in"
        else:
            assert (row.time, row.spoken) == (was.time, was.spoken)
        assert (row.account, row.email, row.org, row.due) == (was.account, was.email, was.org, was.due)


def test_every_row_is_off_while_one_runs_and_none_is_when_none_does():
    idle = _relogin_rows(*_roster())
    assert [r.off for r in idle] == [False] * 5
    assert [r.off for r in _rows_while(idle[0], *_roster())] == [True] * 5


def test_no_running_account_leaves_every_row_as_it_is():
    assert _rows_while(None, *_roster()) == _relogin_rows(*_roster())


@pytest.mark.parametrize("num", ["1", "4", "5"])
def test_the_running_row_stays_when_its_new_login_shows_before_the_helper_has_ended(num):
    # A helper stores the login first and ends some moments later. A refresh
    # in between reads the new time, which would send the row to another place.
    idle = _relogin_rows(*_roster())
    renewed = [_login_row(num, 25 * _DAY, alias=a.alias) if a.number == num else a for a in _roster()]
    assert [r.num for r in _relogin_rows(*renewed)] != [r.num for r in idle]  # premise
    rows = _rows_while(_row_of(num, idle), *renewed)
    assert [r.num for r in rows] == [r.num for r in idle]
    assert [r.divider_before for r in rows] == [r.divider_before for r in idle]
    assert _row_of(num, rows).time == "signing in\u2026"


def test_the_running_row_stays_when_its_old_login_runs_out_while_it_runs():
    # Account 2's sign-in is over at the click, and account 1's, second below
    # it, is over eleven seconds later: two that are over go by their number.
    accts = [_login_row("1", 10), _login_row("2", -1)]
    idle = _relogin_rows(*accts)
    assert [r.num for r in idle] == ["2", "1"]
    assert [r.num for r in menubar.relogin_rows(
        menubar._adapt_snapshot(_FakeSnap(accts)), names_only=True, now=_NOW + 11
    )] == ["1", "2"]  # premise
    rows = _rows_while(_row_of("1", idle), *accts, now=_NOW + 11)
    assert [(r.num, r.time) for r in rows] == [("2", "needed"), ("1", "signing in\u2026")]


@pytest.mark.parametrize("num, changed, order", [
    # Another program renews account 4, the first: the rows below it move up, the running one stays.
    ("1", {"4": _login_row("4", 24 * _DAY, alias="Fri")}, ["2", "1", "4", "3", "5"]),
    ("3", {"4": _login_row("4", 24 * _DAY, alias="Fri")}, ["1", "2", "4", "3", "5"]),
    # The login of account 3, below it, is dead now.
    ("2", {"3": _login_row("3", sentinel="re-login needed", alias="Thu")}, ["3", "4", "2", "1", "5"]),
    # An account more, and accounts less: with no such place left, the last one.
    ("2", {"6": _login_row("6", -5, alias="Sun")}, ["4", "6", "2", "1", "3", "5"]),
    ("3", {"4": None, "5": None}, ["1", "2", "3"]),
    ("5", {"1": None, "2": None, "3": None}, ["4", "5"]),
    ("4", {"1": None, "2": None, "3": None, "5": None}, ["4"]),
])
def test_the_running_row_keeps_its_index_when_the_other_rows_change(num, changed, order):
    idle = _relogin_rows(*_roster())
    assert [r.num for r in idle] == ["4", "1", "2", "3", "5"]  # premise
    after = {**{a.number: a for a in _roster()}, **changed}
    rows = _rows_while(_row_of(num, idle), *(a for a in after.values() if a is not None))
    assert [r.num for r in rows] == order
    assert [r.index for r in rows] == list(range(len(rows)))


def test_the_running_row_is_due_as_it_was_at_the_click_and_the_divider_goes_by_every_rows_own():
    accts = [_login_row("1", 7 * _DAY + 60), _login_row("2", 7 * _DAY + 120), _login_row("3", 20 * _DAY)]
    clicked = _relogin_rows(*accts)[0]
    assert (clicked.num, clicked.due) == ("1", False)  # premise
    rows = _rows_while(clicked, *accts, now=_NOW + 600)
    assert [(r.num, r.due, r.divider_before) for r in rows] == [
        ("1", False, False), ("2", True, False), ("3", False, True),
    ]
    # Its new login shows, and it is due as it was all the same.
    renewed = [_login_row("4", 25 * _DAY, alias="Fri") if a.number == "4" else a for a in _roster()]
    rows = _rows_while(_row_of("4", _relogin_rows(*_roster())), *renewed)
    assert [(r.num, r.due, r.divider_before) for r in rows] == [
        ("4", True, False), ("1", True, False), ("2", False, True), ("3", False, False), ("5", False, False),
    ]


def test_the_account_rows_have_one_divider_when_rows_on_both_sides_of_the_running_one_become_due():
    # Three sign-ins of one evening: they come within seven days one after the other.
    accts = [_login_row(n, 7 * _DAY + 60 * int(n)) for n in "123"] + [_login_row("4", 20 * _DAY)]
    idle = _relogin_rows(*accts)
    assert [(r.num, r.due, r.divider_before) for r in idle] == [(n, False, False) for n in "1234"]  # premise
    rows = _rows_while(_row_of("2", idle), *accts, now=_NOW + 600)
    assert [(r.num, r.due, r.divider_before) for r in rows] == [
        ("1", True, False), ("2", False, True), ("3", True, False), ("4", False, False),
    ]
    # With no sign-in running the same rows are in their own order, and have theirs where it always was.
    assert [(r.num, r.due, r.divider_before) for r in _rows_while(None, *accts, now=_NOW + 600)] == [
        ("1", True, False), ("2", True, False), ("3", True, False), ("4", False, True),
    ]


@pytest.mark.parametrize("holder", [
    _login_row("1", 6 * _DAY, email="other@example.com", org="org-a"),
    _login_row("1", 6 * _DAY, email="mon@example.com", org="org-b"),  # its address in another organization
    _login_row("2", 6 * _DAY, email="mon@example.com", org="org-a"),  # it moved to another slot
])
def test_a_slot_that_changed_hands_does_not_say_it_is_being_signed_in(holder):
    (clicked,) = _relogin_rows(_login_row("1", 6 * _DAY, email="mon@example.com", org="org-a"))
    (row,) = _rows_while(clicked, holder)
    assert (row.time, row.off) == ("6d 0h", True)  # but no second run can start


def test_the_running_account_is_known_by_its_address_when_its_organization_was_not():
    # As the click's own check of the roster has it (``_holds_identity``).
    snap = menubar._adapt_snapshot(_FakeSnap([_login_row("1", 6 * _DAY)]))
    del snap["orgs"]
    (clicked,) = menubar.relogin_rows(snap, names_only=True, now=_NOW)
    assert clicked.org is None  # premise
    (row,) = _rows_while(clicked, _login_row("1", 6 * _DAY, org="org-a"))
    assert row.time == "signing in\u2026"


def test_the_row_that_ends_a_sign_in_has_its_title():
    assert menubar.RELOGIN_STOP == "Stop signing in"


def test_adapt_snapshot_names_the_api_key_slots():
    snap = menubar._adapt_snapshot(_FakeSnap([
        _login_row("1"), _login_row("2", kind="api_key"), _FakeAcct("3", "c@example.com", False, _FakeEntry()),
    ]))
    assert snap["api_keys"] == {"2"}


# --- open dashboard -------------------------------------------------------------

def _no_which(_name):
    return None


def test_dashboard_executable_uses_launching_cswap(tmp_path: Path):
    exe = tmp_path / "venv" / "bin" / "cswap"
    cmd = menubar.dashboard_executable(
        argv0=str(exe), which=lambda _n: "/elsewhere/cswap", python="/py"
    )
    assert cmd == [str(exe), "watch"]


def test_dashboard_executable_accepts_claude_swap_name(tmp_path: Path):
    exe = tmp_path / "bin" / "claude-swap"
    cmd = menubar.dashboard_executable(argv0=str(exe), which=_no_which, python="/py")
    assert cmd == [str(exe), "watch"]


def test_dashboard_executable_makes_relative_argv0_absolute(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cmd = menubar.dashboard_executable(argv0="bin/cswap", which=_no_which, python="/py")
    assert cmd == [str(tmp_path / "bin" / "cswap"), "watch"]


def test_dashboard_executable_module_launch_beats_competing_path_install(tmp_path: Path):
    # `/venv-A/bin/python -m claude_swap menubar` with venv B's cswap on PATH:
    # the dashboard must stay on install A, so PATH is never consulted.
    main_py = tmp_path / "venv-A" / "lib" / "site-packages" / "claude_swap" / "__main__.py"
    seen = []

    def which(name):
        seen.append(name)
        return "/venv-B/bin/cswap"

    cmd = menubar.dashboard_executable(
        argv0=str(main_py), which=which, python="/venv-A/bin/python"
    )
    assert cmd == ["/venv-A/bin/python", "-P", "-m", "claude_swap", "watch"]
    assert seen == []


def test_dashboard_executable_other_packages_main_uses_path():
    # Only this package's __main__.py is a module launch of cswap; another
    # tool's __main__.py (e.g. a test runner) falls through to PATH.
    seen = []

    def which(name):
        seen.append(name)
        return "/opt/bin/cswap" if name == "cswap" else None

    cmd = menubar.dashboard_executable(
        argv0="/usr/lib/python3/site-packages/pytest/__main__.py", which=which, python="/py"
    )
    assert cmd == [os.path.abspath("/opt/bin/cswap"), "watch"]
    assert seen == ["cswap"]


def test_dashboard_executable_path_lookup_is_made_absolute(tmp_path: Path, monkeypatch):
    # PATH=.venv/bin:... makes which() return a relative path, which breaks
    # once Terminal starts the command in $HOME.
    monkeypatch.chdir(tmp_path)
    cmd = menubar.dashboard_executable(
        argv0="/x/python", which=lambda n: ".venv/bin/cswap" if n == "cswap" else None, python="/py"
    )
    assert cmd == [str(tmp_path / ".venv" / "bin" / "cswap"), "watch"]


def test_dashboard_executable_bare_argv0_lookup_is_made_absolute(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cmd = menubar.dashboard_executable(
        argv0="cswap", which=lambda n: "bin/cswap" if n == "cswap" else None, python="/py"
    )
    assert cmd == [str(tmp_path / "bin" / "cswap"), "watch"]


def test_dashboard_executable_tries_claude_swap_after_cswap():
    def which(name):
        return "/opt/bin/claude-swap" if name == "claude-swap" else None

    cmd = menubar.dashboard_executable(argv0="/x/python", which=which, python="/py")
    assert cmd == [os.path.abspath("/opt/bin/claude-swap"), "watch"]


def test_both_module_forms_start_python_with_safe_path():
    # The dashboard child runs as every Python child of the tool does since
    # upstream 1.7.0 (launch_agent.resolve_program): -P right after the
    # interpreter, so the working folder Terminal starts in is not on sys.path.
    module_launch = menubar.dashboard_executable(
        argv0="/venv/lib/python3.14/site-packages/claude_swap/__main__.py",
        which=_no_which, python="/venv/bin/python",
    )
    fallback = menubar.dashboard_executable(argv0="/x/python", which=_no_which, python="/v/bin/python")
    for cmd, python in ((module_launch, "/venv/bin/python"), (fallback, "/v/bin/python")):
        assert cmd == [python, "-P", "-m", "claude_swap", "watch"]


def test_dashboard_executable_falls_back_to_python_module():
    cmd = menubar.dashboard_executable(argv0="/x/python", which=_no_which, python="/v/bin/python")
    assert cmd == ["/v/bin/python", "-P", "-m", "claude_swap", "watch"]


def test_dashboard_executable_defaults_to_sys_argv0(monkeypatch, tmp_path: Path):
    exe = tmp_path / "cswap"
    monkeypatch.setattr(sys, "argv", [str(exe)])
    assert menubar.dashboard_executable(which=_no_which, python="/py") == [str(exe), "watch"]


class _Proc:
    def __init__(self, returncode, stderr=""):
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = ""


_ENV_NONE = {"CLAUDE_CONFIG_DIR": None, "CLAUDE_SECURESTORAGE_CONFIG_DIR": None,
             "XDG_DATA_HOME": None, "PYTHONPATH": None}


def _open(script_dir: Path, run, create=None, cwd="/w", env=None):
    kwargs = {} if create is None else {"create": create}
    return menubar.open_dashboard_terminal(
        ["/bin/cswap", "watch"], script_dir, cwd=cwd,
        env=_ENV_NONE if env is None else env, run=run, **kwargs,
    )


def test_open_dashboard_terminal_writes_script_then_opens_it_in_terminal(tmp_path: Path):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return _Proc(0)

    ok, _msg = _open(tmp_path, run)
    assert ok is True
    argv, kwargs = calls[0]
    # By bundle id, so a renamed Terminal.app still resolves.
    assert argv[:3] == ["open", "-b", "com.apple.Terminal"]
    script = Path(argv[3])
    assert script.parent == tmp_path
    assert script.name.startswith("open-dashboard.") and script.name.endswith(".command")
    assert script.read_text() == menubar.dashboard_script(["/bin/cswap", "watch"], env=_ENV_NONE, cwd="/w")
    assert kwargs.get("check") is False
    assert kwargs.get("timeout") == 30


def test_open_dashboard_terminal_uses_a_fresh_file_per_launch(tmp_path: Path):
    # Two menu bars (different profiles, same backup dir) must never share a
    # script: B's write could otherwise replace A's before Terminal reads it.
    opened = []
    run = lambda argv, **kw: opened.append(Path(argv[3])) or _Proc(0)  # noqa: E731
    env_a = dict(_ENV_NONE, CLAUDE_CONFIG_DIR="/profile/a")
    env_b = dict(_ENV_NONE, CLAUDE_CONFIG_DIR="/profile/b")
    assert _open(tmp_path, run, cwd="/cwd/a", env=env_a)[0]
    assert _open(tmp_path, run, cwd="/cwd/b", env=env_b)[0]
    a, b = opened
    assert a != b
    assert a.read_text() == menubar.dashboard_script(["/bin/cswap", "watch"], env=env_a, cwd="/cwd/a")
    assert b.read_text() == menubar.dashboard_script(["/bin/cswap", "watch"], env=env_b, cwd="/cwd/b")


def _no_files(directory: Path) -> bool:
    return list(directory.iterdir()) == []


def test_open_dashboard_terminal_missing_terminal_reports_open_error(tmp_path: Path):
    def run(argv, **kwargs):
        return _Proc(1, stderr="Unable to find application with bundle identifier com.apple.Terminal\n")

    ok, msg = _open(tmp_path, run)
    assert ok is False
    assert "Unable to find application" in msg
    assert _no_files(tmp_path)  # nobody will ever run that script


def test_open_dashboard_terminal_nonzero_exit_without_stderr(tmp_path: Path):
    ok, msg = _open(tmp_path, lambda argv, **kw: _Proc(1))
    assert ok is False
    assert msg
    assert _no_files(tmp_path)


def test_open_dashboard_terminal_missing_open_command(tmp_path: Path):
    def run(argv, **kwargs):
        raise FileNotFoundError(2, "No such file or directory", "open")

    ok, msg = _open(tmp_path, run)
    assert ok is False
    assert "open" in msg
    assert _no_files(tmp_path)


def test_open_dashboard_terminal_timeout(tmp_path: Path):
    def run(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs.get("timeout") or 0)

    ok, msg = _open(tmp_path, run)
    assert ok is False
    assert msg
    assert _no_files(tmp_path)


def test_open_dashboard_terminal_create_failure_never_runs_open(tmp_path: Path):
    ran = []

    def create(_directory, _text):
        raise PermissionError(13, "Permission denied")

    ok, msg = _open(tmp_path, lambda argv, **kw: ran.append(argv) or _Proc(0), create=create)
    assert ok is False
    assert "Permission denied" in msg
    assert ran == []


def test_open_dashboard_terminal_missing_backup_dir_fails_cleanly(tmp_path: Path):
    ran = []
    ok, msg = _open(tmp_path / "gone", lambda argv, **kw: ran.append(argv) or _Proc(0))
    assert ok is False
    assert "launcher script" in msg
    assert ran == []


def test_dashboard_executable_resolves_bare_argv0_on_path():
    # A bare name has no directory to anchor it; abspath would invent one
    # under the cwd, so it must be looked up on PATH instead.
    cmd = menubar.dashboard_executable(
        argv0="cswap", which=lambda n: "/opt/bin/cswap" if n == "cswap" else None, python="/py"
    )
    assert cmd == [os.path.abspath("/opt/bin/cswap"), "watch"]


# --- dashboard environment ------------------------------------------------------

_KEYS = ("CLAUDE_CONFIG_DIR", "CLAUDE_SECURESTORAGE_CONFIG_DIR", "XDG_DATA_HOME", "PYTHONPATH", "HOME")


def test_dashboard_env_keys_are_exactly_the_profile_and_import_keys():
    assert menubar.DASHBOARD_ENV_KEYS == _KEYS


def test_dashboard_env_marks_every_key_set_or_unset():
    environ = {
        "CLAUDE_CONFIG_DIR": "/profiles/work",
        "PATH": "/usr/bin",
        "HOME": "/Users/x",
        "TERM": "xterm-256color",
    }
    assert menubar.dashboard_env(environ) == {
        "CLAUDE_CONFIG_DIR": "/profiles/work",
        "CLAUDE_SECURESTORAGE_CONFIG_DIR": None,
        "XDG_DATA_HOME": None,
        "PYTHONPATH": None,
        "HOME": "/Users/x",
    }


def test_dashboard_env_forwards_home():
    # The account store (~/.claude-swap-backup) and the default profile both
    # resolve through HOME, so the dashboard must use the menu bar's.
    assert menubar.dashboard_env({"HOME": "/Users/menu"})["HOME"] == "/Users/menu"
    assert menubar.dashboard_env({})["HOME"] is None


def test_dashboard_env_keeps_empty_value_as_set():
    # An empty CLAUDE_SECURESTORAGE_CONFIG_DIR selects the default keychain
    # service, which differs from it being unset.
    env = menubar.dashboard_env({"CLAUDE_SECURESTORAGE_CONFIG_DIR": ""})
    assert env["CLAUDE_SECURESTORAGE_CONFIG_DIR"] == ""


def test_dashboard_env_forwards_pythonpath():
    env = menubar.dashboard_env({"PYTHONPATH": "src"})
    assert env["PYTHONPATH"] == "src"


def test_dashboard_env_defaults_to_process_environment(monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/from/process")
    for key in _KEYS[1:]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HOME", "/from/process/home")
    assert menubar.dashboard_env() == {
        "CLAUDE_CONFIG_DIR": "/from/process",
        "CLAUDE_SECURESTORAGE_CONFIG_DIR": None,
        "XDG_DATA_HOME": None,
        "PYTHONPATH": None,
        "HOME": "/from/process/home",
    }


def _exec_argv(script: str) -> list[str]:
    # The command line between "then" and the status capture; quoted values
    # may themselves contain newlines, so this is not a line-based split.
    body = script.split("; then\n    ", 1)[1].split("\n    dashboard_status=$?", 1)[0]
    return shlex.split(body)


def test_dashboard_cwd_returns_current_directory():
    assert menubar.dashboard_cwd(getcwd=lambda: "/work dir") == "/work dir"


def test_dashboard_cwd_failure_returns_none():
    def gone():
        raise FileNotFoundError(2, "No such file or directory")

    assert menubar.dashboard_cwd(getcwd=gone) is None


def test_dashboard_script_exact_text_for_awkward_cwd():
    cwd = "/Users/o'brien/My \"50%\" dir\nété"
    script = menubar.dashboard_script(["/bin/cswap", "watch"], env=_ENV_NONE, cwd=cwd)
    quoted_cwd = "'/Users/o'\"'\"'brien/My \"50%\" dir\nété'"
    assert script == (
        "#!/bin/sh\n"
        'rm -f -- "$0"\n'
        f"if cd {quoted_cwd}; then\n"
        "    /usr/bin/env -u CLAUDE_CONFIG_DIR -u CLAUDE_SECURESTORAGE_CONFIG_DIR"
        " -u XDG_DATA_HOME -u PYTHONPATH /bin/cswap watch\n"
        "    dashboard_status=$?\n"
        '    if [ "$dashboard_status" -ne 0 ]; then\n'
        "        printf '%s\\n' \"cswap: the dashboard exited with status $dashboard_status."
        " Run: cswap watch\" >&2\n"
        "        printf '%s\\n' 'Press Return to close this window.' >&2\n"
        "        read -r _ || :\n"
        "    fi\n"
        "else\n"
        "    printf '%s\\n' 'cswap: cannot open the dashboard from "
        "/Users/o'\"'\"'brien/My \"50%\" dir\nété "
        "(Terminal may not have access to it). Run: cswap watch' >&2\n"
        "    printf '%s\\n' 'Press Return to close this window.' >&2\n"
        "    read -r _ || :\n"
        "fi\n"
    )


def test_dashboard_script_has_no_exit_or_exec():
    # Nothing may end the window early, and the script must outlive the
    # dashboard so it can report a failed start.
    words = menubar.dashboard_script(["/bin/cswap", "watch"], env=_ENV_NONE, cwd="/w").split()
    assert "exit" not in words
    assert "exec" not in words


def test_dashboard_script_unsets_missing_keys_and_sets_present_ones():
    env = {"CLAUDE_CONFIG_DIR": "/p", "CLAUDE_SECURESTORAGE_CONFIG_DIR": None,
           "XDG_DATA_HOME": "", "PYTHONPATH": None}
    argv = _exec_argv(menubar.dashboard_script(["/bin/cswap", "watch"], env=env, cwd="/w"))
    assert argv == [
        "/usr/bin/env",
        "-u", "CLAUDE_SECURESTORAGE_CONFIG_DIR",
        "-u", "PYTHONPATH",
        "CLAUDE_CONFIG_DIR=/p",
        "XDG_DATA_HOME=",
        "/bin/cswap", "watch",
    ]


def test_dashboard_script_routes_exe_with_equals_sign_through_sh():
    # env takes its first NAME=value operand as an assignment, so a program
    # path containing "=" must not be env's utility operand.
    argv = _exec_argv(menubar.dashboard_script(["/opt/a=b/cswap", "watch"], env=_ENV_NONE, cwd="/w"))
    assert argv[-5:] == ["/bin/sh", "-c", 'exec "$0" "$@"', "/opt/a=b/cswap", "watch"]


@pytest.mark.parametrize(
    "value, path",
    [
        ('/p "q" \\x', '/Users/a b/"q"/cswap'),
        ("/it's 100%", "/Users/o'brien/cswap"),
        ("/line1\nline2", "/tmp/new\nline/cswap"),
        ("/Profils/été 日本", "/Users/üñî/\U0001f600/cswap"),
        ("", "/bin/cswap"),
    ],
)
def test_dashboard_script_quotes_values_and_paths(value, path):
    env = dict(_ENV_NONE, CLAUDE_CONFIG_DIR=value)
    argv = _exec_argv(menubar.dashboard_script([path, "watch"], env=env, cwd="/w"))
    assert argv == [
        "/usr/bin/env",
        "-u", "CLAUDE_SECURESTORAGE_CONFIG_DIR", "-u", "XDG_DATA_HOME", "-u", "PYTHONPATH",
        f"CLAUDE_CONFIG_DIR={value}", path, "watch",
    ]


def test_create_dashboard_script_is_owner_only_executable(tmp_path: Path):
    path = menubar.create_dashboard_script(tmp_path, "#!/bin/sh\necho hi\n")
    assert path.parent == tmp_path
    assert path.name.startswith("open-dashboard.") and path.name.endswith(".command")
    assert path.read_text() == "#!/bin/sh\necho hi\n"
    if os.name == "posix":  # Windows has no owner, group and other bits to set
        assert stat.S_IMODE(path.stat().st_mode) == 0o700


def test_create_dashboard_script_never_reuses_a_name(tmp_path: Path):
    paths = {menubar.create_dashboard_script(tmp_path, f"{i}\n") for i in range(20)}
    assert len(paths) == 20
    assert all(p.read_text() == f"{i}\n" for i, p in enumerate(sorted(paths, key=lambda p: int(p.read_text()))))


def test_create_dashboard_script_write_failure_leaves_no_file(tmp_path: Path, monkeypatch):
    real_fdopen = os.fdopen

    class _Broken:
        def __init__(self, f):
            self._f = f

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._f.close()
            return False

        def write(self, _text):
            raise OSError(5, "Input/output error")

    monkeypatch.setattr(menubar.os, "fdopen", lambda fd, *a, **k: _Broken(real_fdopen(fd, *a, **k)))
    with pytest.raises(OSError):
        menubar.create_dashboard_script(tmp_path, "x\n")
    assert _no_files(tmp_path)


def test_create_dashboard_script_chmod_failure_leaves_no_file(tmp_path: Path, monkeypatch):
    def broken_chmod(*_a, **_k):
        raise OSError(1, "Operation not permitted")

    monkeypatch.setattr(menubar.os, "chmod", broken_chmod)
    with pytest.raises(OSError):
        menubar.create_dashboard_script(tmp_path, "x\n")
    assert _no_files(tmp_path)


def test_create_dashboard_script_missing_directory_raises(tmp_path: Path):
    with pytest.raises(OSError):
        menubar.create_dashboard_script(tmp_path / "gone", "x\n")


def _fake_exe(directory: Path, exit_code: int = 0) -> Path:
    directory.mkdir(parents=True)
    exe = directory / "cswap"
    exe.write_text(
        "#!/bin/sh\n"
        'printf "cwd=%s\\n" "$(pwd -P)"\n'
        'printf "args=%s\\n" "$*"\n'
        "env\n"
        f"exit {exit_code}\n"
    )
    exe.chmod(0o755)
    return exe


def _shell(shell: str) -> str:
    if sys.platform == "win32":
        pytest.skip("POSIX shells and /usr/bin/env")
    path = shutil.which(shell)
    if path is None:
        pytest.skip(f"{shell} not installed")
    return path


# The environment Terminal's shell would have: its own HOME, and rc files that
# export a different profile and a secure-storage override the menu bar never
# had.
def _rc_environment(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "CLAUDE_CONFIG_DIR": "/rc/profile",
        "CLAUDE_SECURESTORAGE_CONFIG_DIR": "/rc/secure",
        "PYTHONPATH": "/rc/pythonpath",
    }


_MENU_HOME = "/Users/menu bar's home"
_MENU_ENV = {"CLAUDE_CONFIG_DIR": "profiles/work", "CLAUDE_SECURESTORAGE_CONFIG_DIR": None,
             "XDG_DATA_HOME": "", "PYTHONPATH": "src", "HOME": _MENU_HOME}
_AWKWARD_CWD = "menu bar's \"50%\" cwd é"


def _create_script(tmp_path: Path, exe: Path, cwd: Path, env=None) -> Path:
    backup = tmp_path / "backup dir"
    backup.mkdir(exist_ok=True)
    return menubar.create_dashboard_script(
        backup,
        menubar.dashboard_script([str(exe), "watch"], env=_MENU_ENV if env is None else env, cwd=str(cwd)),
    )


def _run_script(shell_path, script, tmp_path, stdin=subprocess.DEVNULL):
    return subprocess.run(
        [shell_path, str(script)], env=_rc_environment(tmp_path), cwd=str(tmp_path),
        stdin=stdin, capture_output=True, text=True, check=False,
    )


@pytest.mark.parametrize("shell", ["sh", "bash", "zsh", "dash"])
@pytest.mark.parametrize("exe_dir", ["bin dir", "a=b dir"])
def test_dashboard_script_file_runs_with_menu_bar_profile_and_cwd(tmp_path: Path, shell, exe_dir):
    shell_path = _shell(shell)
    exe = _fake_exe(tmp_path / exe_dir)
    cwd = tmp_path / _AWKWARD_CWD
    cwd.mkdir()
    script = _create_script(tmp_path, exe, cwd)
    proc = _run_script(shell_path, script, tmp_path)
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert f"cwd={os.path.realpath(cwd)}" in lines
    assert "args=watch" in lines
    assert "CLAUDE_CONFIG_DIR=profiles/work" in lines
    assert "XDG_DATA_HOME=" in lines
    assert "PYTHONPATH=src" in lines
    assert not any(l.startswith("CLAUDE_SECURESTORAGE_CONFIG_DIR=") for l in lines)
    assert f"HOME={_MENU_HOME}" in lines  # the menu bar's HOME, not Terminal's
    assert "HOME=" + str(tmp_path) not in lines
    assert "PATH=" + _rc_environment(tmp_path)["PATH"] in lines  # the rest passes through
    assert proc.stderr == ""  # a clean exit reports nothing
    assert not script.exists()  # the script removed itself


@pytest.mark.parametrize("shell", ["sh", "bash", "zsh", "dash"])
def test_dashboard_script_file_removes_home_the_menu_bar_lacked(tmp_path: Path, shell):
    shell_path = _shell(shell)
    exe = _fake_exe(tmp_path / "bin dir")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    script = _create_script(tmp_path, exe, cwd, env=dict(_MENU_ENV, HOME=None))
    proc = _run_script(shell_path, script, tmp_path)
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert "args=watch" in lines
    assert not any(l.startswith("HOME=") for l in lines)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shebang")
def test_dashboard_script_file_runs_directly_by_its_shebang(tmp_path: Path):
    # Terminal executes the file itself, so the shebang and mode must work.
    exe = _fake_exe(tmp_path / "bin dir")
    cwd = tmp_path / _AWKWARD_CWD
    cwd.mkdir()
    script = _create_script(tmp_path, exe, cwd)
    proc = subprocess.run(
        [str(script)], env=_rc_environment(tmp_path), cwd=str(tmp_path),
        stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "args=watch" in proc.stdout.splitlines()
    assert not script.exists()


@pytest.mark.parametrize("shell", ["sh", "bash", "zsh", "dash"])
@pytest.mark.parametrize("failure", ["missing", "no access"])
def test_dashboard_script_file_reports_unenterable_cwd(tmp_path: Path, shell, failure):
    shell_path = _shell(shell)
    if failure == "no access" and hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root enters any directory")
    exe = _fake_exe(tmp_path / "bin dir")
    cwd = tmp_path / _AWKWARD_CWD
    script = _create_script(tmp_path, exe, cwd)
    try:
        if failure == "no access":
            cwd.mkdir()
            cwd.chmod(0)  # inside the try, so the finally always restores it
        proc = _run_script(shell_path, script, tmp_path)
    finally:
        if cwd.exists():
            cwd.chmod(0o755)
    assert f"cswap: cannot open the dashboard from {cwd}" in proc.stderr
    assert "Run: cswap watch" in proc.stderr
    assert "Press Return to close this window." in proc.stderr
    assert "args=" not in proc.stdout  # the dashboard never started
    assert not script.exists()


@pytest.mark.parametrize("shell", ["sh", "bash", "zsh", "dash"])
@pytest.mark.parametrize("case", ["exits 3", "missing exe", "not executable"])
def test_dashboard_script_file_reports_failed_dashboard(tmp_path: Path, shell, case):
    shell_path = _shell(shell)
    if case == "exits 3":
        exe, expected = _fake_exe(tmp_path / "bin dir", exit_code=3), 3
    elif case == "missing exe":
        exe, expected = tmp_path / "gone" / "cswap", 127
    else:
        exe = _fake_exe(tmp_path / "bin dir")
        exe.chmod(0o644)
        expected = 126
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    script = _create_script(tmp_path, exe, cwd)
    proc = _run_script(shell_path, script, tmp_path)
    assert f"cswap: the dashboard exited with status {expected}. Run: cswap watch" in proc.stderr
    assert "Press Return to close this window." in proc.stderr
    assert not script.exists()


def _pauses(tmp_path: Path, script: Path) -> tuple[bool, str]:
    """Whether the script stops for Return, and its stderr once answered.

    No clock decides it: stderr is read to the end, and the script counts as
    waiting when it prints the prompt and then blocks on its read, which
    this answers. A script that exits cleanly just closes stderr. The
    watchdog only bounds a hang (a read with no prompt), and a hang fails.
    """
    proc = subprocess.Popen(
        ["/bin/sh", str(script)], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE, text=True, env=_rc_environment(tmp_path),
    )
    watchdog = threading.Timer(10, proc.kill)
    watchdog.start()
    waited, err = False, []
    try:
        for line in proc.stderr:
            err.append(line)
            if "Press Return to close this window." in line:
                waited = True
                proc.stdin.write("\n")
                proc.stdin.close()
        proc.wait(timeout=10)
    finally:
        watchdog.cancel()
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode >= 0, "the script hung and was killed"
    return waited, "".join(err)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shells")
def test_dashboard_script_waits_for_return_after_unenterable_cwd(tmp_path: Path):
    # Terminal runs "<file> ; exit;", and a profile may close the window when
    # the shell exits, so the message must stay up until the user answers.
    script = _create_script(tmp_path, _fake_exe(tmp_path / "bin dir"), tmp_path / "missing")
    waited, err = _pauses(tmp_path, script)
    assert waited
    assert "Press Return to close this window." in err


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shells")
@pytest.mark.parametrize("exit_code", [3, 127])
def test_dashboard_script_waits_for_return_after_failed_dashboard(tmp_path: Path, exit_code):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    exe = _fake_exe(tmp_path / "bin dir", exit_code=3) if exit_code == 3 else tmp_path / "gone" / "cswap"
    waited, err = _pauses(tmp_path, _create_script(tmp_path, exe, cwd))
    assert waited
    assert f"exited with status {exit_code}" in err


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shells")
def test_dashboard_script_does_not_wait_after_clean_exit(tmp_path: Path):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    waited, err = _pauses(tmp_path, _create_script(tmp_path, _fake_exe(tmp_path / "bin dir"), cwd))
    assert not waited
    assert err == ""


def test_launcher_default_open_uses_process_env_cwd_and_script_dir(monkeypatch, tmp_path: Path):
    seen = {}

    def fake_open(cmd, script_dir, cwd, env=None):
        seen.update(cmd=cmd, script_dir=script_dir, env=env, cwd=cwd)
        return True, "ok"

    monkeypatch.setattr(menubar, "open_dashboard_terminal", fake_open)
    monkeypatch.setattr(menubar, "dashboard_executable", lambda: ["/bin/cswap", "watch"])
    monkeypatch.setattr(menubar, "dashboard_env", lambda: {"CLAUDE_CONFIG_DIR": "/x"})
    monkeypatch.setattr(menubar, "dashboard_cwd", lambda: "/menu/cwd")
    launcher = menubar.DashboardLauncher(_Logger(), tmp_path, start_thread=lambda target: target())
    launcher.start()
    assert seen == {
        "cmd": ["/bin/cswap", "watch"],
        "script_dir": tmp_path,
        "env": {"CLAUDE_CONFIG_DIR": "/x"},
        "cwd": "/menu/cwd",
    }


def test_launcher_refuses_to_open_without_a_working_directory(monkeypatch, tmp_path: Path):
    # Without the cd, relative profile and PYTHONPATH values would resolve
    # against Terminal's directory: a different profile or package. Fail closed.
    opened = []
    monkeypatch.setattr(menubar, "open_dashboard_terminal", lambda *a, **k: opened.append(1) or (True, "ok"))
    monkeypatch.setattr(menubar, "dashboard_executable", lambda: ["/bin/cswap", "watch"])
    monkeypatch.setattr(menubar, "dashboard_env", lambda: {"CLAUDE_CONFIG_DIR": "rel"})
    monkeypatch.setattr(menubar, "dashboard_cwd", lambda: None)
    logger = _Logger()
    launcher = menubar.DashboardLauncher(logger, tmp_path, start_thread=lambda target: target())
    launcher.start()
    assert opened == []
    error = launcher.take_error()
    assert error == menubar.DASHBOARD_CWD_GONE
    assert "working directory" in error and "restart the menu bar" in error
    assert logger.warnings == [f"Could not open dashboard: {error}"]


def test_launcher_refuses_when_the_script_cannot_be_written(monkeypatch, tmp_path: Path):
    ran = []
    monkeypatch.setattr(menubar.subprocess, "run", lambda *a, **k: ran.append(a) or _Proc(0))
    monkeypatch.setattr(menubar, "dashboard_executable", lambda: ["/bin/cswap", "watch"])
    monkeypatch.setattr(menubar, "dashboard_env", lambda: dict(_ENV_NONE))
    monkeypatch.setattr(menubar, "dashboard_cwd", lambda: "/menu/cwd")
    logger = _Logger()
    launcher = menubar.DashboardLauncher(
        logger, tmp_path / "no such dir", start_thread=lambda target: target()
    )
    launcher.start()
    assert ran == []  # Terminal was never asked to open anything
    error = launcher.take_error()
    assert error and "launcher script" in error
    assert logger.warnings == [f"Could not open dashboard: {error}"]


# --- stale launcher sweep ---------------------------------------------------------

def _dead_pid() -> int:
    """A pid that belonged to a process which has exited and been reaped."""
    proc = subprocess.Popen(["sleep", "30"])
    proc.terminate()
    proc.wait(timeout=5)
    return proc.pid


def _launcher(directory: Path, pid, rest: str = "x1y2z3") -> Path:
    path = directory / f"open-dashboard.{pid}.{rest}.command"
    path.write_text("x\n")
    return path


def test_create_dashboard_script_name_carries_the_creating_pid(tmp_path: Path):
    path = menubar.create_dashboard_script(tmp_path, "x\n")
    assert path.name.startswith(f"open-dashboard.{os.getpid()}.")
    assert path.name.endswith(".command")


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pids and sleep")
def test_sweep_removes_launchers_of_dead_instances(tmp_path: Path):
    dead = _launcher(tmp_path, _dead_pid())
    removed = menubar.sweep_stale_dashboard_scripts(tmp_path)
    assert removed == 1
    assert not dead.exists()


def test_sweep_keeps_this_instances_launchers(tmp_path: Path):
    mine = _launcher(tmp_path, os.getpid())
    assert menubar.sweep_stale_dashboard_scripts(tmp_path) == 0
    assert mine.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pids and sleep")
def test_sweep_keeps_launchers_of_another_live_instance(tmp_path: Path):
    other = subprocess.Popen(["sleep", "30"])
    try:
        theirs = _launcher(tmp_path, other.pid)
        assert menubar.sweep_stale_dashboard_scripts(tmp_path) == 0
        assert theirs.exists()
    finally:
        other.terminate()
        other.wait(timeout=5)


def test_sweep_keeps_launchers_of_a_pid_it_may_not_signal(tmp_path: Path, monkeypatch):
    # kill(pid, 0) raising PermissionError means the process exists. The
    # platform is pinned so this takes the POSIX branch on any host.
    def kill(pid, sig):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(menubar.sys, "platform", "darwin")
    monkeypatch.setattr(menubar.os, "kill", kill)
    theirs = _launcher(tmp_path, 424242)
    assert menubar.sweep_stale_dashboard_scripts(tmp_path) == 0
    assert theirs.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pids and sleep")
def test_sweep_keeps_names_without_a_parsable_pid(tmp_path: Path):
    names = [
        "open-dashboard.abc123.command",   # no pid segment (older naming)
        "open-dashboard.12ab.x.command",
        "open-dashboard..x.command",
        "open-dashboard.-5.x.command",
        "open-dashboard. 7.x.command",
    ]
    for name in names:
        (tmp_path / name).write_text("x\n")
    assert menubar.sweep_stale_dashboard_scripts(tmp_path) == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(names)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pids and sleep")
def test_sweep_keeps_unrelated_names_even_with_a_dead_pid(tmp_path: Path):
    pid = _dead_pid()
    unrelated = [
        tmp_path / "accounts.json",
        tmp_path / f"backup.{pid}.x.command",           # right suffix, wrong prefix
        # Same length as the real prefix, so slicing the prefix off would
        # still find the dead pid: only the prefix check keeps it.
        tmp_path / f"other-launcher.{pid}.x.command",
        tmp_path / f"open-dashboard.{pid}.x.txt",       # right prefix, wrong suffix
    ]
    for p in unrelated:
        p.write_text("x\n")
    assert menubar.sweep_stale_dashboard_scripts(tmp_path) == 0
    assert all(p.exists() for p in unrelated)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pids and sleep")
def test_sweep_skips_non_regular_entries(tmp_path: Path):
    pid = _dead_pid()
    target = tmp_path / "keep-me.txt"
    target.write_text("x\n")
    link = tmp_path / f"open-dashboard.{pid}.link.command"
    link.symlink_to(target)
    folder = tmp_path / f"open-dashboard.{pid}.dir.command"
    folder.mkdir()
    menubar.sweep_stale_dashboard_scripts(tmp_path)
    assert link.is_symlink() and target.exists()
    assert folder.is_dir()


def test_sweep_missing_directory_is_a_no_op(tmp_path: Path):
    assert menubar.sweep_stale_dashboard_scripts(tmp_path / "gone") == 0


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pids and sleep")
def test_sweep_unlink_error_does_not_stop_the_others(tmp_path: Path, monkeypatch):
    pid = _dead_pid()
    stuck = _launcher(tmp_path, pid, "stuck")
    others = [_launcher(tmp_path, pid, f"o{i}") for i in range(3)]
    real_unlink = os.unlink

    def unlink(path, *a, **k):
        if os.fspath(path) == str(stuck):
            raise PermissionError(13, "Permission denied")
        return real_unlink(path, *a, **k)

    monkeypatch.setattr(menubar.os, "unlink", unlink)
    assert menubar.sweep_stale_dashboard_scripts(tmp_path) == 3
    assert stuck.exists()
    assert not any(p.exists() for p in others)


def test_launcher_sweeps_stale_scripts_before_creating_a_new_one(monkeypatch, tmp_path: Path):
    order = []
    monkeypatch.setattr(
        menubar, "sweep_stale_dashboard_scripts",
        lambda directory, **k: order.append(("sweep", directory)) or 0,
    )
    monkeypatch.setattr(
        menubar, "open_dashboard_terminal",
        lambda cmd, script_dir, cwd, env=None: order.append(("open", script_dir)) or (True, "ok"),
    )
    monkeypatch.setattr(menubar, "dashboard_executable", lambda: ["/bin/cswap", "watch"])
    monkeypatch.setattr(menubar, "dashboard_env", lambda: dict(_ENV_NONE))
    monkeypatch.setattr(menubar, "dashboard_cwd", lambda: "/menu/cwd")
    launched_on = []
    launcher = menubar.DashboardLauncher(
        _Logger(), tmp_path,
        start_thread=lambda target: launched_on.append(1) or target(),
    )
    launcher.start()
    assert order == [("sweep", tmp_path), ("open", tmp_path)]
    assert launched_on == [1]  # it ran inside the worker, not on the click


def test_launcher_real_sweep_keeps_a_pending_launch(monkeypatch, tmp_path: Path):
    # A launch Terminal has not picked up yet belongs to a live instance (this
    # one) and must survive the next click's sweep, however the clock moves.
    pending = menubar.create_dashboard_script(tmp_path, "x\n")
    old = 1_000_000_000
    os.utime(pending, (old, old))
    monkeypatch.setattr(menubar, "open_dashboard_terminal", lambda *a, **k: (True, "ok"))
    monkeypatch.setattr(menubar, "dashboard_executable", lambda: ["/bin/cswap", "watch"])
    monkeypatch.setattr(menubar, "dashboard_env", lambda: dict(_ENV_NONE))
    monkeypatch.setattr(menubar, "dashboard_cwd", lambda: "/menu/cwd")
    menubar.DashboardLauncher(_Logger(), tmp_path, start_thread=lambda t: t()).start()
    assert pending.exists()


def test_launcher_pid_accepts_up_to_pid_t_max():
    assert menubar._launcher_pid("open-dashboard.2147483647.x.command") == 2**31 - 1
    assert menubar._launcher_pid("open-dashboard.1.x.command") == 1


def test_launcher_pid_rejects_values_above_pid_t_max():
    assert menubar._launcher_pid("open-dashboard.2147483648.x.command") is None
    assert menubar._launcher_pid("open-dashboard.99999999999999999999.x.command") is None


def test_pid_alive_treats_unrepresentable_pid_as_alive():
    # os.kill raises OverflowError past C int range, outside OSError.
    assert menubar._pid_alive(2**31) is True
    assert menubar._pid_alive(2**64) is True


def test_pid_alive_never_reaches_os_kill_on_windows(monkeypatch):
    # Signal 0 is CTRL_C_EVENT there: os.kill(pid, 0) interrupts the console, it asks nothing.
    def kill(pid, sig):
        pytest.fail(f"os.kill({pid}, {sig}) was called")

    monkeypatch.setattr(menubar.sys, "platform", "win32")
    monkeypatch.setattr(menubar.os, "kill", kill)
    monkeypatch.setattr(process_detection, "_is_pid_alive_windows", lambda pid: pid == 4242)
    assert menubar._pid_alive(4242) is True
    assert menubar._pid_alive(4243) is False
    # No probe can answer for these: unknown counts as alive there too.
    assert menubar._pid_alive(2**31) is True
    assert menubar._pid_alive(2**64) is True


def test_sweep_keeps_oversized_pid_file_and_continues(tmp_path: Path):
    oversized = _launcher(tmp_path, 2**31)
    mine = _launcher(tmp_path, os.getpid())
    assert menubar.sweep_stale_dashboard_scripts(tmp_path) == 0
    assert oversized.exists() and mine.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX pids and sleep")
def test_sweep_survives_an_unexpected_error_on_one_entry(tmp_path: Path, monkeypatch, caplog):
    pid = _dead_pid()
    broken = _launcher(tmp_path, 7777777)
    others = [_launcher(tmp_path, pid, f"o{i}") for i in range(2)]
    real_alive = menubar._pid_alive

    def alive(p):
        if p == 7777777:
            raise RuntimeError("unexpected")
        return real_alive(p)

    monkeypatch.setattr(menubar, "_pid_alive", alive)
    with caplog.at_level(logging.DEBUG, logger="claude-swap"):
        assert menubar.sweep_stale_dashboard_scripts(tmp_path) == 2
    assert broken.exists()
    assert not any(p.exists() for p in others)
    assert any("unexpected" in r.getMessage() or r.exc_info for r in caplog.records)


def test_sweep_never_raises_even_if_listing_breaks(tmp_path: Path, monkeypatch):
    def scandir(_d):
        raise RuntimeError("listing broke")

    monkeypatch.setattr(menubar.os, "scandir", scandir)
    assert menubar.sweep_stale_dashboard_scripts(tmp_path) == 0


def _launch_with_real_sweep(monkeypatch, tmp_path: Path):
    opened = []
    monkeypatch.setattr(
        menubar, "open_dashboard_terminal",
        lambda *a, **k: opened.append(1) or (True, "ok"),
    )
    monkeypatch.setattr(menubar, "dashboard_executable", lambda: ["/bin/cswap", "watch"])
    monkeypatch.setattr(menubar, "dashboard_env", lambda: dict(_ENV_NONE))
    monkeypatch.setattr(menubar, "dashboard_cwd", lambda: "/menu/cwd")
    launcher = menubar.DashboardLauncher(_Logger(), tmp_path, start_thread=lambda t: t())
    launcher.start()
    return opened, launcher.take_error()


def test_oversized_pid_file_never_blocks_the_launch(monkeypatch, tmp_path: Path):
    oversized = _launcher(tmp_path, 2**31)
    for _ in range(2):  # and not on the next click either
        opened, error = _launch_with_real_sweep(monkeypatch, tmp_path)
        assert opened == [1] and error is None
    assert oversized.exists()


def test_broken_entry_never_blocks_the_launch(monkeypatch, tmp_path: Path):
    _launcher(tmp_path, 7777777)

    def alive(_p):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(menubar, "_pid_alive", alive)
    opened, error = _launch_with_real_sweep(monkeypatch, tmp_path)
    assert opened == [1] and error is None


def test_sweep_takes_no_clock():
    import inspect

    params = inspect.signature(menubar.sweep_stale_dashboard_scripts).parameters
    assert "max_age_s" not in params and "now" not in params
    assert not hasattr(menubar, "DASHBOARD_SCRIPT_MAX_AGE")


def test_launcher_requires_a_script_dir_without_open_fn():
    with pytest.raises(ValueError):
        menubar.DashboardLauncher(_Logger())


# --- dashboard launcher (off the main thread) -----------------------------------

class _Logger:
    def __init__(self):
        self.warnings = []

    def warning(self, fmt, *args):
        self.warnings.append(fmt % args)


class _ManualThreads:
    """Captures thread targets so a test decides when the worker runs."""

    def __init__(self):
        self.targets = []

    def __call__(self, target):
        self.targets.append(target)

    def run_all(self):
        targets, self.targets = self.targets, []
        for t in targets:
            t()


def test_launcher_runs_open_off_the_calling_thread():
    opened_on = []
    main = threading.get_ident()

    def open_fn():
        opened_on.append(threading.get_ident())
        return True, "ok"

    launcher = menubar.DashboardLauncher(_Logger(), open_fn=open_fn)
    assert launcher.start() is True
    deadline = __import__("time").monotonic() + 5
    while launcher.in_flight and __import__("time").monotonic() < deadline:
        __import__("time").sleep(0.01)
    assert opened_on and opened_on[0] != main
    assert launcher.take_error() is None


def test_launcher_start_returns_before_open_finishes():
    threads = _ManualThreads()
    calls = []
    launcher = menubar.DashboardLauncher(
        _Logger(), open_fn=lambda: calls.append(1) or (True, "ok"), start_thread=threads
    )
    launcher.start()
    assert calls == []  # the click returned before Terminal was asked
    threads.run_all()
    assert calls == [1]


def test_launcher_ignores_second_click_while_in_flight():
    threads = _ManualThreads()
    calls = []
    launcher = menubar.DashboardLauncher(
        _Logger(), open_fn=lambda: calls.append(1) or (True, "ok"), start_thread=threads
    )
    assert launcher.start() is True
    assert launcher.start() is False
    assert len(threads.targets) == 1
    threads.run_all()
    assert calls == [1]
    assert launcher.in_flight is False
    assert launcher.start() is True  # a later click works again


def test_launcher_failure_is_logged_and_handed_to_main_thread_once():
    threads = _ManualThreads()
    logger = _Logger()
    launcher = menubar.DashboardLauncher(
        logger, open_fn=lambda: (False, "Not authorized (-1743)"), start_thread=threads
    )
    launcher.start()
    assert launcher.take_error() is None  # nothing until the worker finishes
    threads.run_all()
    assert logger.warnings == ["Could not open dashboard: Not authorized (-1743)"]
    assert launcher.take_error() == "Not authorized (-1743)"
    assert launcher.take_error() is None


def test_launcher_success_hands_back_nothing():
    threads = _ManualThreads()
    logger = _Logger()
    launcher = menubar.DashboardLauncher(logger, open_fn=lambda: (True, "ok"), start_thread=threads)
    launcher.start()
    threads.run_all()
    assert launcher.take_error() is None
    assert logger.warnings == []


def test_launcher_worker_exception_is_reported_and_clears_flag():
    threads = _ManualThreads()

    def boom():
        raise RuntimeError("boom")

    launcher = menubar.DashboardLauncher(_Logger(), open_fn=boom, start_thread=threads)
    launcher.start()
    threads.run_all()  # must not raise
    assert launcher.in_flight is False
    assert launcher.take_error() == "boom"


def test_launcher_thread_start_failure_does_not_raise_or_wedge():
    def no_threads(_target):
        raise RuntimeError("can't start new thread")

    launcher = menubar.DashboardLauncher(
        _Logger(), open_fn=lambda: (True, "ok"), start_thread=no_threads
    )
    launcher.start()
    assert launcher.in_flight is False
    assert launcher.take_error() == "can't start new thread"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shells")
def test_a_slow_clean_dashboard_does_not_count_as_waiting(tmp_path: Path):
    # A busy machine (a parallel test run) can make a clean exit slow: that
    # must still read as "did not wait", so no clock may decide it.
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    exe = _fake_exe(tmp_path / "bin dir")
    exe.write_text("#!/bin/sh\nsleep 1\nexit 0\n")
    waited, err = _pauses(tmp_path, _create_script(tmp_path, exe, cwd))
    assert not waited
    assert err == ""


# --- the launcher's second job: an account's re-login ----------------------------
#
# The mechanism (quoting, environment, self-removal, sweep, worker) is the
# dashboard's, pinned above. These pin what the job brings: its texts, its file
# name and the pause after every end.

_RELOGIN_CMD = ["/opt/my tools/cswap", "login", "2"]


def _relogin_script(tmp_path: Path, cmd, cwd: Path, num="2") -> Path:
    """A re-login's script on disk, made as the launcher makes it."""
    opened = []
    backup = tmp_path / "backup dir"
    backup.mkdir(exist_ok=True)
    ok, _msg = menubar.open_in_terminal(
        menubar.relogin_job(num), [str(part) for part in cmd], backup, str(cwd), env=_MENU_ENV,
        run=lambda argv, **kw: opened.append(Path(argv[3])) or _Proc(0),
    )
    assert ok is True
    return opened[0]


def test_relogin_script_exact_text():
    script = menubar.terminal_script(menubar.relogin_job("2"), _RELOGIN_CMD, env=_ENV_NONE, cwd="/w d")
    assert script == (
        "#!/bin/sh\n"
        'rm -f -- "$0"\n'
        "printf '%s\\n' 'cswap: re-login of account 2'\n"
        "if cd '/w d'; then\n"
        "    /usr/bin/env -u CLAUDE_CONFIG_DIR -u CLAUDE_SECURESTORAGE_CONFIG_DIR"
        " -u XDG_DATA_HOME -u PYTHONPATH '/opt/my tools/cswap' login 2\n"
        "    relogin_status=$?\n"
        '    if [ "$relogin_status" -ne 0 ]; then\n'
        "        printf '%s\\n' \"cswap: the re-login exited with status $relogin_status.\" >&2\n"
        "    fi\n"
        "else\n"
        "    printf '%s\\n' 'cswap: cannot open the re-login from /w d "
        "(Terminal may not have access to it).' >&2\n"
        "fi\n"
        "printf '%s\\n' 'Press Return to close this window.' >&2\n"
        "read -r _ || :\n"
    )


def test_relogin_script_quotes_an_account_number_that_is_no_number():
    # The number is the roster's key. Whatever a hand-edited roster holds, it
    # reaches the shell as one quoted word, in the command and in the text.
    odd = "2; touch '/x'"
    script = menubar.terminal_script(
        menubar.relogin_job(odd), ["/bin/cswap", "login", odd], env=_ENV_NONE, cwd="/w"
    )
    lines = script.splitlines()
    assert shlex.split(lines[2]) == ["printf", "%s\\n", f"cswap: re-login of account {odd}"]
    assert shlex.split(lines[4])[-3:] == ["/bin/cswap", "login", odd]


def test_relogin_script_file_has_its_own_name(tmp_path: Path):
    script = _relogin_script(tmp_path, _RELOGIN_CMD, tmp_path)
    assert script.name.startswith(f"open-relogin.{os.getpid()}.") and script.name.endswith(".command")
    if os.name == "posix":  # Windows has no owner, group and other bits to set
        assert stat.S_IMODE(script.stat().st_mode) == 0o700


@pytest.mark.parametrize("shell", ["sh", "bash", "zsh", "dash"])
def test_relogin_script_file_runs_the_command_with_the_menu_bars_profile(tmp_path: Path, shell):
    shell_path = _shell(shell)
    exe = _fake_exe(tmp_path / "bin dir")
    cwd = tmp_path / _AWKWARD_CWD
    cwd.mkdir()
    script = _relogin_script(tmp_path, [exe, "login", "2"], cwd)
    proc = _run_script(shell_path, script, tmp_path)
    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert lines[0] == "cswap: re-login of account 2"  # said before the command says anything
    assert f"cwd={os.path.realpath(cwd)}" in lines
    assert "args=login 2" in lines
    assert "CLAUDE_CONFIG_DIR=profiles/work" in lines
    assert not any(l.startswith("CLAUDE_SECURESTORAGE_CONFIG_DIR=") for l in lines)
    assert f"HOME={_MENU_HOME}" in lines
    assert proc.stderr == "Press Return to close this window.\n"
    assert not script.exists()  # the script removed itself


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shells")
@pytest.mark.parametrize("exit_code, said", [
    (0, ""),
    (1, "cswap: the re-login exited with status 1.\n"),
    (130, "cswap: the re-login exited with status 130.\n"),
])
def test_relogin_script_waits_for_return_after_every_end(tmp_path: Path, exit_code, said):
    # After success too: a profile that closes the window when the shell exits
    # would otherwise take the result with it.
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    exe = _fake_exe(tmp_path / "bin dir", exit_code=exit_code)
    waited, err = _pauses(tmp_path, _relogin_script(tmp_path, [exe, "login", "2"], cwd))
    assert waited
    assert err == said + "Press Return to close this window.\n"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shells")
def test_relogin_script_waits_for_return_when_it_cannot_enter_the_folder(tmp_path: Path):
    exe = _fake_exe(tmp_path / "bin dir")
    missing = tmp_path / "missing"
    waited, err = _pauses(tmp_path, _relogin_script(tmp_path, [exe, "login", "2"], missing))
    assert waited
    assert f"cswap: cannot open the re-login from {missing} " in err
    assert err.count("Press Return to close this window.") == 1


def test_open_in_terminal_names_the_re_login_when_its_script_cannot_be_written(tmp_path: Path):
    ran = []
    ok, msg = menubar.open_in_terminal(
        menubar.relogin_job("2"), _RELOGIN_CMD, tmp_path / "gone", "/w",
        run=lambda *a, **k: ran.append(a) or _Proc(0),
    )
    assert ok is False
    assert msg.startswith("Could not write the re-login launcher script: ")
    assert ran == []


def test_sweep_knows_both_jobs_names_and_no_other(tmp_path: Path, monkeypatch):
    # Which pid lives is answered here, so this holds on every system; the
    # probe itself is pinned above.
    monkeypatch.setattr(menubar, "_pid_alive", lambda pid: pid != 4242)
    stale = ["open-dashboard.4242.x.command", "open-relogin.4242.x.command"]
    kept = [
        "open-dashboard.4243.x.command",  # their menu bars still run
        "open-relogin.4243.x.command",
        "open-relogin.abc.command",       # no pid
        "open-relogin.4242.x.txt",        # another suffix
        "open-relogins.4242.x.command",   # other prefixes
        "open-anything.4242.x.command",
        "relogin.4242.x.command",
    ]
    for name in stale + kept:
        (tmp_path / name).write_text("x\n")
    assert menubar.sweep_stale_dashboard_scripts(tmp_path) == 2
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(kept)


@pytest.mark.parametrize("prefix", ["open-dashboard.", "open-relogin."])
def test_sweep_takes_only_a_name_of_the_launchers_own_form(tmp_path: Path, monkeypatch, prefix):
    # A person's own file can start like a launcher and hold a number.
    monkeypatch.setattr(menubar, "_pid_alive", lambda pid: pid != 4242)
    made = menubar.create_terminal_script(tmp_path, "x\n", prefix)
    own_form = made.name.replace(f"{prefix}{os.getpid()}.", f"{prefix}4242.")
    made.rename(tmp_path / own_form)
    malformed = [
        f"{prefix}4242.command",           # no middle part
        f"{prefix}4242..command",          # an empty one
        f"{prefix}4242.my.notes.command",  # one with a dot
        f"{prefix}04242.x.command",        # a pid as no launcher writes it
    ]
    for name in malformed:
        (tmp_path / name).write_text("mine\n")
        assert menubar._launcher_pid(name) is None
    assert menubar._launcher_pid(own_form) == 4242
    assert menubar.sweep_stale_dashboard_scripts(tmp_path) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(malformed)


def test_open_relogin_sweeps_then_opens_from_the_menu_bars_folder(monkeypatch, tmp_path: Path):
    order = []
    monkeypatch.setattr(
        menubar, "sweep_stale_dashboard_scripts", lambda directory: order.append(("sweep", directory)) or 0
    )
    monkeypatch.setattr(
        menubar, "open_in_terminal",
        lambda job, cmd, script_dir, cwd, env=None: order.append((job, cmd, script_dir, cwd, env)) or (True, "ok"),
    )
    monkeypatch.setattr(menubar, "dashboard_env", lambda: {"CLAUDE_CONFIG_DIR": "/x"})
    monkeypatch.setattr(menubar, "dashboard_cwd", lambda: "/menu/cwd")
    assert menubar.open_relogin_from_here("2", _RELOGIN_CMD, tmp_path) == (True, "ok")
    assert order == [
        ("sweep", tmp_path),
        (menubar.relogin_job("2"), _RELOGIN_CMD, tmp_path, "/menu/cwd", {"CLAUDE_CONFIG_DIR": "/x"}),
    ]


def test_open_relogin_refuses_without_a_working_directory(monkeypatch, tmp_path: Path):
    opened = []
    monkeypatch.setattr(menubar, "open_in_terminal", lambda *a, **k: opened.append(1) or (True, "ok"))
    monkeypatch.setattr(menubar, "dashboard_cwd", lambda: None)
    assert menubar.open_relogin_from_here("2", _RELOGIN_CMD, tmp_path) == (False, menubar.DASHBOARD_CWD_GONE)
    assert opened == []


def test_a_launcher_hands_the_click_to_its_worker_and_fails_under_its_jobs_title():
    threads, logger, seen = _ManualThreads(), _Logger(), []
    launcher = menubar.TerminalLauncher(
        logger, menubar.RELOGIN_JOB,
        lambda num, email: seen.append((num, email)) or (False, "Terminal said no"), threads,
    )
    assert launcher.start("2", "b@example.com") is True
    assert launcher.start("3", "c@example.com") is False  # one window at a time
    assert seen == []  # the click returned before anything ran
    threads.run_all()
    assert seen == [("2", "b@example.com")]
    assert launcher.job.open_failed == "Could not open the re-login"
    assert logger.warnings == ["Could not open the re-login: Terminal said no"]
    assert launcher.take_error() == "Terminal said no"
    assert launcher.take_error() is None
    assert launcher.start("3", "c@example.com") is True  # a later click works again


def test_a_launcher_hands_over_every_failure_in_the_order_they_happened():
    # Two starts can both fail before the main thread asks.
    threads = _ManualThreads()
    launcher = menubar.TerminalLauncher(
        _Logger(), menubar.RELOGIN_JOB, lambda num: (False, f"no window for {num}"), threads,
    )
    for num in ("2", "3"):
        assert launcher.start(num) is True
        threads.run_all()
    assert [launcher.take_error() for _ in range(3)] == ["no window for 2", "no window for 3", None]


# --- which command renews an account ------------------------------------------------

@pytest.fixture
def launched_as(tmp_path: Path, monkeypatch) -> str:
    """This process was started by an installed cswap; its absolute path."""
    exe = str(tmp_path / "venv" / "bin" / "cswap")
    monkeypatch.setattr(sys, "argv", [exe, "menubar"])
    return exe


def _helper(folder: Path, mode: int = 0o755) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    program = folder / "renew-login"
    program.write_text("#!/bin/sh\n")
    program.chmod(mode)
    return program


def _own_command(launched_as: str, num: str = "2") -> list[str]:
    return [launched_as, "login", num]


@pytest.mark.parametrize("argv0, found", [
    ("/venv/bin/cswap", None),
    ("cswap", "bin/cswap"),              # a bare name is looked up, never left to Terminal's PATH
    ("/venv/lib/claude_swap/__main__.py", "/other/cswap"),
    ("/x/python", "/opt/bin/cswap"),
    ("/x/python", None),
])
def test_the_re_login_and_the_dashboard_run_the_same_cswap(argv0, found):
    where = {"argv0": argv0, "which": lambda _name: found, "python": "/py"}
    own = menubar.cswap_executable(**where)
    assert menubar.dashboard_executable(**where) == [*own, "watch"]
    if own[0] != "/py":
        assert os.path.isabs(own[0])


def test_relogin_command_is_this_installs_own_login_by_default(launched_as):
    assert menubar.relogin_command("2", "", live_signed_out=False) == (_own_command(launched_as), None)


def test_relogin_command_is_the_helper_when_one_is_set_and_usable(launched_as, tmp_path: Path):
    program = str(_helper(tmp_path / "my tools"))
    assert menubar.relogin_command("2", program, live_signed_out=False) == ([program, "2"], None)


def test_relogin_command_for_the_signed_out_live_account_is_never_the_helper(launched_as, tmp_path: Path, monkeypatch):
    # Only the tool's own command writes the live login. The helper is not
    # looked at, so there is nothing to say about it either.
    looked_at = []
    real = menubar.relogin_helper_problem
    monkeypatch.setattr(menubar, "relogin_helper_problem", lambda path: looked_at.append(path) or real(path))
    usable, missing = str(_helper(tmp_path / "my tools")), str(tmp_path / "missing")
    for helper in (usable, missing, ""):
        for signed_out in (True, None):  # None: not known, so it may be
            assert menubar.relogin_command("2", helper, live_signed_out=signed_out) == (
                _own_command(launched_as), None,
            )
    assert looked_at == []
    menubar.relogin_command("2", missing, live_signed_out=False)
    assert looked_at == [missing]  # premise: a click that could run the helper does look


@pytest.mark.parametrize("num", _NOT_SLOT_NUMBERS)
def test_no_relogin_command_is_built_for_a_number_the_tool_does_not_write(launched_as, tmp_path: Path, num):
    for helper in ("", str(_helper(tmp_path / "my tools"))):
        for signed_out in (True, False, None):
            with pytest.raises(ValueError, match="is not an account number. Nothing was started."):
                menubar.relogin_command(num, helper, live_signed_out=signed_out)


def test_relogin_command_falls_back_and_says_why_the_helper_is_not_usable(launched_as, tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _helper(tmp_path / "tools")
    for helper, reason in [
        (os.path.join("tools", "renew-login"), "not an absolute path"),  # though it is there
        ("renew-login", "not an absolute path"),
        ("~/renew-login", "not an absolute path"),
        (str(tmp_path / "missing"), "no such file"),
        (f"{tmp_path}{os.sep}bad\0name", "no such file"),
        (str(tmp_path / "tools"), "not a regular file"),
    ]:
        assert menubar.relogin_command("2", helper, live_signed_out=False) == (_own_command(launched_as), reason)


def test_relogin_helper_that_may_not_be_executed_is_not_usable(launched_as, tmp_path: Path):
    program = str(_helper(tmp_path / "tools", mode=0o644))
    # Windows has no execute bit: there the system says yes for every file,
    # and the helper counts as usable.
    if sys.platform == "win32":
        assert menubar.relogin_command("2", program, live_signed_out=False) == ([program, "2"], None)
    else:
        assert menubar.relogin_command("2", program, live_signed_out=False) == (
            _own_command(launched_as), "not executable",
        )


def test_relogin_helper_may_be_a_link_to_a_program(launched_as, tmp_path: Path):
    link = tmp_path / "renew"
    try:
        link.symlink_to(_helper(tmp_path / "tools"))
    except OSError:
        pytest.skip("this account may not make symlinks (Windows without developer mode)")
    assert menubar.relogin_command("2", str(link), live_signed_out=False) == ([str(link), "2"], None)
    (tmp_path / "tools" / "renew-login").unlink()  # and the link leads nowhere
    assert menubar.relogin_command("2", str(link), live_signed_out=False) == (
        _own_command(launched_as), "no such file",
    )


def test_relogin_helper_is_judged_at_each_call(launched_as, tmp_path: Path):
    helper = str(tmp_path / "tools" / "renew-login")
    assert menubar.relogin_command("2", helper, live_signed_out=False)[1] == "no such file"
    _helper(tmp_path / "tools")
    assert menubar.relogin_command("2", helper, live_signed_out=False) == ([helper, "2"], None)


# --- where a click on a Re-login row runs ---------------------------------------------

def test_relogin_choice_names_the_program_with_its_command(launched_as, tmp_path: Path):
    usable, missing = str(_helper(tmp_path / "my tools")), str(tmp_path / "missing")
    for helper, signed_out, program, cmd, problem in [
        ("", None, "OWN", _own_command(launched_as), None),
        (usable, False, "HELPER", [usable, "2"], None),
        (usable, True, "OWN", _own_command(launched_as), None),
        (usable, None, "OWN", _own_command(launched_as), None),
        (missing, False, "OWN", _own_command(launched_as), "no such file"),
    ]:
        choice = menubar.relogin_choice("2", helper, live_signed_out=signed_out)
        assert (choice[0].name, *choice[1:]) == (program, cmd, problem)
        # The command and the problem are the ones every click has had.
        assert menubar.relogin_command("2", helper, live_signed_out=signed_out) == (cmd, problem)


def test_relogin_choice_goes_by_the_setting_and_not_by_the_commands_look(launched_as):
    # The setting may name the tool itself: it is run as a helper all the same.
    exe = _helper(Path(launched_as).parent)
    exe = exe.rename(exe.with_name("cswap"))
    program, cmd, problem = menubar.relogin_choice("2", str(exe), live_signed_out=False)
    assert (program.name, cmd, problem) == ("HELPER", [str(exe), "2"], None)
    assert cmd[0] == launched_as  # premise: one file for both


def test_relogin_choice_judges_the_helper_once(launched_as, tmp_path: Path, monkeypatch):
    # Asked twice, it could answer twice: the program and the command would disagree.
    looked_at = []
    monkeypatch.setattr(menubar, "relogin_helper_problem", looked_at.append)  # None: usable
    menubar.relogin_choice("2", "/opt/renew-login", live_signed_out=False)
    assert looked_at == ["/opt/renew-login"]


@pytest.mark.parametrize("num", _NOT_SLOT_NUMBERS)
def test_no_relogin_program_is_chosen_for_a_number_the_tool_does_not_write(launched_as, tmp_path: Path, num):
    for helper in ("", str(_helper(tmp_path / "my tools"))):
        with pytest.raises(ValueError, match="is not an account number. Nothing was started."):
            menubar.relogin_choice(num, helper, live_signed_out=False)


def _not_asked():
    pytest.fail("the time the sign-in ends was read")


@pytest.mark.parametrize("running, program, marked, read, route", [
    # A sign-in is running: dropped, whatever else holds.
    (True, "OWN", False, None, "DROPPED"),
    (True, "OWN", True, None, "DROPPED"),
    (True, "HELPER", False, None, "DROPPED"),
    (True, "HELPER", True, None, "DROPPED"),
    # The tool's own command needs a terminal, with a mark or without one.
    (False, "OWN", False, None, "OWN_IN_TERMINAL"),
    (False, "OWN", True, None, "OWN_IN_TERMINAL"),
    # The helper, after a background sign-in that did not finish.
    (False, "HELPER", True, None, "HELPER_IN_TERMINAL"),
    # The slot changed hands since the click's own check of the roster: nothing runs for whoever is there.
    (False, "HELPER", False, "NOT_HELD", "REFUSED"),
    # The helper, when nobody could tell afterwards whether it did anything.
    (False, "HELPER", False, "FAILED", "HELPER_IN_TERMINAL"),
    (False, "HELPER", False, "DONE", "HELPER_IN_BACKGROUND"),
])
def test_where_a_relogin_click_runs(running, program, marked, read, route):
    # The read asks the keychain, so it is made at the one step it decides.
    answer = menubar.relogin_route(
        running=running, program=menubar.ReloginProgram[program], marked=marked,
        read_before=(lambda: menubar.ReloginRead[read]) if read else _not_asked,
    )
    assert answer is menubar.ReloginRoute[route]


def test_a_relogin_click_has_five_answers_and_its_read_three():
    assert [route.name for route in menubar.ReloginRoute] == [
        "DROPPED", "REFUSED", "OWN_IN_TERMINAL", "HELPER_IN_TERMINAL", "HELPER_IN_BACKGROUND",
    ]
    assert [read.name for read in menubar.ReloginRead] == ["DONE", "NOT_HELD", "FAILED"]


def test_a_relogin_click_is_dropped_before_a_program_is_chosen():
    # The choice reads the store; a click that is dropped has no need of it.
    route = menubar.relogin_route(running=True, program=None, marked=False, read_before=_not_asked)
    assert route is menubar.ReloginRoute.DROPPED


# --- how a background sign-in ended ---------------------------------------------------

_RUNS = ["ENDED", "STOPPED", "TIMED_OUT", "NOT_STARTED"]  # by itself, by the person, by the limit, never


@pytest.mark.parametrize("run", _RUNS)
@pytest.mark.parametrize("held, before, after, result", [
    # The account left its slot: nothing the store says of the slot counts.
    (False, 100.0, 200.0, "ACCOUNT_MOVED"),
    (False, None, 200.0, "ACCOUNT_MOVED"),
    (False, 100.0, 100.0, "ACCOUNT_MOVED"),
    (False, 100.0, None, "ACCOUNT_MOVED"),
    (False, None, None, "ACCOUNT_MOVED"),
    # The sign-in ends later than it did, or its end is known where it was not.
    (True, 100.0, 200.0, "SIGNED_IN_AGAIN"),
    (True, 100.0, 100.5, "SIGNED_IN_AGAIN"),
    (True, None, 200.0, "SIGNED_IN_AGAIN"),
    (True, 40.0, 100.0, "SIGNED_IN_AGAIN"),  # it was over at the click
    # Nothing new was stored.
    (True, 100.0, 100.0, "DID_NOT_FINISH"),
    (True, 100.0, 99.5, "DID_NOT_FINISH"),
    (True, 100.0, None, "DID_NOT_FINISH"),
    (True, None, None, "DID_NOT_FINISH"),
    # A sign-in that is over by now renews nothing, later than it was or not.
    (True, 40.0, 45.0, "DID_NOT_FINISH"),
    (True, 40.0, 50.0, "DID_NOT_FINISH"),  # over at this very moment
    (True, None, 45.0, "DID_NOT_FINISH"),
    (True, None, 50.0, "DID_NOT_FINISH"),
])
def test_how_a_background_sign_in_ended(held, before, after, result, run):
    # The store decides, for each way the run itself can go. That way gives
    # the reason of a sign-in that did not finish, and nothing else.
    end = menubar.relogin_end(held=held, before=before, after=after, now=50.0, run=menubar.ReloginRun[run])
    assert end == menubar.ReloginEnd(
        menubar.ReloginResult[result],
        reason=menubar.ReloginRun[run] if result == "DID_NOT_FINISH" else None,
        ends_at=after if result == "SIGNED_IN_AGAIN" else None,
    )


def test_a_background_sign_in_has_three_ends_and_four_reasons():
    assert [result.name for result in menubar.ReloginResult] == ["SIGNED_IN_AGAIN", "DID_NOT_FINISH", "ACCOUNT_MOVED"]
    assert [run.name for run in menubar.ReloginRun] == _RUNS


# --- what the notice at the end says --------------------------------------------------

def _relogin_notice(
    result, *, names_only=True, num="1", alias="Mon", email="mon@example.com", org="", by_now=None, **end
):
    """The notice for a click on account ``num``, when the menu holds the accounts
    ``by_now`` at the tick (None: the one of the click, still in its slot)."""
    (clicked,) = _relogin_rows(_login_row(num, 6 * _DAY, email=email, org=org))
    accts = [_login_row(num, 6 * _DAY, alias=alias, email=email, org=org)] if by_now is None else by_now
    return menubar.relogin_notice(
        menubar.ReloginEnd(menubar.ReloginResult[result], **end), clicked,
        menubar._adapt_snapshot(_FakeSnap(accts)), names_only=names_only, now=_NOW,
    )


_AGAIN = "Click the account again to do it in a Terminal window."


@pytest.mark.parametrize("names_only, alias, account", [
    (True, "Mon", "Mon"),
    (False, "Mon", "Mon (mon@example.com)"),  # one space: the name stands in a sentence
    (True, None, "mon@example.com"),   # no alias: its address is its name, as in the rows
    (False, None, "mon@example.com"),
])
def test_the_notices_of_a_background_sign_in(names_only, alias, account):
    how = {"names_only": names_only, "alias": alias}
    assert _relogin_notice("SIGNED_IN_AGAIN", ends_at=_NOW + 27 * _DAY + 23 * _HOUR, **how) == (
        f"{account} is signed in again",
        "The sign-in lasts 27d 23h. You can close its browser window.",
    )
    for run, message in [
        ("STOPPED", f"It was stopped. {_AGAIN}"),
        ("TIMED_OUT", f"It took longer than 30 minutes. {_AGAIN}"),
        ("NOT_STARTED", f"The helper could not be started. {_AGAIN}"),
        ("ENDED", _AGAIN),
    ]:
        assert _relogin_notice("DID_NOT_FINISH", reason=menubar.ReloginRun[run], **how) == (
            f"The sign-in of {account} did not finish", message,
        )
    # By its number: the account it was is no longer there to be named.
    assert _relogin_notice("ACCOUNT_MOVED", **how) == (
        "The sign-in of account 1 did not finish",
        "The account was removed or moved while it ran.",
    )


_OTHER = _login_row("1", 20 * _DAY, alias="Tue", email="tue@example.com", org="org-a")


@pytest.mark.parametrize("names_only, name", [(True, "Mon"), (False, "Mon (mon@example.com)")])
@pytest.mark.parametrize("by_now", [
    [_OTHER, _login_row("4", 6 * _DAY, alias="Mon", email="mon@example.com", org="org-a")],
    # Its address is in its old slot too, in another organization: that is another account.
    [
        _login_row("1", 6 * _DAY, alias="Wed", email="mon@example.com", org="org-b"),
        _login_row("4", 6 * _DAY, alias="Mon", email="mon@example.com", org="org-a"),
    ],
], ids=["another address in its slot", "its address in another organization"])
def test_a_notice_names_an_account_that_changed_its_slot_as_its_row_does(by_now, names_only, name):
    how = {"org": "org-a", "by_now": by_now, "names_only": names_only}
    subtitle, _message = _relogin_notice("SIGNED_IN_AGAIN", ends_at=_NOW + _DAY, **how)
    assert subtitle == f"{name} is signed in again"
    subtitle, _message = _relogin_notice("DID_NOT_FINISH", reason=menubar.ReloginRun.ENDED, **how)
    assert subtitle == f"The sign-in of {name} did not finish"


@pytest.mark.parametrize("names_only", [True, False])
@pytest.mark.parametrize("by_now", [
    [], [_OTHER], [_login_row("1", 6 * _DAY, alias="Wed", email="mon@example.com", org="org-b")],
], ids=["no account", "another address in its slot", "its address in another organization"])
def test_a_notice_names_an_account_the_menu_does_not_hold_by_its_number_alone(by_now, names_only):
    how = {"org": "org-a", "by_now": by_now, "names_only": names_only}
    assert _relogin_notice("SIGNED_IN_AGAIN", ends_at=_NOW + 27 * _DAY + 23 * _HOUR, **how) == (
        "Account 1 is signed in again", "The sign-in lasts 27d 23h. You can close its browser window.",
    )
    for reason, said in [
        ("STOPPED", "It was stopped. "), ("TIMED_OUT", "It took longer than 30 minutes. "),
        ("NOT_STARTED", "The helper could not be started. "), ("ENDED", ""),
    ]:
        assert _relogin_notice("DID_NOT_FINISH", reason=menubar.ReloginRun[reason], **how) == (
            "The sign-in of account 1 did not finish", f"{said}{_AGAIN}",
        )
    assert _relogin_notice("ACCOUNT_MOVED", **how) == (
        "The sign-in of account 1 did not finish", "The account was removed or moved while it ran.",
    )


@pytest.mark.parametrize("names_only", [True, False])
@pytest.mark.parametrize("first, second", [(None, "Wed"), ("Mon", "Wed"), ("Mon", None)])
@pytest.mark.parametrize("nums, clicked", [(("1", "3"), "1"), (("1", "3"), "3"), (("3", "4"), "1")], ids=[
    "in its slot, listed first, and another", "in its slot, listed second, and another", "in two others",
])
def test_a_notice_names_an_account_in_two_slots_as_the_clicked_row_does_while_it_is_there(
    nums, clicked, first, second, names_only
):
    # A roster edited by hand can hold one account twice. What the person
    # clicked is a row; with that row gone, either of the others could be meant.
    # A row with no name of its own shows its address, whatever the other one's name is.
    aliases = {nums[0]: first, nums[1]: second}
    by_now = [_login_row(n, 6 * _DAY, alias=aliases[n], email="mon@example.com", org="org-a") for n in nums]
    how = {"num": clicked, "org": "org-a", "by_now": by_now, "names_only": names_only}
    rows = {row.num: row.account.split()[1:] for row in _relogin_rows(*by_now, names_only=names_only)}
    name = " ".join(rows[clicked]) if clicked in rows else None
    subtitle, _message = _relogin_notice("SIGNED_IN_AGAIN", ends_at=_NOW + _DAY, **how)
    assert subtitle == f"{name or 'Account 1'} is signed in again"
    subtitle, _message = _relogin_notice("DID_NOT_FINISH", reason=menubar.ReloginRun.ENDED, **how)
    assert subtitle == f"The sign-in of {name or 'account 1'} did not finish"


@pytest.mark.parametrize("nums, clicked, name", [
    (("1", "3"), "1", "in slot 1"),  # still in the slot that was clicked, whoever else has its address,
    (("1", "3"), "3", "in slot 3"),  # and whichever of the two is listed first
    (("3",), "1", "in slot 3"),
    (("3", "4"), "1", "Account 1"),  # either could be the one
])
def test_a_notice_for_an_account_known_by_its_address_alone_names_one_that_fits_for_certain(nums, clicked, name):
    (clicked,) = _relogin_rows(_login_row(clicked, 6 * _DAY, email="mon@example.com"))
    accts = [_login_row(n, 6 * _DAY, alias=f"in slot {n}", email="mon@example.com", org=f"org-{n}") for n in nums]
    subtitle, _message = menubar.relogin_notice(
        menubar.ReloginEnd(menubar.ReloginResult.SIGNED_IN_AGAIN, ends_at=_NOW + _DAY), replace(clicked, org=None),
        menubar._adapt_snapshot(_FakeSnap(accts)), names_only=True, now=_NOW,
    )
    assert subtitle == f"{name} is signed in again"


@pytest.mark.parametrize("left, shown", [
    (27 * _DAY + 23 * _HOUR + 59 * 60, "27d 23h"), (5 * _HOUR + 12 * 60, "5h 12m"), (45 * 60, "45m"),
])
def test_a_notice_says_the_time_as_the_rows_do(left, shown):
    _subtitle, message = _relogin_notice("SIGNED_IN_AGAIN", ends_at=_NOW + left)
    assert message == f"The sign-in lasts {shown}. You can close its browser window."
    assert _relogin_rows(_login_row("1", left))[0].time == shown


@pytest.mark.parametrize("alias, email, account", [
    ("Mon\tday\r\n\x1b\u2028work", "fri\n@example.com", "Mon day work (fri @example.com)"),
    ("Mon   day \t work", "fri@example.com", "Mon day work (fri@example.com)"),  # spaces of the name's own
])
def test_a_notice_names_the_account_on_one_line_with_single_spaces(alias, email, account):
    how = {"alias": alias, "email": email, "names_only": False}
    subtitle, _message = _relogin_notice("SIGNED_IN_AGAIN", ends_at=_NOW + _DAY, **how)
    assert subtitle == f"{account} is signed in again"
    subtitle, _message = _relogin_notice("DID_NOT_FINISH", reason=menubar.ReloginRun.STOPPED, **how)
    assert subtitle == f"The sign-in of {account} did not finish"
    # The row's own words, but for the spaces: a menu's columns keep theirs.
    (row,) = _relogin_rows(_login_row("4", 20 * _DAY, alias=alias, email=email), names_only=False)
    assert "  (" in row.account and row.account.split()[1:] == account.split()


def test_the_notices_carry_no_long_dash():
    texts = [_relogin_notice("SIGNED_IN_AGAIN", ends_at=_NOW + _DAY), _relogin_notice("ACCOUNT_MOVED")] + [
        _relogin_notice("DID_NOT_FINISH", reason=run) for run in menubar.ReloginRun
    ]
    assert all(ord(ch) < 128 for text in texts for part in text for ch in part)


# --- the helper in the background: one run at a time ----------------------------------
#
# Two kinds of test. With a stand-in for the process (``_Child``) they pin what
# the run does and in which order, on every system. With a real process, a small
# program the test writes, they pin what the system makes of it.

_ROW = menubar.ReloginRow(
    num="2", email="b@example.com", org="", account="2  Wed", time="needed", spoken="2  Wed, re-login needed", due=True
)
_HELPER = "/opt/my tools/renew-login"
_SESSIONS = hasattr(os, "setsid")  # a process can be given a session, and with it a group, of its own
needs_sessions = pytest.mark.skipif(not _SESSIONS, reason="needs sessions, process groups and a terminate signal")


class _Child:
    """The helper's process: it ends by itself with ``status``, or when it is sent a signal of ``ends_on``."""

    pid = 4242

    def __init__(self, status=None, ends_on=("terminate", "kill")):
        self.returncode, self._ends_on = status, ends_on
        self.seen = []  # ("terminate" | "kill", pid) and ("wait", seconds), in their order

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            self.seen.append(("wait", timeout))
            raise subprocess.TimeoutExpired("the helper", timeout)
        return self.returncode

    def signalled(self, pid, *, kill):
        name = "kill" if kill else "terminate"
        self.seen.append((name, pid))
        if name in self._ends_on:
            self.returncode = {"terminate": -15, "kill": -9}[name]


def _nothing_new(_row):
    """What the store says of an account that is still in its slot, whose login carries no time."""
    return LoginExpiry(held=True)


def _run_with(child, **how):
    """A run object whose helper is ``child``, and the worker threads it asked for."""
    threads = _ManualThreads()
    how = {
        "look": _nothing_new, "start_process": lambda _argv: child, "signal_process": child.signalled,
        "start_thread": threads, "now": lambda: _NOW, "poll": 0, **how,
    }
    return menubar.BackgroundRelogin(logging.getLogger("claude-swap"), **how), threads


def _over(runs, threads, *, before=None, stopped=False):
    """The end of one whole run of account 2."""
    assert runs.start(_ROW, [_HELPER, "2"], before) is True
    if stopped:
        runs.stop(_ROW)
    threads.run_all()
    done = runs.take()
    assert done.row is _ROW
    return done.end


def _did_not_finish(run):
    return menubar.ReloginEnd(menubar.ReloginResult.DID_NOT_FINISH, reason=menubar.ReloginRun[run])


def test_a_background_run_is_the_helpers_command_on_a_thread_of_its_own():
    started = []
    child = _Child(status=0)
    runs, threads = _run_with(child, start_process=lambda argv: started.append(argv) or child)
    assert runs.start(_ROW, [_HELPER, "2"], None) is True
    assert started == [] and runs.take() is None  # the click has returned, and nothing ran on its thread
    threads.run_all()
    assert started == [[_HELPER, "2"]]
    assert runs.take() == menubar.ReloginDone(_ROW, _did_not_finish("ENDED"))
    assert runs.take() is None  # told once


def test_a_second_start_while_one_runs_starts_no_process():
    started = []
    child = _Child(status=0)
    runs, threads = _run_with(child, start_process=lambda argv: started.append(argv) or child)
    other = replace(_ROW, num="3", email="c@example.com")
    assert runs.start(_ROW, [_HELPER, "2"], None) is True
    assert runs.start(other, [_HELPER, "3"], None) is False  # before its process is there,
    threads.run_all()
    assert runs.start(other, [_HELPER, "3"], None) is False  # and until its end was told
    assert threads.targets == [] and started == [[_HELPER, "2"]]
    assert runs.take().row is _ROW
    assert runs.start(other, [_HELPER, "3"], None) is True
    threads.run_all()
    assert started == [[_HELPER, "2"], [_HELPER, "3"]] and runs.take().row is other


def test_the_run_object_says_which_account_is_being_signed_in_until_its_end_was_taken():
    child = _Child(status=0)
    runs, threads = _run_with(child)
    assert runs.running is None
    runs.start(_ROW, [_HELPER, "2"], None)
    assert runs.running is _ROW
    runs.start(replace(_ROW, num="3"), [_HELPER, "3"], None)  # refused, and it changes nothing
    assert runs.running is _ROW
    assert runs.ended is None
    threads.run_all()
    end = runs.ended
    assert end is not None and runs.running is _ROW  # it has ended, and nobody was told: a look does not take it
    assert runs.start(replace(_ROW, num="3"), [_HELPER, "3"], None) is False
    assert runs.take() is end
    assert runs.running is None and runs.ended is None


def test_a_stop_as_soon_as_an_account_is_being_signed_in_ends_the_run():
    # The thread of the start is held before the worker is there, and another
    # one sees the running sign-in and stops it.
    child, threads = _Child(), []

    def start_thread(target):
        assert runs.running is _ROW
        runs.stop(_ROW)
        threads.append(target)

    runs, _threads = _run_with(child, start_thread=start_thread)
    runs.start(_ROW, [_HELPER, "2"], None)
    assert runs.stopping is True
    threads.pop()()
    assert runs.take().end == _did_not_finish("STOPPED")
    assert child.seen == [("terminate", 4242)]


_LATER, _SAME = _NOW + 27 * _DAY, _NOW + 6 * _DAY


@pytest.mark.parametrize("how, reason, status", [
    ("status 0", "ENDED", 0), ("status 3", "ENDED", 3), ("a stop", "STOPPED", -15), ("the limit", "TIMED_OUT", -15),
    ("no start", "NOT_STARTED", "OSError (errno 8)"), ("no thread", "NOT_STARTED", "RuntimeError"),
])
@pytest.mark.parametrize("held, before, after, result", [
    (True, _SAME, _LATER, "SIGNED_IN_AGAIN"),
    (True, None, _LATER, "SIGNED_IN_AGAIN"),
    (True, _SAME, _SAME, "DID_NOT_FINISH"),
    (True, _NOW - 90, _NOW - 60, "DID_NOT_FINISH"),  # later than it was, and over all the same
    (True, _SAME, None, "DID_NOT_FINISH"),
    (False, _SAME, _LATER, "ACCOUNT_MOVED"),
])
def test_the_store_says_how_a_background_run_ended(caplog, held, before, after, result, how, reason, status):
    # Whatever the helper's exit status was, and however the run itself went.
    caplog.set_level(logging.DEBUG, logger="claude-swap")
    child, asked = _Child(status if reason == "ENDED" else None), []

    def look(row):
        # Whatever the login of the account that is there says, when that is another one.
        assert child.returncode is not None or reason == "NOT_STARTED"  # it had ended by then
        return asked.append(row) or LoginExpiry(held=held, expires_at=after)

    def refuse(_argv):
        raise OSError(8, "Exec format error", _HELPER)

    def no_threads(_target):
        raise RuntimeError("can't start new thread")

    extra = {
        "the limit": {"limit": 0}, "no start": {"start_process": refuse}, "no thread": {"start_thread": no_threads},
    }.get(how, {})
    runs, threads = _run_with(child, look=look, **extra)
    assert _over(runs, threads, before=before, stopped=reason == "STOPPED") == menubar.ReloginEnd(
        menubar.ReloginResult[result],
        reason=menubar.ReloginRun[reason] if result == "DID_NOT_FINISH" else None,
        ends_at=after if result == "SIGNED_IN_AGAIN" else None,
    )
    assert asked == [_ROW]  # one look: the slot's holder and the time are of one moment
    said = [(r.levelname, r.getMessage()) for r in caplog.records]
    if reason == "NOT_STARTED":
        assert said == [("WARNING", f"The re-login helper of account 2 could not be started: {status}")]
    else:
        assert said == [("INFO", f"The re-login helper of account 2 ended with status {status}")]


def test_the_limit_of_a_run_is_thirty_minutes_and_the_wait_after_the_terminate_signal_twenty_seconds():
    clock = iter([100.0, 100.0, 100.0 + 1799, 100.0 + 1800])
    child = _Child(ends_on=("kill",))
    runs, threads = _run_with(child, clock=lambda: next(clock))
    assert _over(runs, threads) == _did_not_finish("TIMED_OUT")
    assert next(clock, None) is None  # premise: it was asked until the thirty minutes were over
    assert child.seen == [("terminate", 4242), ("wait", 20), ("kill", 4242)]


@pytest.mark.parametrize("ends_on, seen", [
    (("terminate", "kill"), [("terminate", 4242)]),  # one that ends in time gets no kill
    (("kill",), [("terminate", 4242), ("wait", 5), ("kill", 4242)]),
    ((), [("terminate", 4242), ("wait", 5), ("kill", 4242), ("wait", 5)]),  # nothing more can be done
])
def test_a_stop_is_the_terminate_signal_then_a_wait_then_the_kill_signal(ends_on, seen):
    child = _Child(ends_on=ends_on)
    runs, threads = _run_with(child, stop_wait=5)
    assert _over(runs, threads, stopped=True) == _did_not_finish("STOPPED")
    assert child.seen == seen


@pytest.mark.parametrize("early", ["a stop", "the limit"])
def test_a_helper_that_has_ended_by_itself_when_it_is_to_be_ended_early_is_not_signalled(caplog, early):
    # It ends between the look that found it running and the wake for the stop or the limit.
    caplog.set_level(logging.INFO, logger="claude-swap")
    child = _Child()

    def poll():
        found, child.returncode = child.returncode, 3
        return found

    child.poll = poll
    runs, threads = _run_with(child, **({} if early == "a stop" else {"limit": 0}))
    assert _over(runs, threads, stopped=early == "a stop") == _did_not_finish("ENDED")
    assert child.seen == []
    assert caplog.messages == ["The re-login helper of account 2 ended with status 3"]


@pytest.mark.parametrize("error", [RuntimeError("no"), OSError(errno.EINVAL, "Invalid argument"), AttributeError("no")])
@pytest.mark.parametrize("ends_on, seen, status", [
    (("terminate", "kill"), [("terminate", 4242)], "status -15"),  # the call raised, and the signal arrived all the same
    (("kill",), [("terminate", 4242), ("wait", 5), ("kill", 4242)], "status -9"),
    ((), [("terminate", 4242), ("wait", 5), ("kill", 4242), ("wait", 5)], "no status"),
])
def test_an_error_of_a_signal_call_does_not_end_the_wait_for_the_helper(caplog, error, ends_on, seen, status):
    caplog.set_level(logging.INFO, logger="claude-swap")
    child = _Child(ends_on=ends_on)

    def signal_process(pid, *, kill):
        child.signalled(pid, kill=kill)
        raise error

    runs, threads = _run_with(child, signal_process=signal_process, stop_wait=5)
    assert _over(runs, threads, stopped=True) == _did_not_finish("STOPPED")
    assert child.seen == seen
    signals = len([name for name, _value in seen if name != "wait"])
    failed = ("WARNING", f"The re-login helper of account 2 could not be signalled: {type(error).__name__}")
    ended = ("INFO", f"The re-login helper of account 2 ended with {status}")
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [failed] * signals + [ended]


@pytest.mark.parametrize("refused, seen, status", [
    ("terminate", [("terminate", 4242), ("wait", 5), ("kill", 4242)], "status -9"),
    ("kill", [("terminate", 4242), ("wait", 5), ("kill", 4242), ("wait", 5)], "no status"),
])
@pytest.mark.parametrize("error, news", [
    # The system's two answers for a helper that has already ended.
    (ProcessLookupError(errno.ESRCH, "No such process"), None),
    (PermissionError(errno.EPERM, "Operation not permitted"), None),
    # Any other says why a helper may still be there.
    (OSError(errno.EINVAL, "Invalid argument"), "OSError"),
    (InterruptedError(errno.EINTR, "Interrupted system call"), "InterruptedError"),
    (RuntimeError("no"), "RuntimeError"),
])
def test_a_signal_the_system_refuses_is_told_once_unless_it_says_that_the_helper_has_ended(
    relogin_log, monkeypatch, error, news, refused, seen, status
):
    # The module's own signal function, with stand-ins for the system's calls:
    # Windows has no group to signal and no kill signal, and gets those too.
    child = _Child(ends_on=("kill",) if refused == "terminate" else ())

    def call(name):
        def called(pid, _sig):
            child.signalled(pid, kill=name == "kill")
            if name == refused:
                raise error
        return called

    monkeypatch.setattr(os, "kill", call("terminate"))
    monkeypatch.setattr(os, "killpg", call("kill"), raising=False)
    monkeypatch.setattr(signal, "SIGKILL", getattr(signal, "SIGKILL", 9), raising=False)
    runs, threads = _run_with(child, signal_process=None, stop_wait=5)
    assert _over(runs, threads, stopped=True) == _did_not_finish("STOPPED")
    assert child.seen == seen  # it was waited for as after any other signal
    told = [("WARNING", f"The re-login helper of account 2 could not be signalled: {news}")] if news else []
    assert [(r.levelname, r.getMessage()) for r in relogin_log.records] == [
        *told, ("INFO", f"The re-login helper of account 2 ended with {status}"),
    ]


@pytest.mark.parametrize("held, after, end", [
    (True, _LATER, menubar.ReloginEnd(menubar.ReloginResult.SIGNED_IN_AGAIN, ends_at=_LATER)),
    (True, _SAME, menubar.ReloginEnd(menubar.ReloginResult.DID_NOT_FINISH, reason=menubar.ReloginRun.TIMED_OUT)),
    (False, None, menubar.ReloginEnd(menubar.ReloginResult.ACCOUNT_MOVED)),
])
def test_a_helper_that_is_still_there_after_both_waits_is_given_up_and_judged_as_any_other(caplog, held, after, end):
    # Rows that say "signing in" for the life of the app would be worse.
    caplog.set_level(logging.INFO, logger="claude-swap")
    child = _Child(ends_on=())
    runs, threads = _run_with(
        child, limit=0, stop_wait=5, look=lambda _row: LoginExpiry(held=held, expires_at=after)
    )
    assert _over(runs, threads, before=_SAME) == end
    assert child.returncode is None  # premise: it still runs
    assert caplog.messages == ["The re-login helper of account 2 ended with no status"]
    assert runs.start(_ROW, [_HELPER, "2"], None) is True  # and the next click can start one


def test_a_second_stop_does_nothing():
    child = _Child(ends_on=("kill",))
    runs, threads = _run_with(child, stop_wait=5)
    child.wait, wait = lambda timeout: runs.stop(_ROW) or wait(timeout), child.wait  # during the wait of the first
    assert runs.start(_ROW, [_HELPER, "2"], None) and runs.stopping is False
    runs.stop(_ROW)
    runs.stop(_ROW)
    assert runs.stopping is True
    threads.run_all()
    assert child.seen == [("terminate", 4242), ("wait", 5), ("kill", 4242)]
    assert runs.stopping is True  # until its end was told
    assert runs.take().end == _did_not_finish("STOPPED")
    assert runs.stopping is False
    runs.stop(_ROW)  # and with none running there is nothing to stop
    assert runs.stopping is False
    child.returncode = None
    assert runs.start(_ROW, [_HELPER, "2"], None) and runs.stopping is False


def test_a_stop_is_for_the_run_it_names_and_for_no_other():
    # A run is told by its row, the object and not what it says: the next run
    # of the same account can have one that reads the same.
    runs, _threads = _run_with(_Child())
    assert runs.start(_ROW, [_HELPER, "2"], None)
    for of_another in (replace(_ROW, num="3"), replace(_ROW)):
        runs.stop(of_another)
        assert runs.stopping is False
    runs.stop(_ROW)
    assert runs.stopping is True


def test_a_stop_during_the_wait_after_the_limit_leaves_the_limits_reason():
    child = _Child(ends_on=("kill",))
    runs, threads = _run_with(child, limit=0, stop_wait=5)
    child.wait, wait = lambda timeout: runs.stop(_ROW) or wait(timeout), child.wait
    assert _over(runs, threads) == _did_not_finish("TIMED_OUT")
    assert child.seen == [("terminate", 4242), ("wait", 5), ("kill", 4242)]


def test_a_working_directory_that_is_gone_refuses_the_start(monkeypatch, caplog):
    # As it does for the Terminal window (``_open_from_here``).
    monkeypatch.setattr(menubar, "dashboard_cwd", lambda: None)
    runs, threads = _run_with(_Child(), start_process=lambda _argv: pytest.fail("a process was started"))
    assert _over(runs, threads) == _did_not_finish("NOT_STARTED")
    assert caplog.messages == [f"The re-login helper of account 2 could not be started: {menubar.DASHBOARD_CWD_GONE}"]


def test_a_run_whose_thread_cannot_start_has_an_end_all_the_same(caplog):
    # How it ended is the store's to say, as for every other run (above).
    def no_threads(_target):
        raise RuntimeError("can't start new thread")

    runs, _threads = _run_with(
        _Child(), start_thread=no_threads, start_process=lambda _argv: pytest.fail("a process was started")
    )
    assert runs.start(_ROW, [_HELPER, "2"], None) is True
    assert runs.take() == menubar.ReloginDone(_ROW, _did_not_finish("NOT_STARTED"))
    assert caplog.messages == ["The re-login helper of account 2 could not be started: RuntimeError"]


def test_a_run_whose_thread_cannot_start_has_its_end_before_the_line_about_it_is_written(monkeypatch):
    # Else a log that raises would leave the run held with no end, and no click could start another.
    threads, refusals = _ManualThreads(), [RuntimeError("can't start new thread")]
    at_the_line = []  # the end of the run, as it was when the line was to be written

    def start_thread(target):
        if refusals:
            raise refusals.pop()
        threads(target)

    def warning(*_args):
        at_the_line.append(runs.ended)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(logging.getLogger("claude-swap"), "warning", warning)
    runs, _threads = _run_with(_Child(status=0), start_thread=start_thread)
    with pytest.raises(OSError, match="No space left on device"):  # the one who asked for the start gets it
        runs.start(_ROW, [_HELPER, "2"], None)
    assert at_the_line == [menubar.ReloginDone(_ROW, _did_not_finish("NOT_STARTED"))]
    assert runs.running is _ROW
    assert runs.take() == menubar.ReloginDone(_ROW, _did_not_finish("NOT_STARTED"))
    assert _over(runs, threads) == _did_not_finish("ENDED")  # and the next start is a run as any other


def test_a_store_that_cannot_be_read_at_the_end_shows_no_new_sign_in(caplog):
    # Nor does it show that the account moved. The error's own words can quote what was read.
    def torn(_row):
        raise ClaudeSwitchError("b@example.com could not be read")

    caplog.set_level(logging.DEBUG, logger="claude-swap")
    runs, threads = _run_with(_Child(status=0), look=torn)
    assert _over(runs, threads, before=_SAME) == _did_not_finish("ENDED")
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("INFO", "The re-login helper of account 2 ended with status 0"),
        ("DEBUG", "How the sign-in of account 2 ended could not be read: ClaudeSwitchError"),
    ]


@pytest.mark.parametrize("after, end", [
    (_SAME, menubar.ReloginEnd(menubar.ReloginResult.DID_NOT_FINISH, reason=menubar.ReloginRun.ENDED)),
    (_LATER, menubar.ReloginEnd(menubar.ReloginResult.SIGNED_IN_AGAIN, ends_at=_LATER)),  # the store decides here too
])
def test_a_run_that_fails_in_an_unforeseen_way_still_ends(caplog, after, end):
    # Without an end the menu would say "signing in" until the app is quit.
    def broken():
        raise RuntimeError("no such process")

    caplog.set_level(logging.INFO, logger="claude-swap")
    child = _Child()
    child.poll = broken
    runs, threads = _run_with(child, look=lambda _row: LoginExpiry(held=True, expires_at=after))
    assert _over(runs, threads, before=_SAME) == end
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("WARNING", "The background sign-in of account 2 stopped unexpectedly: RuntimeError"),
        ("INFO", "The re-login helper of account 2 ended with status -15"),  # it was ended: see below
    ]


# No helper is left unwatched: the next run could start beside it. Below, a call
# of the run's, or on its helper, raises whenever it is made while the helper lives.

_each_way_it_ends = pytest.mark.parametrize("ends_on, steps, status", [
    (("terminate", "kill"), [("terminate", 4242)], "status -15"),
    (("kill",), [("terminate", 4242), ("wait", 5), ("kill", 4242)], "status -9"),
    ((), [("terminate", 4242), ("wait", 5), ("kill", 4242), ("wait", 5)], "no status"),  # each step once, and no more
], ids=["on the terminate signal", "on the kill signal", "on neither"])


def _end_step_by_step(child, *, stopped, wait_fails=False, **how):
    """The end of a whole run whose helper is ``child``; its steps, the look at the store too, are in ``child.seen``.

    At each step a tick comes, and a click for another account: no run starts
    for it. With ``wait_fails`` a wait raises, and not because its time ran out.
    """
    wait, started = child.wait, []

    def failing_wait(timeout):
        with contextlib.suppress(subprocess.TimeoutExpired):
            return wait(timeout)
        raise OSError(errno.EIO, "no answer")

    def a_tick_and_a_click():
        runs.take()
        started.append(runs.start(replace(_ROW, num="3"), [_HELPER, "3"], None))

    def signal_process(pid, *, kill):
        a_tick_and_a_click()
        child.signalled(pid, kill=kill)

    def look(_row):
        a_tick_and_a_click()
        child.seen.append("the store")
        return LoginExpiry(held=True)

    if wait_fails:
        child.wait = failing_wait
    runs, threads = _run_with(child, look=look, signal_process=signal_process, stop_wait=5, **how)
    end = _over(runs, threads, stopped=stopped)
    assert not any(started)
    return end


@_each_way_it_ends
def test_an_error_of_the_wait_for_a_helper_counts_as_not_ended_yet(caplog, ends_on, steps, status):
    # The next step follows, as after a wait whose time ran out.
    caplog.set_level(logging.DEBUG, logger="claude-swap")
    child = _Child(ends_on=ends_on)
    assert _end_step_by_step(child, stopped=True, wait_fails=True) == _did_not_finish("STOPPED")
    assert child.seen == [*steps, "the store"]
    assert caplog.messages == [f"The re-login helper of account 2 ended with {status}"]


@pytest.mark.parametrize("status", [0, -15])
def test_a_wait_that_fails_with_the_status_of_the_helper_known_is_the_last_step(caplog, status):
    # The helper was waited for by then: its number can be another process's.
    caplog.set_level(logging.DEBUG, logger="claude-swap")
    child = _Child(ends_on=())

    def wait(timeout):
        child.seen.append(("wait", timeout))
        child.returncode = status
        raise OSError(errno.EIO, "no answer")

    child.wait = wait
    assert _end_step_by_step(child, stopped=True) == _did_not_finish("STOPPED")
    assert child.seen == [("terminate", 4242), ("wait", 5), "the store"]
    assert caplog.messages == [f"The re-login helper of account 2 ended with status {status}"]


@_each_way_it_ends
@pytest.mark.parametrize("wait_fails", [False, True])
@pytest.mark.parametrize("call, answers, stopped", [
    pytest.param("poll", [], False, id="at the first look at it"),
    pytest.param("clock", [100.0], False, id="at the clock"),  # the first answer is for the thirty minutes
    pytest.param("poll", [None], True, id="at the look before a stop"),
])
def test_a_run_that_fails_once_its_helper_was_started_ends_it_as_a_stop_does(
    caplog, ends_on, steps, status, wait_fails, call, answers, stopped
):
    caplog.set_level(logging.DEBUG, logger="claude-swap")
    child, left = _Child(ends_on=ends_on), iter(answers)

    def fails():
        for answer in left:
            return answer
        raise RuntimeError("no answer")

    if call == "poll":
        child.poll = fails
    how = {"clock": fails} if call == "clock" else {}
    # Its reason is that of a run which ended by itself: what failed is no stop.
    end = _end_step_by_step(child, stopped=stopped, wait_fails=wait_fails, **how)
    assert end == _did_not_finish("ENDED")
    assert child.seen == [*steps, "the store"]
    assert caplog.messages == [
        "The background sign-in of account 2 stopped unexpectedly: RuntimeError",
        f"The re-login helper of account 2 ended with {status}",
    ]


@pytest.mark.parametrize("status", [0, 3])
def test_a_run_that_fails_when_its_helper_has_ended_sends_no_signal(caplog, status):
    # It was waited for by then: its number can be another process's.
    caplog.set_level(logging.DEBUG, logger="claude-swap")
    child = _Child()

    def poll():
        child.returncode = status
        raise RuntimeError("no answer")

    child.poll = poll
    assert _end_step_by_step(child, stopped=False) == _did_not_finish("ENDED")
    assert child.seen == ["the store"]
    assert caplog.messages == [
        "The background sign-in of account 2 stopped unexpectedly: RuntimeError",
        f"The re-login helper of account 2 ended with status {status}",
    ]


def test_a_run_that_fails_ends_its_helper_before_the_line_about_it_is_written(monkeypatch):
    # So a log that raises, for that line and for the one about its own error, keeps nobody from ending the helper.
    child = _Child(ends_on=("kill",))

    def poll():
        raise RuntimeError("no answer")

    def warning(*_args):
        child.seen.append("a line")
        raise OSError(errno.ENOSPC, "No space left on device")

    child.poll = poll
    monkeypatch.setattr(logging.getLogger("claude-swap"), "warning", warning)
    runs, threads = _run_with(child, stop_wait=5)
    assert runs.start(_ROW, [_HELPER, "2"], None) is True
    with pytest.raises(OSError, match="No space left on device"):  # it ends the worker
        threads.run_all()
    assert child.seen == [("terminate", 4242), ("wait", 5), ("kill", 4242), "a line", "a line"]
    assert runs.take() == menubar.ReloginDone(_ROW, _did_not_finish("ENDED"))  # the run has its end all the same


@pytest.mark.parametrize("ended_by", ["a stop", "the limit", "a run that fails"])
def test_a_signal_that_could_not_be_sent_is_told_once_every_step_was_tried(monkeypatch, ended_by):
    # The same rule for the lines about the signals: a log that raises comes in
    # between no two steps, and it has none of them tried a second time.
    child = _Child(ends_on=())

    def poll():
        raise RuntimeError("no answer")

    def signal_process(pid, *, kill):
        child.signalled(pid, kill=kill)
        raise RuntimeError("no signal")

    def warning(*_args):
        child.seen.append("a line")
        raise OSError(errno.ENOSPC, "No space left on device")

    if ended_by == "a run that fails":
        child.poll = poll
    monkeypatch.setattr(logging.getLogger("claude-swap"), "warning", warning)
    how = {"limit": 0} if ended_by == "the limit" else {}
    runs, threads = _run_with(child, signal_process=signal_process, stop_wait=5, **how)
    assert runs.start(_ROW, [_HELPER, "2"], None) is True
    if ended_by == "a stop":
        runs.stop(_ROW)
    with pytest.raises(OSError, match="No space left on device"):
        threads.run_all()
    assert child.seen[:4] == [("terminate", 4242), ("wait", 5), ("kill", 4242), ("wait", 5)]
    assert set(child.seen[4:]) == {"a line"}
    assert runs.take() == menubar.ReloginDone(_ROW, _did_not_finish("ENDED"))


# The stand-in programs of the real runs: a helper, a child that a helper starts,
# and a menu bar. Each is a file in the test's folder, and leaves its notes there.
#
# A test that failed can leave any of them, at any moment. It has the ``Popen``
# of those it started itself and of no other, and a signal to a number can reach
# a stranger. So each can be told to end through the folder: it ends by itself
# once the stop file ``the-test-is-over`` is there, and after a minute anyway.
#
# Whether one has ended is asked of a lock on a file of the folder, which it
# holds for as long as it lives (``_holder_has_ended``). One that another
# stand-in starts is given a lock that was taken before the start: it is never
# there without one, and the end of the test cannot overlook it.
#
# The first line of a file cannot name an interpreter whose path holds a space.
# So the shell reads it, and hands the same file to Python in its place: to the
# shell the second line is a command, and to Python it is a text.
_STAND_IN = """\
#!/bin/sh
''''exec {python} "$0" "$@" # '''
import json, os, signal, stat, subprocess, sys, time

FOLDER = os.path.dirname(os.path.abspath(__file__))
ENDS_AT = time.monotonic() + 60

def note(name, value=True):
    path = os.path.join(FOLDER, name)
    with open(path + ".part", "w", encoding="utf-8") as f:
        json.dump(value, f)
    os.replace(path + ".part", path)

def is_there(name):
    return os.path.exists(os.path.join(FOLDER, name))

def wait(until=lambda: False, looks=True):
    # The program ends here when the test is over before ``until()`` holds, or its own minute is.
    # Without ``looks`` it does not see that the test is over: a signal is what ends it in time.
    while not until():
        if looks and is_there("the-test-is-over") or time.monotonic() > ENDS_AT:
            sys.exit(0)
        time.sleep(0.01)

def hold(name):
    lock = open(os.path.join(FOLDER, name), "w")
    if sys.platform == "win32":
        import msvcrt
        msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
    else:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX)
    return lock

"""
_HELPER_PROGRAM = _STAND_IN + """\
if sys.argv[1] == "a child":  # of another helper, which holds a lock for it (``child``)
    wait(lambda: is_there("signalled"))
    note("the-child-answers")
    wait()
its_own_lock = hold("renew-login.lock")

def child():
    lock = hold("child.lock")
    started = subprocess.Popen([sys.executable, __file__, "a child"], pass_fds=[lock.fileno()])
    lock.close()  # the child has it now, and it alone
    return started

"""
_WAITS = """\
note("ready")
wait()
"""
# Only a signal ends this one in time: it never looks whether the test is over.
_NEVER_LOOKS = """\
note("ready")
wait(looks=False)
"""

# Every system says of its null device that it is a character device, which a
# file and a pipe are not. POSIX also says which device it is.
_REPORTS = """\
null = os.stat(os.devnull)
note("report", {
    "argv": sys.argv[1:],
    "stdin": sys.stdin.read(),
    "null": [
        os.path.samestat(os.fstat(fd), null) and stat.S_ISCHR(os.fstat(fd).st_mode) for fd in (0, 1, 2)
    ],
    "leads": [os.getsid(0), os.getpgrp()] == [os.getpid()] * 2 if hasattr(os, "setsid") else None,
    "env": {k: os.environ.get(k) for k in ("CSWAP_TEST_MARK", "CLAUDE_CONFIG_DIR", "HOME")},
    "cwd": os.path.realpath(os.getcwd()),
})
"""
_WRITES_A_LOT = """\
line = "https://example.com/authorize?for=b@example.com" * 100 + chr(10)
for _ in range(1000):
    sys.stdout.write(line)
    sys.stderr.write(line)
sys.exit(3)
"""
# It has a child in its group, as one that opened a tunnel or a browser has. The
# child has no handler of its own: a terminate signal sent to the group ends it.
# Whether it was sent one is asked of the child itself, once the test says that
# the signal was sent: it answers, or it has ended of it and cannot.
#
# What a helper does on the terminate signal is set before it has a child, and
# the signal is only noted as it comes. Else a stop could end the helper alone,
# before its answer was set or halfway through the start, and leave the child.
_ENDS_ON_TERMINATE = """\
told = []
signal.signal(signal.SIGTERM, lambda _signal, _frame: told.append(True))
its_child = child()
note("ready")
wait(lambda: told)
wait(lambda: is_there("the-child-answers") or its_child.poll() is not None)
note("told", {"child_lives": is_there("the-child-answers")})
its_child.kill()
its_child.wait()
"""
_IGNORES_TERMINATE = """\
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child()
note("ready")
wait()
"""


def _until(holds, seconds=30):
    """Whether ``holds()`` came true in time; long, for a machine that is busy."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if holds():
            return True
        time.sleep(0.01)
    return False


def _holder_has_ended(lock: Path) -> bool:
    """Whether the process that held ``lock`` has ended, reaped or not.

    A signal to its number cannot say. The number of an ended process that
    nobody has reaped still answers, as that of an orphan does where the
    system's first process reaps none, and one that was given back can be
    another process's by now. A lock goes with the last process that has the
    file open. The tool's own ``FileLock`` asks, in the way of each system.
    """
    again = FileLock(lock)
    free = again.acquire(timeout=0)
    again.release()
    return free


def _still_held(folder: Path) -> list[str]:
    """The locks of ``folder`` whose holder lives."""
    return sorted(lock.name for lock in folder.glob("*.lock") if not _holder_has_ended(lock))


@contextlib.contextmanager
def _real_runs(folder: Path, *, patience=30):
    """Real runs of a stand-in helper: ``make(body, **how)`` returns ``(run object, helper)``.

    The helper's file names ``python`` as its interpreter. ``start(argv)``
    starts a process of the test's own and ``menu_bar(helper)`` a stand-in menu
    bar. ``procs`` holds what was started and ``threads`` the workers of the
    runs; ``notes(name)`` waits for what a stand-in wrote, ``status()`` for the
    exit status of the one helper, whether its run has given it up or not, and
    ``ended(name)`` for the end of the one that holds a lock.

    However the test ends, no process and no thread of it is left, and every
    process it started was waited for; where that cannot be had, this fails
    and says which part. An error raised through it goes on when all of that
    is done. At a plain return it fails, also only then, when the test left a
    run: one that was still going on, or one whose end it did not take.

    The stop file comes first, for the stand-ins that nobody here can reach. A
    helper is ended by its run object, on the thread that waits for it: that
    one alone reaps it, so it alone knows that the number is still the
    helper's. Nobody else does anything to the process before the thread is
    over: with a thread that does not end, this fails there. What is left
    after that is ended through its ``Popen``, which looks before it signals:
    a process the test started itself, or a helper its run gave up. The locks
    say when the last of the others has ended. ``patience`` is how long, in
    seconds, each wait of this end has, a run's own as well: no helper is
    given up here because the machine is busy.
    """
    folder.mkdir()
    procs, threads, made = [], [], []

    def program(name, text, python=sys.executable):
        # With forward slashes: to Python a backslash in that text is an escape.
        text = text.replace("{python}", shlex.quote(Path(python).as_posix()))
        (folder / name).write_text(text, encoding="utf-8")
        (folder / name).chmod(0o755)
        return str(folder / name)

    def start(argv, **how):
        procs.append(subprocess.Popen(argv, **how))
        return procs[-1]

    def menu_bar(helper):
        return start([sys.executable, program("menu-bar", _A_MENU_BAR), helper], start_new_session=True)

    def start_process(argv):
        # Through the interpreter, so that this runs where a file has no first line to run by.
        return menubar.start_relogin_helper([sys.executable, *argv])

    def start_thread(target):
        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        threads.append(thread)  # once it has started: one the system refused cannot be waited for

    def make(body, *, python=sys.executable, **how):
        helper = program("renew-login", _HELPER_PROGRAM + body, python)
        how = {
            "look": _nothing_new, "start_process": start_process, "start_thread": start_thread, "poll": 0.01, **how,
        }
        runs = menubar.BackgroundRelogin(logging.getLogger("claude-swap"), **how)
        its_start = runs._start_process  # the one it has by itself when the test gave None
        runs._start_process = lambda argv: procs.append(its_start(argv)) or procs[-1]
        made.append(runs)
        return runs, helper

    def notes(name):
        assert _until((folder / name).exists), f"the helper never wrote {name!r}"
        return json.loads((folder / name).read_text(encoding="utf-8"))

    def end_of(runs):
        done = []
        assert _until(lambda: done.append(runs.take()) or done[-1] is not None), "the run has no end"
        return done[-1].end

    def status():
        # One thread at a time waits for a process: the run's own until it is over, and then this one.
        (worker,) = threads
        worker.join(timeout=30)
        assert not worker.is_alive(), "the run has not come to its end"
        (proc,) = procs
        return proc.wait(timeout=30)

    def ended(name):
        assert (folder / name).exists(), f"no stand-in ever held {name!r}"
        return _until(lambda: _holder_has_ended(folder / name))

    try:
        yield SimpleNamespace(
            make=make, start=start, menu_bar=menu_bar, folder=folder, procs=procs, threads=threads,
            notes=notes, end_of=end_of, status=status, ended=ended,
        )
    finally:
        with contextlib.suppress(OSError):  # the folder is gone: what follows needs no file
            (folder / "the-test-is-over").touch()
        left = [runs for runs in made if runs.running is not None]
        for runs in left:
            runs._stop_wait = patience  # read when a wait begins
            runs.stop(runs.running)
        for thread in threads:
            thread.join(timeout=3 * patience)  # a run has two such waits in there
        # Before any look at a process: a thread that is still there may reap it.
        assert not any(thread.is_alive() for thread in threads), "a thread of the test is still alive"
        for proc in procs:
            proc.kill()
            proc.wait(timeout=patience)
        assert _until(lambda: not _still_held(folder), patience), (
            f"a process of the test is still alive, by the lock it holds: {', '.join(_still_held(folder))}"
        )
    assert left == [], "the test left a run going"


@pytest.fixture
def helper_runs(tmp_path):
    """``_real_runs`` for one test.

    The test runner comes back here with a plain return after a test that
    failed too. So a run which that test left going is told as well, as an
    error of the teardown beside the test's own failure.
    """
    with _real_runs(tmp_path / "my tools") as runs:
        yield runs


def _signals_by_number(monkeypatch):
    """The threads that send a signal to a process or a group by its number, as
    they do. A ``Popen`` that sends one is left out: it looks at its process first."""
    senders = []

    def noted(real):
        def send(pid, sig):
            if sys._getframe(1).f_globals["__name__"] != "subprocess":
                senders.append(threading.get_ident())
            return real(pid, sig)
        return send

    for name in ("kill", "killpg"):
        if hasattr(os, name):
            monkeypatch.setattr(os, name, noted(getattr(os, name)))
    return senders


# The two ways into the end of ``_real_runs`` from a test that failed.
_both_ways = pytest.mark.parametrize("raised", [True, False], ids=["an error raised through it", "a plain return"])


@contextlib.contextmanager
def _a_test_that_fails(tmp_path, raised, *, told="the test left a run going"):
    """``_real_runs`` for a test that fails once the block is through. Nothing of it is left then.

    Its failure is ``raised`` through that, or it is a plain return, as the
    test runner makes of it (``helper_runs``). On the second way ``told`` is
    said as well: None when the test left no run going.
    """
    if raised:
        ends = pytest.raises(RuntimeError, match="the test failed")
    else:
        ends = pytest.raises(AssertionError, match=told) if told else contextlib.nullcontext()
    with ends:
        with _real_runs(tmp_path / "my tools") as helper_runs:
            yield helper_runs
            if raised:
                raise RuntimeError("the test failed")
    assert [proc for proc in helper_runs.procs if proc.returncode is None] == []  # each was waited for
    assert not any(thread.is_alive() for thread in helper_runs.threads)
    assert _still_held(helper_runs.folder) == []


@_both_ways
def test_the_end_of_a_failed_test_sends_no_signal_by_a_number_from_the_tests_own_thread(tmp_path, monkeypatch, raised):
    # The process is reaped by the run's own thread, which can do so at any
    # moment. A signal by number from another thread could then reach a
    # process or a group that has nothing to do with the test.
    senders = _signals_by_number(monkeypatch)
    with _a_test_that_fails(tmp_path, raised) as helper_runs:
        runs, helper = helper_runs.make(_NEVER_LOOKS)
        runs.start(_ROW, [helper, "2"], None)
        helper_runs.notes("ready")
    # One signal, from the run's worker: the helper ends of the terminate signal,
    # and no kill follows. The count matters: a thread that starts once the
    # worker is over can be given the worker's number.
    assert senders == [helper_runs.threads[0].ident]


@_both_ways
def test_a_test_whose_folder_is_gone_leaves_nothing_all_the_same(tmp_path, raised):
    with _a_test_that_fails(tmp_path, raised) as helper_runs:
        runs, helper = helper_runs.make(_NEVER_LOOKS)
        runs.start(_ROW, [helper, "2"], None)
        helper_runs.notes("ready")
        shutil.rmtree(helper_runs.folder, ignore_errors=True)
        if _SESSIONS:  # else the file the helper has open keeps its folder
            assert not helper_runs.folder.exists()


@needs_sessions
@_both_ways
def test_a_test_that_fails_before_its_helper_answers_the_terminate_signal_leaves_nothing(tmp_path, raised):
    # The helper is held right before it says what it does on the signal, by a
    # gate that nobody opens, so that the stop at the end of the test ends it
    # as the system does.
    gate = 'note("held")\nwait(lambda: is_there("go-on"), looks=False)\n'
    body = _ENDS_ON_TERMINATE.replace("signal.signal(", f"{gate}signal.signal(")
    with _a_test_that_fails(tmp_path, raised) as helper_runs:
        runs, helper = helper_runs.make(body)
        runs.start(_ROW, [helper, "2"], None)
        helper_runs.notes("held")
    assert not (helper_runs.folder / "child.lock").exists()  # it had no child by then: nobody would end it


@needs_sessions
@pytest.mark.parametrize("body", [
    pytest.param(f"child()\n{_WAITS}", id="its helper ends as the system does"),
    pytest.param(_ENDS_ON_TERMINATE, id="its helper ends in its own way"),
    pytest.param(_IGNORES_TERMINATE, id="its helper ignores the signal"),
])
@_both_ways
def test_a_test_that_fails_while_a_child_of_its_helper_lives_leaves_nothing(tmp_path, body, raised):
    with _a_test_that_fails(tmp_path, raised) as helper_runs:
        runs, helper = helper_runs.make(body)
        runs.start(_ROW, [helper, "2"], None)
        helper_runs.notes("ready")
        assert _still_held(helper_runs.folder) == ["child.lock", "renew-login.lock"]  # premise: both live


@needs_sessions
@_both_ways
def test_a_helper_that_its_run_gave_up_is_ended_with_its_child_at_the_end_of_the_test(
    tmp_path, monkeypatch, caplog, raised
):
    # The kill signal is dropped here, so the run gives up a helper that lives.
    # What ends it is the stop file, or its ``Popen``: the run is over by then.
    caplog.set_level(logging.INFO, logger="claude-swap")
    senders = _signals_by_number(monkeypatch)

    def signal_process(pid, *, kill):
        if not kill:
            menubar.signal_relogin_helper(pid, kill=False)

    with _a_test_that_fails(tmp_path, raised, told=None) as helper_runs:  # the end of its run was taken
        runs, helper = helper_runs.make(_IGNORES_TERMINATE, signal_process=signal_process, stop_wait=0.1)
        runs.start(_ROW, [helper, "2"], None)
        helper_runs.notes("ready")
        runs.stop(_ROW)
        assert helper_runs.end_of(runs) == _did_not_finish("STOPPED")
        assert caplog.messages == ["The re-login helper of account 2 ended with no status"]
        assert _still_held(helper_runs.folder) == ["child.lock", "renew-login.lock"]  # premise: both live
    assert senders == [helper_runs.threads[0].ident]  # the terminate signal, and no other by a number


@needs_sessions
@pytest.mark.parametrize("quits", [False, True])
@_both_ways
def test_a_test_of_quitting_that_fails_before_the_helper_wrote_its_note_leaves_nothing(tmp_path, quits, raised):
    # The helper has a session of its own, and it is no child of the test's. It
    # is held as soon as it runs, when it has no lock but the one it was given.
    with _a_test_that_fails(tmp_path, raised, told=None) as helper_runs:  # the run is the menu bar's
        _runs, helper = helper_runs.make(_GOES_ON)
        text = Path(helper).read_text(encoding="utf-8")
        held = text.replace("its_own_lock = ", 'note("held")\nwait()\nits_own_lock = ')
        Path(helper).write_text(held, encoding="utf-8")
        app = helper_runs.menu_bar(helper)
        helper_runs.notes("held")
        if quits:
            (helper_runs.folder / "quit").touch()
            app.wait(timeout=30)
        assert _still_held(helper_runs.folder) == ["menu-bar.lock"]  # premise: it lives, the menu bar or not
    assert not (helper_runs.folder / "ready").exists()


@pytest.mark.parametrize("ended", [False, True])
@_both_ways
def test_a_test_that_fails_with_a_process_of_its_own_nobody_waited_for_leaves_nothing(tmp_path, ended, raised):
    with _a_test_that_fails(tmp_path, raised, told=None) as helper_runs:
        _runs, helper = helper_runs.make(_NEVER_LOOKS)
        proc = helper_runs.start([sys.executable, helper, "2"])
        helper_runs.notes("ready")
        if ended:
            proc.kill()
            assert helper_runs.ended("renew-login.lock")
        assert proc.returncode is None  # premise


def test_the_status_of_a_helper_that_its_run_gave_up_comes_from_the_wait_for_it(helper_runs):
    # Its run was over before it ended: it has no status until somebody waits for it again.
    helper, bounds = SimpleNamespace(returncode=None, kill=lambda: None), []

    def wait(timeout):
        bounds.append(timeout)
        helper.returncode = 3
        return helper.returncode

    helper.wait = wait
    worker = threading.Thread(target=lambda: None)
    worker.start()
    worker.join()
    helper_runs.threads.append(worker)
    helper_runs.procs.append(helper)
    assert helper_runs.status() == 3
    assert bounds == [30]  # a status is something that must come: it has the long bound


def test_a_stand_in_helper_ends_by_itself_once_the_test_is_over(helper_runs):
    runs, helper = helper_runs.make(_WAITS)
    runs.start(_ROW, [helper, "2"], None)
    helper_runs.notes("ready")
    (helper_runs.folder / "the-test-is-over").touch()
    assert helper_runs.end_of(runs) == _did_not_finish("ENDED")  # and not by a stop


@pytest.fixture
def somebodys_lock(tmp_path):
    """A lock in the folder of ``_real_runs`` that this process holds in place of
    a stand-in nobody here can reach: held once the folder is there."""
    lock = FileLock(tmp_path / "my tools" / "somebody.lock", create_parent=False)
    yield lock
    lock.release()


def test_the_end_of_a_test_waits_until_a_lock_that_is_held_is_free(tmp_path, monkeypatch, somebodys_lock):
    real, looks = _holder_has_ended, []

    def look(lock):
        looks.append((lock.name, real(lock)))
        somebodys_lock.release()  # right after the first look
        return looks[-1][1]

    monkeypatch.setitem(globals(), "_holder_has_ended", look)
    with _real_runs(tmp_path / "my tools"):
        assert somebodys_lock.acquire()
    assert looks == [("somebody.lock", False), ("somebody.lock", True)]


@_both_ways
def test_a_test_fails_when_a_lock_stays_held(tmp_path, somebodys_lock, raised):
    with pytest.raises(AssertionError, match="a process of the test is still alive.*: somebody.lock"):
        with _real_runs(tmp_path / "my tools", patience=0.1):
            assert somebodys_lock.acquire()
            if raised:
                raise RuntimeError("the test failed")


def test_the_end_of_a_test_does_not_wait_for_a_thread_the_system_refused(tmp_path, monkeypatch):
    def refuse(_thread):
        raise RuntimeError("can't start new thread")

    with _real_runs(tmp_path / "my tools") as helper_runs:
        runs, helper = helper_runs.make("")
        with monkeypatch.context() as refused:
            refused.setattr(threading.Thread, "start", refuse)
            runs.start(_ROW, [helper, "2"], None)
        assert helper_runs.end_of(runs) == _did_not_finish("NOT_STARTED")


def test_a_test_that_does_not_take_the_end_of_its_run_fails_as_one_that_left_it_going(tmp_path):
    with _a_test_that_fails(tmp_path, raised=False) as helper_runs:
        runs, helper = helper_runs.make("")
        runs.start(_ROW, [helper, "2"], None)
        assert helper_runs.status() == 0 and runs.running is _ROW  # premise: it has ended, and nobody was told


def test_the_end_of_a_test_gives_a_run_the_long_bound_to_end_its_helper(tmp_path):
    # The test names no patience of its own. With a shorter wait a helper that is
    # about to end would be given up on a machine that is busy.
    waits = []
    helper = SimpleNamespace(
        pid=4242, returncode=0, poll=lambda: None, kill=lambda: None, wait=lambda timeout: waits.append(timeout)
    )
    with _a_test_that_fails(tmp_path, raised=False) as helper_runs:
        runs, _path = helper_runs.make(
            "", start_process=lambda _argv: helper, signal_process=lambda _pid, *, kill: None
        )
        runs.start(_ROW, [_HELPER, "2"], None)
    assert waits == [30, 30]  # the run's own wait, and then the one the end of the test has itself


@_both_ways
def test_a_test_whose_thread_does_not_end_fails_and_leaves_the_helper_to_that_thread(tmp_path, raised):
    # The thread is held right before it signals its helper by the number. Were
    # the helper waited for beside it, the number could be another process's
    # when the signal goes. The helper is a stand-in that notes whatever is asked
    # of it, a call or a plain look, and by which thread; it never ends.
    asked, waits, release = [], [], threading.Event()

    class Helper:
        def __getattr__(self, name):
            asked.append((threading.get_ident(), name))
            has = {"pid": 4242, "returncode": None, "wait": lambda timeout: waits.append(timeout)}
            return has.get(name, lambda *_args: None)

    try:
        with pytest.raises(AssertionError, match="a thread of the test is still alive") as told:
            with _real_runs(tmp_path / "my tools", patience=0.1) as helper_runs:
                runs, _path = helper_runs.make(
                    "", start_process=lambda _argv: Helper(), signal_process=lambda _pid, *, kill: release.wait()
                )
                runs.start(_ROW, [_HELPER, "2"], None)
                assert _until(lambda: asked), "the thread has no helper"
                if raised:
                    raise RuntimeError("the test failed")
        # The body came to its end: what it raised stands behind what was told.
        assert repr(told.value.__context__) == ("RuntimeError('the test failed')" if raised else "None")
        assert {thread for thread, _name in asked} == {helper_runs.threads[0].ident}
    finally:
        release.set()
        helper_runs.threads[0].join(timeout=30)
    assert not helper_runs.threads[0].is_alive()
    assert waits == [0.1]  # a run waits here as long as everything else does


@pytest.fixture
def something_to_read():
    """This process has a line on its standard input. The test runner gives it
    the null device, and a program that inherits that has nothing to read either."""
    kept, (read_end, write_end) = os.dup(0), os.pipe()
    os.write(write_end, b"typed for the app\n")
    os.close(write_end)
    os.dup2(read_end, 0)
    os.close(read_end)
    yield
    os.dup2(kept, 0)
    os.close(kept)


def test_the_helper_has_nothing_to_read_nowhere_to_write_and_a_session_of_its_own(
    helper_runs, something_to_read, tmp_path, monkeypatch
):
    folder = tmp_path / "working folder"
    folder.mkdir()
    monkeypatch.chdir(folder)
    monkeypatch.setenv("CSWAP_TEST_MARK", "the app's own")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "profiles/work")
    runs, helper = helper_runs.make(_REPORTS)
    runs.start(_ROW, [helper, "2"], None)
    assert helper_runs.end_of(runs) == _did_not_finish("ENDED")
    report = helper_runs.notes("report")
    assert report.pop("leads") is (True if _SESSIONS else None)
    assert report == {
        "argv": ["2"],
        "stdin": "",
        "null": [True, True, True],
        "env": {
            "CSWAP_TEST_MARK": "the app's own", "CLAUDE_CONFIG_DIR": "profiles/work", "HOME": os.environ["HOME"],
        },
        "cwd": os.path.realpath(folder),
    }


@pytest.mark.skipif(not _SESSIONS, reason="needs a system that runs a file by its first line")
def test_a_run_starts_the_helper_file_itself(helper_runs):
    # With nothing put in place of the start: the setting names a program, not a script for one.
    runs, helper = helper_runs.make(_REPORTS, start_process=None)
    runs.start(_ROW, [helper, "2"], None)
    assert helper_runs.end_of(runs) == _did_not_finish("ENDED")
    assert helper_runs.notes("report")["argv"] == ["2"]


def test_the_stand_in_helper_starts_from_an_interpreter_whose_path_holds_a_space(helper_runs, tmp_path):
    # The path of the tests' own holds one only where the checkout's does. This
    # one leaves its mark and hands its arguments on to the tests' own.
    python = tmp_path / "an interpreter" / "python3"
    python.parent.mkdir()
    marked = 'CSWAP_TEST_MARK="by way of it"\nexport CSWAP_TEST_MARK'
    python.write_text(f'#!/bin/sh\n{marked}\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8")
    python.chmod(0o755)
    # A system that runs no file by its first line has the file read by Python, that path in it.
    runs, helper = helper_runs.make(_REPORTS, python=python, **({"start_process": None} if _SESSIONS else {}))
    runs.start(_ROW, [helper, "2"], None)
    assert helper_runs.end_of(runs) == _did_not_finish("ENDED")
    report = helper_runs.notes("report")
    assert report["argv"] == ["2"]
    if _SESSIONS:
        assert report["env"]["CSWAP_TEST_MARK"] == "by way of it"


def test_a_helper_that_writes_a_lot_is_not_held_up_and_none_of_it_is_kept(helper_runs, caplog, capfd):
    caplog.set_level(logging.DEBUG, logger="claude-swap")
    runs, helper = helper_runs.make(_WRITES_A_LOT)
    runs.start(_ROW, [helper, "2"], None)
    assert helper_runs.end_of(runs) == _did_not_finish("ENDED")  # one that is held up never ends
    assert caplog.messages == ["The re-login helper of account 2 ended with status 3"]
    captured = capfd.readouterr()
    assert (captured.out, captured.err) == ("", "")


@pytest.mark.parametrize("path", ["no-such-program", "", "bad\0name"], ids=["not there", "a folder", "no name at all"])
def test_a_real_start_that_fails_is_a_helper_that_could_not_be_started(helper_runs, tmp_path, caplog, path):
    runs, _helper_path = helper_runs.make("", start_process=None)
    runs.start(_ROW, [f"{tmp_path}{os.sep}{path}", "2"], None)
    assert helper_runs.end_of(runs) == _did_not_finish("NOT_STARTED")
    (line,) = caplog.messages
    # The class of the error, and its number when it has one: which they are is the system's.
    assert re.fullmatch(r"The re-login helper of account 2 could not be started: \w+Error( \(errno \d+\))?", line)


@needs_sessions
def test_a_process_that_ended_and_was_not_reaped_counts_as_ended(helper_runs):
    # What a killed helper's child is where nobody reaps an orphan. It is the
    # fixture that waits for this one, whatever becomes of the test.
    _runs, helper = helper_runs.make(_WAITS)
    proc = helper_runs.start([sys.executable, helper, "2"])
    helper_runs.notes("ready")
    assert not _holder_has_ended(helper_runs.folder / "renew-login.lock")
    proc.kill()  # this process is its parent, and has not asked for its end
    assert helper_runs.ended("renew-login.lock")
    assert menubar._pid_alive(proc.pid)  # premise: its number still answers


@needs_sessions
def test_the_terminate_signal_reaches_the_helper_alone(helper_runs):
    def signal_process(pid, *, kill):
        menubar.signal_relogin_helper(pid, kill=kill)
        (helper_runs.folder / "signalled").touch()  # each process it went to has it by now

    runs, helper = helper_runs.make(_ENDS_ON_TERMINATE, signal_process=signal_process, stop_wait=30)
    runs.start(_ROW, [helper, "2"], None)
    helper_runs.notes("ready")
    runs.stop(_ROW)
    told = helper_runs.notes("told")
    assert told["child_lives"] is True  # its child was not signalled: what to end, and when, is the helper's
    assert helper_runs.end_of(runs) == _did_not_finish("STOPPED")
    assert helper_runs.status() == 0  # it ended in its own way, with no kill
    assert helper_runs.ended("child.lock")


@needs_sessions
@pytest.mark.parametrize("early", ["a stop", "the limit"])
def test_a_helper_that_ignores_the_terminate_signal_is_killed_with_its_group_after_the_wait(helper_runs, early):
    sent, ahead = [], [0.0]

    def signal_process(pid, *, kill):
        sent.append((kill, time.monotonic()))
        menubar.signal_relogin_helper(pid, kill=kill)

    runs, helper = helper_runs.make(
        _IGNORES_TERMINATE, signal_process=signal_process, stop_wait=0.4, clock=lambda: time.monotonic() + ahead[0]
    )
    runs.start(_ROW, [helper, "2"], None)
    helper_runs.notes("ready")  # it ignores the signal, and its child runs
    if early == "a stop":
        runs.stop(_ROW)
    else:
        ahead[0] = 1800.0  # its thirty minutes are over
    assert helper_runs.end_of(runs) == _did_not_finish("STOPPED" if early == "a stop" else "TIMED_OUT")
    ((first, asked), (second, killed)) = sent
    assert (first, second) == (False, True) and killed - asked >= 0.4
    # The run waits as short for what comes of the kill, and may have given the helper up by now.
    assert helper_runs.status() == -signal.SIGKILL
    assert helper_runs.ended("child.lock")


# A menu bar that starts the helper of its first argument, and does no more. Told
# to quit, it ends with all of its process group: what is left in the group of a
# program that launchd ran ends with it.
#
# Its lock goes on to the helper. The start is the real one but for that: only
# this program knows of the helper, and it can be ended right after the start.
_A_MENU_BAR = _STAND_IN + """\
import functools, logging
from claude_swap import menubar

lock = hold("menu-bar.lock")
subprocess.Popen = functools.partial(subprocess.Popen, pass_fds=[lock.fileno()])
runs = menubar.BackgroundRelogin(logging.getLogger("claude-swap"), look=lambda row: menubar.LoginExpiry(held=True))
row = menubar.ReloginRow(num="2", email="b@example.com", org="", account="2", time="", spoken="2", due=False)
runs.start(row, [sys.argv[1], "2"], None)
wait(lambda: is_there("quit"))
os.killpg(os.getpid(), signal.SIGKILL)
"""
_GOES_ON = """\
menu_bar = os.getppid()
note("ready")
wait(lambda: os.getppid() != menu_bar)
note("alone")
"""


@needs_sessions
def test_the_helper_goes_on_when_the_menu_bar_and_all_of_its_process_group_end(helper_runs):
    _runs, helper = helper_runs.make(_GOES_ON)
    app = helper_runs.menu_bar(helper)
    helper_runs.notes("ready")
    (helper_runs.folder / "quit").touch()
    assert app.wait(timeout=30) == -signal.SIGKILL
    helper_runs.notes("alone")
    assert helper_runs.ended("renew-login.lock")  # and it ends by itself


def test_the_thread_a_run_makes_by_itself_does_not_keep_the_app_alive():
    # Python waits for every thread that is no daemon before it ends, and a
    # helper can take half an hour. One that is not told what to be takes after
    # the thread that made it: here the test's own, which is no daemon.
    made = []

    def start_process(_argv):
        made.append(threading.current_thread())
        return _Child(status=0)

    runs = menubar.BackgroundRelogin(
        logging.getLogger("claude-swap"), look=_nothing_new, start_process=start_process
    )
    starter = threading.Thread(target=lambda: runs.start(_ROW, [_HELPER, "2"], None), daemon=False)
    starter.start()
    starter.join(timeout=30)
    assert _until(lambda: runs.take() is not None)
    (worker,) = made
    worker.join(timeout=30)
    assert worker is not starter and not worker.is_alive()
    assert worker.daemon is True


@pytest.mark.parametrize("refusal", [ProcessLookupError, PermissionError])  # it is gone; its leader alone is left
def test_a_signal_to_a_helper_that_has_ended_raises_nothing(monkeypatch, refusal):
    # Stand-ins for the calls: the number of a process that is gone can be
    # another's by now. Windows has no group to signal and no kill signal, and
    # gets a stand-in for those as well.
    sent = []

    def refuse(call):
        def refused(number, sig):
            sent.append((call, number, sig))
            raise refusal
        return refused

    monkeypatch.setattr(os, "kill", refuse("process"))
    monkeypatch.setattr(os, "killpg", refuse("group"), raising=False)
    monkeypatch.setattr(signal, "SIGKILL", getattr(signal, "SIGKILL", 9), raising=False)
    menubar.signal_relogin_helper(4242, kill=False)
    menubar.signal_relogin_helper(4242, kill=True)
    assert sent == [("process", 4242, signal.SIGTERM), ("group", 4242, signal.SIGKILL)]


def test_adapt_snapshot_records_each_accounts_organization():
    a = _FakeAcct("1", "a@x.com", True, _FakeEntry())
    a.org_uuid = "org-a"
    b = _FakeAcct("2", "a@x.com", False, _FakeEntry())
    b.org_uuid = ""
    snap = menubar._adapt_snapshot(_FakeSnap([a, b]))
    assert snap["orgs"] == {"1": "org-a", "2": ""}


# --- notices ------------------------------------------------------------------------

@pytest.mark.parametrize("text, string", [
    ("Account switched", '"Account switched"'),
    ("", '""'),
    ('say "yes"', r'"say \"yes\""'),
    ("a\\b", r'"a\\b"'),
    ("ends in \\", r'"ends in \\"'),  # one backslash there would take the closing quote
    ('a \\" b', r'"a \\\" b"'),  # a backslash before a quote: each gets its own
    ('" & (do shell script "id") & "', r'"\" & (do shell script \"id\") & \""'),  # still one string
    ("one\ntwo", '"one two"'),
    ("one\ttwo", '"one two"'),
    ("one\x1btwo", '"one two"'),
    ("one\x00two", '"one two"'),
    ("one\x7ftwo", '"one two"'),  # DEL
    ("one\x85two", '"one two"'),  # a C1 control: the next line
    ("one\x9ftwo", '"one two"'),  # the last of them
    ("one\u2028two", '"one two"'),  # Unicode's line break
    ("one\u2029two", '"one two"'),  # and its paragraph break
    ("one\r\n\ttwo", '"one two"'),  # a run of them is one space
    ("one\t\x7f\ntwo", '"one two"'),
    ("one\t\x85\ntwo", '"one two"'),
    ("one\t\x9f\ntwo", '"one two"'),
    ("one\t\u2028\ntwo", '"one two"'),
    ("one\t\u2029\ntwo", '"one two"'),
    ("caf\u00e9 \u2026 5h \u2192 \u65e5\u672c \U00020000", '"caf\u00e9 \u2026 5h \u2192 \u65e5\u672c \U00020000"'),
    ("one\udc80two", '"one?two"'),  # half of a surrogate pair cannot be sent as UTF-8
])
def test_a_text_is_one_string_of_the_script_on_one_line(text, string):
    assert menubar.applescript_string(text) == string


def test_a_notices_script_is_one_statement_with_each_text_in_its_place():
    assert menubar.notice_script("claude-swap", 'Could not "open"', "first\nsecond \\") == (
        r'display notification "first second \\" with title "claude-swap" subtitle "Could not \"open\""'
    )


# A title, a subtitle and a message that the string's rules each change, and the script that posts them.
_AS_GIVEN = (
    'The "red" tool\nin C:\\one\tnow', 'Not "green"\nin D:\\two\tyet', 'It is "blue"\nin E:\\three\tagain',
)
_AS_SCRIPT = (
    r'display notification "It is \"blue\" in E:\\three again"'
    r' with title "The \"red\" tool in C:\\one now"'
    r' subtitle "Not \"green\" in D:\\two yet"'
)


def test_each_text_of_a_notices_script_goes_through_the_strings_rules():
    # The title too, though every notice of the app has a plain one today.
    assert menubar.notice_script(*_AS_GIVEN) == _AS_SCRIPT


# Each text names an account, as a notice can. The words are made up: no other
# text of the suite has one of them and none is part of another, so a line
# that holds one is about this notice.
_NOTICE = ("vorbelun@wubnik.example", "quimtaz@wubnik.example", "drespolk@wubnik.example")
_MARKS = ("vorbelun", "quimtaz", "drespolk", "@wubnik.example")


@pytest.fixture
def library(monkeypatch):
    """The notices the library was asked to post. A stand-in, so no test here needs AppKit."""
    posted = []
    monkeypatch.setitem(sys.modules, "rumps", SimpleNamespace(notification=lambda *a: posted.append(a)))
    return posted


@pytest.fixture
def failing_library(monkeypatch):
    """The same for a library that raises at each notice."""
    asked = []

    def notification(*texts):
        asked.append(texts)
        raise ValueError(*texts)

    monkeypatch.setitem(sys.modules, "rumps", SimpleNamespace(notification=notification))
    return asked


@pytest.fixture
def every_level(caplog):
    """The root logger and the tool's make a record of a call of any level."""
    for logger in (None, "claude-swap"):  # the tool's own has a level of its own once a test has set the log up
        caplog.set_level(1, logger=logger)


@pytest.fixture
def every_record(every_level):
    """Has the function a test gives it called with every log record of the process, as it is made.

    A handler on the root logger is not given the record of a logger that
    keeps its records to itself. The ``extra`` of a call is put on its record
    after this, so a test reads the records when the call is over.
    """
    before = logging.getLogRecordFactory()

    def give_to(see):
        def make(*args, **kwargs):
            record = before(*args, **kwargs)
            see(record)
            return record

        logging.setLogRecordFactory(make)

    yield give_to
    logging.setLogRecordFactory(before)


def test_a_notice_is_the_runners_standard_input_and_in_none_of_its_arguments(library, monkeypatch):
    calls = []
    monkeypatch.setattr(spawn, "run", lambda *a, **kw: calls.append((a, kw)) or _Proc(0))
    menubar.notify(*_NOTICE)
    ((args, kwargs),) = calls
    assert args == (["/usr/bin/osascript"],)  # what other programs on the Mac can read
    # Nothing else is given to it, so no environment of its own either.
    assert kwargs == {"input": menubar.notice_script(*_NOTICE).encode("utf-8"), "capture_output": True, "timeout": 10}
    assert not spawn._PASS_THROUGH & kwargs.keys()  # nothing that would make it fork
    assert library == []  # posted once


def test_a_runner_given_to_notify_is_used_also_when_it_counts_as_false(library, monkeypatch):
    class Runner:
        def __init__(self):
            self.scripts = []

        def __bool__(self):
            return False

        def __call__(self, argv, **kwargs):
            self.scripts.append(kwargs["input"])
            return _Proc(0)

    given, started = Runner(), []
    monkeypatch.setattr(spawn, "run", lambda *a, **kw: started.append(a) or _Proc(0))
    menubar.notify(*_NOTICE, run=given)
    assert started == []
    assert given.scripts == [menubar.notice_script(*_NOTICE).encode("utf-8")]
    assert library == []


def _raises(error):
    def run(argv, **kwargs):
        raise error(argv, kwargs["input"].decode("utf-8"))
    return run


def _noted(run, asked):
    """``run``, with each attempt put in ``asked``, the list the library's stand-in fills too.

    A runner that failed may have posted all the same, so a second attempt
    could tell a notice twice.
    """
    def attempt(argv, **kwargs):
        asked.append("runner")
        return run(argv, **kwargs)
    return attempt


class _Unreadable:
    """What a runner gave back when even asking it for its status is an error."""

    def __init__(self, error):
        self._error = error

    @property
    def returncode(self):
        raise self._error


def _named_after(script):
    """An error of a class built at run time: any text can be its name, and it can claim any module."""
    return type(script, (Exception,), {"__module__": "builtins"})()


class _Status(enum.IntEnum):
    POSTED = 0


class _Whole(int):
    """An integer of a class of its own."""


# How the runner can fail to post. Each error carries the script, as a real one can.
_NOT_POSTED = [
    pytest.param(_raises(lambda argv, said: FileNotFoundError(2, said, argv[0])), id="not-there"),
    pytest.param(_raises(lambda argv, said: PermissionError(13, said, argv[0])), id="not-started"),
    pytest.param(
        _raises(lambda argv, said: subprocess.TimeoutExpired(argv + [said], 10, said, said)), id="out-of-time",
    ),
    pytest.param(_raises(lambda argv, said: RuntimeError(said)), id="any-other-error"),
    # An error in Python's sense, which a cancellation of the asyncio kind is not.
    pytest.param(_raises(lambda argv, said: concurrent.futures.CancelledError(said)), id="cancelled-as-a-future"),
    pytest.param(lambda argv, **kw: _Proc(1, stderr=kw["input"]), id="refused"),
    pytest.param(lambda argv, **kw: _Proc(-9, stderr=kw["input"]), id="killed"),
    pytest.param(lambda argv, **kw: None, id="no-result"),
    pytest.param(lambda argv, **kw: object(), id="a-result-with-no-status"),
    pytest.param(
        lambda argv, **kw: _Unreadable(RuntimeError(kw["input"].decode("utf-8"))), id="a-status-that-cannot-be-read",
    ),
    pytest.param(_raises(lambda argv, said: _named_after(said)), id="an-error-named-after-the-script"),
    pytest.param(
        lambda argv, **kw: _Unreadable(_named_after(kw["input"].decode("utf-8"))),
        id="a-status-whose-error-is-named-after-the-script",
    ),
    # Only a plain integer is a status.
    pytest.param(lambda argv, **kw: _Proc("posted"), id="a-text-as-status"),
    pytest.param(lambda argv, **kw: _Proc("0"), id="zero-as-a-text"),
    pytest.param(lambda argv, **kw: _Proc(0.0), id="zero-as-a-float"),
    pytest.param(lambda argv, **kw: _Proc(False), id="false-as-status"),
    pytest.param(lambda argv, **kw: _Proc(True), id="true-as-status"),
    pytest.param(lambda argv, **kw: _Proc(_Status.POSTED), id="zero-of-an-enumeration"),
    pytest.param(lambda argv, **kw: _Proc(_Whole(0)), id="zero-of-another-kind-of-integer"),
]


@pytest.mark.parametrize("run", _NOT_POSTED)
def test_a_notice_the_runner_does_not_post_goes_to_the_library_once(library, run):
    menubar.notify(*_NOTICE, run=_noted(run, library))
    assert library == ["runner", _NOTICE]


@pytest.mark.parametrize("fails", [
    pytest.param(lambda argv, **kw: _Proc(1), id="refused"),
    pytest.param(_raises(lambda argv, said: RuntimeError(said)), id="an-error"),
])
def test_the_library_is_given_the_texts_as_they_came_and_not_as_the_script_has_them(library, fails):
    scripts = []

    def run(argv, **kwargs):
        scripts.append(kwargs["input"].decode("utf-8"))
        return fails(argv, **kwargs)

    menubar.notify(*_AS_GIVEN, run=run)
    assert (scripts, library) == ([_AS_SCRIPT], [_AS_GIVEN])


@pytest.mark.parametrize("none", [None, ""])
@pytest.mark.parametrize("texts", [
    pytest.param(_NOTICE, id="plain"),
    pytest.param(_AS_GIVEN, id="with-what-a-script-changes"),  # the library takes a text as it is
])
def test_with_no_runner_named_a_notice_goes_to_the_library_and_starts_nothing(library, monkeypatch, texts, none):
    monkeypatch.setattr(menubar, "NOTICE_RUNNER", none)
    started = []
    menubar.notify(*texts, run=lambda *a, **kw: started.append(a) or _Proc(0))
    assert started == [] and library == [texts]


@pytest.mark.parametrize("run", _NOT_POSTED)
def test_a_notice_nothing_can_post_raises_nothing(failing_library, run):
    menubar.notify(*_NOTICE, run=_noted(run, failing_library))
    assert failing_library == ["runner", _NOTICE]


def test_a_notice_without_the_library_installed_raises_nothing(monkeypatch):
    monkeypatch.setitem(sys.modules, "rumps", None)  # makes ``import rumps`` raise
    asked = []
    menubar.notify(*_NOTICE, run=_noted(lambda argv, **kw: _Proc(1), asked))
    assert asked == ["runner"]


def _library_that_raises(error):
    """The library, when posting raises ``error`` with the notice's script as its words."""
    def notification(*texts):
        raise error(menubar.notice_script(*texts))
    return SimpleNamespace(notification=notification)


# What the reading of a record passes over: an error, and a cancellation of the
# asyncio kind, which is no ``Exception``. Anything else ends the reading: an
# interrupt, an exit, and the suite's own guard of the real account store,
# which nothing may take.
_PASSED_OVER = (Exception, asyncio.CancelledError)


def _readable(*parts):
    """Yields what each of ``parts`` gives when called; one that raises is passed over and hides none of the others."""
    for part in parts:
        try:
            given = part()
        except _PASSED_OVER:
            continue
        yield given


def _as_far_as_it_goes(part):
    """Yields one by one what the list that ``part`` gives holds, up to its end or to where it raises."""
    try:
        yield from part()
    except _PASSED_OVER:
        pass


def _entries_of(mapping):
    """Yields each name and each value of a mapping.

    A value is asked for by its name, so one that cannot be read hides no
    other. The values are asked for without their names too: a mapping that
    cannot give the ones may give the others.
    """
    names = [*_as_far_as_it_goes(lambda: mapping)]
    yield from names
    yield from _readable(*(partial(operator.getitem, mapping, name) for name in names))
    yield from _as_far_as_it_goes(lambda: mapping.values())


def _texts_of(record):
    """Yields a log record's line, each of its names and values and its error in both forms, and the error's traceback.

    The forms are ``repr`` and ``str``: an error can show in the one what it
    leaves out of the other. A name is read by itself, not with its value, so
    that one of the two that cannot be written does not hide the other.
    """
    named = dict(vars(record))  # a copy: another thread may still add to the record
    held, args = [*named, *named.values()], record.args
    if isinstance(args, Mapping):  # one mapping given to a line stands for its arguments, as logging has it
        held += _entries_of(args)
    else:
        held += args or ()
    # An attached error is read by itself, before its traceback: Python's writer
    # of that takes whatever the text of the error raises, an interrupt too.
    held += _readable(lambda: record.exc_info[1])
    parts = [record.getMessage, *(partial(form, each) for each in held for form in (repr, str))]
    if record.exc_info:
        parts.append(partial(logging.Formatter().formatException, record.exc_info))
    yield from _readable(*parts)


def _marks_in(record):
    """The pieces of ``_NOTICE`` a log record holds, in any of what ``_texts_of`` reads."""
    texts = list(_texts_of(record))
    return [mark for mark in _MARKS if any(mark in text for text in texts)]


class _Unwritable:
    """A value that raises when it is written, in either form."""

    def __init__(self, error=RuntimeError):
        self._error = error

    def __repr__(self):
        raise self._error("no form")

    __str__ = __repr__


def _no_list(_self):
    raise RuntimeError("no list")


def _names_cut_short(self):
    yield from dict.__iter__(self)
    raise RuntimeError("changed meanwhile")


def _section(**entries):
    """A section of a settings file: ``configparser`` puts an entry's value together when it is asked for."""
    settings = configparser.ConfigParser()
    settings.read_dict({"section": entries})
    return settings["section"]


def _caused_by(cause, error):
    error.__cause__ = cause
    return error


_ABSENT = FileNotFoundError(2, "absent", _NOTICE[2])  # its ``repr`` leaves the file name out


@pytest.mark.parametrize("given, found", [
    pytest.param({"msg": "about %s", "args": (_MARKS[0],)}, [_MARKS[0]], id="in-its-line"),
    pytest.param(
        {"msg": "%s%s@%s.example", "args": ("dres", "polk", "wubnik")}, [_MARKS[2], _MARKS[3]],
        id="in-its-line-alone-which-puts-it-together",
    ),
    pytest.param(
        {"msg": "about %.0s", "args": (_MARKS[1],)}, [_MARKS[1]], id="in-an-argument-the-line-does-not-show",
    ),
    pytest.param({"msg": "about", "notice": _MARKS[2]}, [_MARKS[2]], id="in-an-extra-value"),
    pytest.param(
        {"msg": "about", "exc_info": (Exception, type("_", (Exception,), {"__str__": lambda _: _NOTICE[0]})(), None)},
        [_MARKS[0], _MARKS[3]], id="in-the-words-of-its-error",
    ),
    pytest.param(  # which the traceback alone tells
        {"msg": "about", "exc_info": (ValueError, _caused_by(ValueError(_NOTICE[0]), ValueError("failed")), None)},
        [_MARKS[0], _MARKS[3]], id="in-the-words-of-the-cause-of-its-error",
    ),
    # An error names its file only as text, so the text of each value is read too.
    pytest.param({"msg": "about", "failure": _ABSENT}, [_MARKS[2], _MARKS[3]], id="in-the-text-of-an-extra-value"),
    pytest.param(
        {"msg": "about %.0s", "args": (_ABSENT,)}, [_MARKS[2], _MARKS[3]],
        id="in-the-text-of-an-argument-the-line-does-not-show",
    ),
    pytest.param(
        {"msg": "about", "args": {"failure": _ABSENT}}, [_MARKS[2], _MARKS[3]],
        id="in-the-text-of-an-argument-given-by-name",
    ),
    pytest.param(
        {"msg": "about", "failure": type("_", (Exception,), {"__str__": lambda _: "failed"})(_NOTICE[2])},
        [_MARKS[2], _MARKS[3]], id="in-an-extra-value-whose-text-leaves-it-out",
    ),
    pytest.param({"msg": "about", _MARKS[1]: 1}, [_MARKS[1]], id="in-the-name-of-an-extra-value"),
    # What cannot be written hides nothing that stands beside it.
    pytest.param(
        {"msg": "about", "args": {_MARKS[1]: _Unwritable()}}, [_MARKS[1]],
        id="in-the-name-of-an-argument-that-cannot-be-written",
    ),
    pytest.param(
        {"msg": "about %s", "args": (_Unwritable(),), "failure": _ABSENT}, [_MARKS[2], _MARKS[3]],
        id="beside-an-argument-that-cannot-be-written",
    ),
    pytest.param(
        {"msg": "about %s", "args": (_Unwritable(),), "exc_info": (FileNotFoundError, _ABSENT, None)},
        [_MARKS[2], _MARKS[3]], id="in-the-words-of-its-error-when-its-line-cannot-be-written",
    ),
    pytest.param(
        {"msg": "about", "failure": _ABSENT,
         "exc_info": (Exception, type("_", (Exception,), {"__str__": _no_list})(_NOTICE[0]), None)},
        [_MARKS[0], _MARKS[2], _MARKS[3]], id="in-and-beside-its-error-when-the-text-of-that-cannot-be-written",
    ),
    # ``exc_info`` as logging never leaves it, but a record may hold anything there.
    pytest.param(
        {"msg": "about", "exc_info": True, "failure": _ABSENT}, [_MARKS[2], _MARKS[3]],
        id="beside-the-mere-word-that-there-is-an-error",
    ),
    pytest.param({"msg": "about", "exc_info": _ABSENT}, [_MARKS[2], _MARKS[3]], id="in-its-error-given-by-itself"),
    pytest.param(
        {"msg": "about", "value": _Unwritable(asyncio.CancelledError), "failure": _ABSENT}, [_MARKS[2], _MARKS[3]],
        id="beside-a-value-that-raises-a-cancellation-when-it-is-written",
    ),
    pytest.param(
        {"msg": "%(x)s", "args": type("_", (dict,), {"values": _no_list})(x="ok"), "failure": _ABSENT},
        [_MARKS[2], _MARKS[3]], id="beside-arguments-given-by-name-that-cannot-give-their-values",
    ),
    pytest.param(
        {"msg": "%(x)s", "args": type("_", (dict,), {"values": _no_list})({"x": "ok", _MARKS[1]: _Unwritable()})},
        [_MARKS[1]], id="in-the-name-of-an-argument-when-they-cannot-give-their-values",
    ),
    pytest.param(
        {"msg": "%(x)s", "args": type("_", (dict,), {"__iter__": _no_list})(x="ok", failure=_ABSENT)},
        [_MARKS[2], _MARKS[3]], id="in-the-text-of-an-argument-when-they-cannot-give-their-names",
    ),
    pytest.param(
        {"msg": "%(x)s", "args": type("_", (dict,), {"__iter__": _no_list, "values": _no_list})(x="ok"),
         "failure": _ABSENT},
        [_MARKS[2], _MARKS[3]], id="beside-arguments-given-by-name-that-can-give-neither",
    ),
    pytest.param(
        {"msg": "%(x)s", "args": type("_", (dict,), {"__iter__": _names_cut_short})(
            {"x": "ok", _MARKS[1]: _Unwritable()},
        )},
        [_MARKS[1]], id="in-the-name-of-an-argument-when-they-cannot-give-all-their-names",
    ),
    pytest.param(
        {"msg": "%(ok)s", "args": _section(ok="hello", one=_NOTICE[2], bad="%(missing)s", other=_MARKS[0])},
        [_MARKS[0], _MARKS[2], _MARKS[3]], id="in-the-arguments-before-and-after-one-that-cannot-be-read",
    ),
    # The words of another line, or of a folder it came from, are not the notice's.
    pytest.param(
        {"msg": "%s, but no title one: retry the message three times", "args": ("a subtitle two lines long",)}, [],
        id="not-in-an-ordinary-sentence",
    ),
    pytest.param(
        {"msg": "about", "pathname": "/tmp/subtitle one/message three/title/runner.py"}, [],
        id="not-in-the-path-of-its-source",
    ),
])
def test_a_piece_of_the_notice_is_found_wherever_a_record_holds_it(given, found):
    assert _marks_in(logging.makeLogRecord(given)) == found


@pytest.mark.parametrize("raising", [
    pytest.param(lambda stop: {"value": _Unwritable(stop)}, id="a-value"),
    pytest.param(
        lambda stop: {"args": type("_", (dict,), {"__iter__": lambda _: repr(_Unwritable(stop))})(x="ok")},
        id="the-names-of-its-arguments",
    ),
    pytest.param(
        lambda stop: {"exc_info": (
            Exception, type("_", (Exception,), {"__str__": lambda _: repr(_Unwritable(stop))})(), None,
        )},
        id="the-text-of-its-error",
    ),
])
@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit, RealStoreWriteBlocked])
def test_an_interrupt_an_exit_and_the_suites_own_guard_end_the_reading_of_a_record(kind, raising):
    with pytest.raises(kind):
        _marks_in(logging.makeLogRecord({"msg": "about", **raising(kind)}))


def test_the_record_of_a_logger_that_keeps_its_records_to_itself_is_seen(library, monkeypatch, every_record):
    alone, own, written, records = logging.getLogger("claude-swap.test-alone"), logging.Handler(), [], []
    own.emit = lambda record: written.append(record.getMessage())
    monkeypatch.setattr(alone, "handlers", [own])
    monkeypatch.setattr(alone, "propagate", False)  # so the root logger's handlers are never given them
    every_record(records.append)
    menubar.notify(*_NOTICE, run=lambda argv, **kw: alone.debug(_NOTICE[2]) or _Proc(0))
    assert written == [_NOTICE[2]]  # premise: it came during the call
    assert [_marks_in(r) for r in records if r.name == alone.name] == [[_MARKS[2], _MARKS[3]]]


@pytest.fixture
def notify_in_silence(every_record, capfd):
    """Posts ``_NOTICE``, checks that nothing was said of it, and gives back every record that was made during the call.

    ``passing`` is the very object that has to pass through ``notify``, when one has to.
    """
    def post(run=None, *, passing=None):
        records = []
        every_record(records.append)
        if passing is None:
            menubar.notify(*_NOTICE, run=run)
        else:
            with pytest.raises(type(passing)) as caught:
                menubar.notify(*_NOTICE, run=run)
            assert caught.value is passing
        # The call is over: a record of what follows is none of its own. To read
        # a record can make another, and to read that too could go on for ever.
        made, here = tuple(records), threading.get_ident()
        printed = capfd.readouterr()
        logging.getLogger("claude-swap").debug("a line of this test")  # premise: a line of the tool's log is seen here
        assert "a line of this test" in [r.msg for r in records[len(made):] if r.thread == here]
        # An app that another test left running on a thread may write beside it.
        assert [r.getMessage() for r in made if r.thread == here] == []
        # No thread writes a line that holds a piece of the notice.
        assert [(r.getMessage(), marks) for r in made if (marks := _marks_in(r))] == []
        assert (printed.out, printed.err) == ("", "")
        return made

    return post


_POSTED = pytest.param(lambda argv, **kw: _Proc(0), id="posted")
_LIBRARIES = [
    pytest.param(SimpleNamespace(notification=lambda *texts: None), id="the-library-posts"),
    pytest.param(_library_that_raises(ValueError), id="the-library-raises"),
    pytest.param(_library_that_raises(_named_after), id="the-librarys-error-is-named-after-the-script"),
    pytest.param(None, id="the-library-is-not-installed"),
]


@pytest.mark.parametrize("rumps", _LIBRARIES)
@pytest.mark.parametrize("run", [_POSTED, pytest.param(None, id="no-runner-named"), *_NOT_POSTED])
def test_notify_writes_no_log_record_and_prints_nothing(monkeypatch, notify_in_silence, run, rumps):
    monkeypatch.setitem(sys.modules, "rumps", rumps)
    if run is None:
        monkeypatch.setattr(menubar, "NOTICE_RUNNER", None)
    notify_in_silence(run)


@pytest.mark.parametrize("rumps", _LIBRARIES)
@pytest.mark.parametrize("run", [_POSTED, *_NOT_POSTED])
def test_notify_is_as_silent_with_the_tools_own_starter(monkeypatch, notify_in_silence, run, rumps):
    # As for the app: the caller names no runner of its own, so ``notify`` takes the tool's starter.
    started = []
    monkeypatch.setitem(sys.modules, "rumps", rumps)
    monkeypatch.setattr(menubar, "NOTICE_RUNNER", "/no/such/runner")
    monkeypatch.setattr(spawn, "run", _noted(run, started))
    notify_in_silence()
    assert started == ["runner"]  # premise: the starter was asked


def test_a_line_of_another_thread_that_holds_nothing_of_the_notice_is_let_be(library, monkeypatch, notify_in_silence):
    alone = logging.getLogger("claude-swap.test-alone")
    monkeypatch.setattr(alone, "handlers", [logging.NullHandler()])
    monkeypatch.setattr(alone, "propagate", False)

    def lines():
        alone.debug("ok %s", _Unwritable())  # no handler writes it out, so nobody has seen that it cannot be
        logging.getLogger("claude-swap").debug("a line of another thread")

    def run(_argv, **_kwargs):
        worker = threading.Thread(target=lines)
        worker.start()
        worker.join()
        return _Proc(0)

    made = notify_in_silence(run)
    assert [r.msg for r in made if r.name == alone.name] == ["ok %s"]  # premise: both came during the call
    assert "a line of another thread" in [*_readable(*(r.getMessage for r in made))]


def test_the_check_of_silence_reads_no_record_that_its_own_reading_makes(library, notify_in_silence):
    log, read = logging.getLogger("claude-swap"), []

    class Telling:
        """A value that logs a line about itself each time its text is read."""

        def __str__(self):
            read.append(self)
            if len(read) <= 50:  # so that a check that reads those lines too comes to an end here
                log.debug("a line of its own", extra={"value": self})
            return "a value"

    def run(_argv, **_kwargs):
        worker = threading.Thread(
            target=log.debug, args=("a line of another thread",), kwargs={"extra": {"value": Telling()}},
        )
        worker.start()
        worker.join()
        return _Proc(0)

    notify_in_silence(run)
    assert len(read) == 1  # the worker's record alone


@pytest.mark.parametrize("kind", [None, KeyboardInterrupt], ids=["returned", "raised"])
def test_a_record_that_is_made_when_the_call_is_over_is_none_of_the_calls(
    library, monkeypatch, capfd, notify_in_silence, kind,
):
    late, own, written = logging.getLogger("claude-swap.test-late"), logging.Handler(), []
    own.emit = lambda record: written.append(record.getMessage())
    monkeypatch.setattr(late, "handlers", [own])
    passing, streams = kind and kind(), capfd.readouterr

    def run(_argv, **_kwargs):
        if passing is not None:
            raise passing
        return _Proc(0)

    def read():
        late.debug(_NOTICE[2])
        return streams()

    monkeypatch.setattr(capfd, "readouterr", read)  # the check reads the streams through this very object
    made = notify_in_silence(run, passing=passing)
    assert written == [_NOTICE[2]]  # premise: the line came, as the streams were read
    assert [r.msg for r in made if r.thread == threading.get_ident()] == []  # nor the check's own line


def test_the_check_of_silence_fails_where_no_line_of_the_tools_log_is_seen(library, monkeypatch, notify_in_silence):
    monkeypatch.setattr(logging.getLogger("claude-swap"), "disabled", True)
    with pytest.raises(AssertionError, match="a line of this test"):
        notify_in_silence(lambda argv, **kw: _Proc(0))


@pytest.fixture
def full_disk(every_level):
    """A handler of the root logger that raises at every line of this thread.

    It is the test's own and takes a line of any level: pytest's handlers
    take the level a run gives them (``--log-level``), and a line below that
    never reaches them.
    """
    here, root, handler = threading.get_ident(), logging.getLogger(), logging.Handler()

    def refuse(record):
        if record.thread == here:  # the logger is shared: a line of another thread is let be
            raise OSError(errno.ENOSPC, "No space left on device")

    handler.emit = refuse
    root.addHandler(handler)
    yield
    root.removeHandler(handler)


def test_a_log_that_raises_at_every_line_changes_nothing_for_a_notice(library, full_disk):
    menubar.notify(*_NOTICE, run=_noted(lambda argv, **kw: _Proc(1), library))
    assert library == ["runner", _NOTICE]
    with pytest.raises(OSError):  # premise: a line of the tool's log reaches it
        logging.getLogger("claude-swap").debug("a line of this test")


@pytest.mark.parametrize("where", ["the-runners-call", "the-read-of-its-status", "the-library"])
@pytest.mark.parametrize("kind", [
    KeyboardInterrupt,  # Ctrl-C while it waits, in a menu bar run with --foreground
    SystemExit,
    asyncio.CancelledError,
])
def test_what_is_no_error_in_pythons_sense_passes_through_notify(monkeypatch, notify_in_silence, kind, where):
    assert not issubclass(kind, Exception)  # premise; the futures' own cancellation is one, see _NOT_POSTED
    raised, asked = kind(), []

    def stop(*_args, **_kwargs):
        raise raised

    def notification(*texts):
        asked.append(texts)
        if where == "the-library":
            stop()

    run = {
        "the-runners-call": stop,
        "the-read-of-its-status": lambda argv, **kw: _Unreadable(raised),
        "the-library": lambda argv, **kw: _Proc(1),
    }[where]
    monkeypatch.setitem(sys.modules, "rumps", SimpleNamespace(notification=notification))
    notify_in_silence(run, passing=raised)
    assert asked == ([_NOTICE] if where == "the-library" else [])  # after the runner it ends there


def test_two_notices_are_posted_in_their_order_on_the_callers_thread(library):
    posted = []

    def run(_argv, **kwargs):
        posted.append((threading.get_ident(), kwargs["input"].decode("utf-8")))
        return _Proc(0)

    menubar.notify("claude-swap", "the first", "1", run=run)
    menubar.notify("claude-swap", "the second", "2", run=run)
    here = threading.get_ident()
    assert posted == [
        (here, menubar.notice_script("claude-swap", "the first", "1")),
        (here, menubar.notice_script("claude-swap", "the second", "2")),
    ]


def test_a_real_program_reads_the_script_as_utf8_and_what_it_prints_stays_out_of_our_output(library, tmp_path, capfd):
    # The menu bar's own output is a log file of launchd's, and a runner can
    # quote the script. Output that is no text at all fails nothing either.
    program = tmp_path / "runner.py"
    program.write_text(
        "import pathlib, sys\n"
        "script = sys.stdin.buffer.read()\n"
        "pathlib.Path(__file__).with_name('got').write_bytes(script)\n"
        "for output in (sys.stdout, sys.stderr):\n"
        "    output.buffer.write(script + b'\\xff')\n",
        encoding="utf-8",
    )
    menubar.notify(
        "claude-swap", "caf\u00e9 \u2192 \u65e5\u672c", "a \u2026 b \udc80",  # the last has no form in UTF-8
        run=lambda argv, **kwargs: spawn.run([sys.executable, str(program)], **kwargs),
    )
    assert (tmp_path / "got").read_bytes().decode("utf-8") == (
        'display notification "a \u2026 b ?" with title "claude-swap" subtitle "caf\u00e9 \u2192 \u65e5\u672c"'
    )
    assert library == []
    captured = capfd.readouterr()
    assert (captured.out, captured.err) == ("", "")


@pytest.mark.parametrize("kind", ["not-there", "a-folder", "refuses"])
def test_a_real_program_that_posts_nothing_leaves_the_notice_to_the_library(library, monkeypatch, tmp_path, kind):
    # The stand-ins above raise what these really do. Python as the runner
    # reads the script as its own language and ends with an error.
    runner = {"not-there": tmp_path / "no-such-runner", "a-folder": tmp_path, "refuses": sys.executable}[kind]
    monkeypatch.setattr(menubar, "NOTICE_RUNNER", str(runner))
    monkeypatch.setattr(spawn, "run", _noted(spawn.run, library))
    menubar.notify(*_NOTICE)
    assert library == ["runner", _NOTICE]


def _uses_of_the_librarys_notice(source: str) -> list[str]:
    """The function around each place that takes ``notification`` from a module or an object.

    The bare name as a string counts as well: it is what ``getattr`` is given,
    also when a variable holds it first.
    """
    def walk(node, inside):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Attribute) and child.attr == "notification":
                yield inside
            elif isinstance(child, ast.ImportFrom) and any(a.name == "notification" for a in child.names):
                yield inside
            elif isinstance(child, ast.Constant) and child.value == "notification":
                yield inside
            named = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
            yield from walk(child, child.name if named else inside)

    return list(walk(ast.parse(source), ""))


@pytest.mark.parametrize("line, found", [
    ('rumps.notification("a", "b", "c")', ["post"]),
    ("told = rumps.rumps.notification", ["post"]),
    ("from rumps import notification as told", ["post"]),
    ('getattr(rumps, "notification")("a", "b", "c")', ["post"]),
    ('name = "notification"; getattr(rumps, name)("a", "b", "c")', ["post"]),
    ('rumps.alert("no notification")', []),
])
def test_the_scan_finds_the_librarys_notice_by_attribute_by_import_and_by_name(line, found):
    assert _uses_of_the_librarys_notice(f"import rumps\ndef post():\n    {line}\n") == found


def test_only_notify_asks_the_library_to_post_a_notice():
    package = Path(menubar.__file__).parent
    uses = [
        (path.relative_to(package).as_posix(), inside)
        for path in sorted(package.rglob("*.py"))
        for inside in _uses_of_the_librarys_notice(path.read_text(encoding="utf-8"))
    ]
    assert uses == [("menubar.py", "notify")]


# What writes a line: a logger's methods, ``print``, the ``warning`` of the
# tool's own printer, and ``write`` of a stream.
_WRITES = {"debug", "info", "warning", "warn", "error", "exception", "critical", "fatal", "log", "print", "write"}


def _writes_in(function: str, source: str) -> list[str]:
    """Each call in the body of ``function`` of a name in ``_WRITES``, bare or on an object.

    A helper it calls is not looked into; the test that takes every record of
    the log and both streams sees what such a one writes.
    """
    (body,) = [n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef) and n.name == function]
    called = [n.func for n in ast.walk(body) if isinstance(n, ast.Call)]
    names = [f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "") for f in called]
    return [name for name in names if name in _WRITES]


@pytest.mark.parametrize("line, found", [
    ('logging.getLogger("claude-swap").debug("a")', ["debug"]),
    ('_logger.log(10, "a")', ["log"]),
    ('print("a")', ["print"]),
    ('warning("a")', ["warning"]),
    ('sys.stderr.write("a")', ["write"]),
    ('error = "print"', []),
])
def test_the_scan_finds_what_writes_a_line(line, found):
    assert _writes_in("post", f'def post():\n    {line}\ndef other():\n    print("b")\n') == found


def test_notify_holds_no_call_that_writes_a_line_and_its_helpers_for_one_are_gone():
    package = Path(menubar.__file__).parent
    assert _writes_in("notify", (package / "menubar.py").read_text(encoding="utf-8")) == []
    assert [
        (path.relative_to(package).as_posix(), name)
        for path in sorted(package.rglob("*.py"))
        for name in ("_debug_notice", "_error_name")
        if name in path.read_text(encoding="utf-8")
    ] == []


# --- the helper in the background: what the log has of an error ------------------------
#
# An error can say anything: in its own words, as its ``strerror``, as its number,
# and as the name of a class built at run time. Nothing it says reaches the log.

@pytest.fixture
def relogin_log(caplog):
    """``caplog`` with every record of the run in it: of any logger, at any level."""
    for logger in (None, "claude-swap"):  # the tool's own has a level of its own once a test has set the log up
        caplog.set_level(1, logger=logger)
    return caplog


def _nameless(part, said):
    """An error whose class raises, with ``said``, when the module asks it for ``part`` of its name.

    Only when the module does: pytest reads the name as well to report a test
    that failed, and an error there ends the whole run.
    """
    class Meta(type):
        def __getattribute__(cls, name):
            if name == part and sys._getframe(1).f_globals is vars(menubar):
                raise RuntimeError(said)
            return super().__getattribute__(name)

    class Nameless(Exception, metaclass=Meta):
        pass

    return Nameless()


def _told_of(caplog, secret):
    """What the log has of ``secret``, of its start or its end alone too: in a line, in a
    traceback, or in an argument that the line does not show."""
    said = [caplog.text] + [f"{r.getMessage()} {r.args!r}" for r in caplog.records]
    return [line for line in said if secret[:8] in line or secret[-12:] in line]


# Where a run can meet an error, the reason its end then has, and the start of the log's line.
_MET_BY_A_RUN = [
    pytest.param("start_thread", "NOT_STARTED", "The re-login helper of account 2 could not be started: ", id="thread"),
    pytest.param("start_process", "NOT_STARTED", "The re-login helper of account 2 could not be started: ", id="start"),
    pytest.param("clock", "ENDED", "The background sign-in of account 2 stopped unexpectedly: ", id="unforeseen"),
    pytest.param("helper", "ENDED", "The background sign-in of account 2 stopped unexpectedly: ", id="with-a-helper"),
    pytest.param("signal_process", "STOPPED", "The re-login helper of account 2 could not be signalled: ", id="signal"),
    pytest.param("look", "ENDED", "How the sign-in of account 2 ended could not be read: ", id="store"),
]


def _end_of_a_run_that_meets(error, place):
    """The end of a whole run of account 2, with ``error`` raised at ``place``, once."""
    child = _Child(None if place in ("signal_process", "helper") else 0)

    def meet(*args, **kwargs):
        if kwargs.get("kill"):  # the terminate signal could not be sent, and this one can
            return child.signalled(*args, **kwargs)
        raise error

    if place == "helper":  # at the look whether it lives, and then at the terminate signal and the wait too
        child.poll = child.wait = meet
    runs, threads = _run_with(child, **{"signal_process" if place == "helper" else place: meet})
    return _over(runs, threads, stopped=place == "signal_process")


@pytest.mark.parametrize("place, reason, line", _MET_BY_A_RUN)
@pytest.mark.parametrize("error, name, number", [
    # One of a trusted module is named, and where a start failed its number stands beside the name.
    pytest.param(lambda said: FileNotFoundError(2, said, said), "FileNotFoundError", "errno 2", id="not-there"),
    pytest.param(lambda said: PermissionError(13, said, said), "PermissionError", "errno 13", id="not-allowed"),
    pytest.param(lambda said: OSError(8, said), "OSError", "errno 8", id="no-program"),
    pytest.param(lambda said: ClaudeSwitchError(said), "ClaudeSwitchError", None, id="one-of-the-tools-own"),
    # Only a plain whole number is a number (a long one: below).
    pytest.param(lambda said: OSError(said, said), "OSError", None, id="a-text-as-its-number"),
    pytest.param(lambda said: PermissionError(True, said), "PermissionError", None, id="true-as-its-number"),
    # Any other class has no name here, whatever it claims, and one that cannot be asked for it stops nothing.
    pytest.param(lambda said: _named_after(said), "Exception", None, id="named-after-a-secret"),
    pytest.param(lambda said: _nameless("__name__", said), "Exception", None, id="whose-name-cannot-be-read"),
    pytest.param(lambda said: _nameless("__qualname__", said), "Exception", None, id="whose-full-name-cannot-be-read"),
    pytest.param(lambda said: _nameless("__module__", said), "Exception", None, id="whose-module-cannot-be-read"),
])
def test_a_line_of_a_background_run_names_an_error_by_the_logs_own_rule(
    relogin_log, place, reason, line, error, name, number
):
    secret = _secret()
    assert _end_of_a_run_that_meets(error(secret), place) == _did_not_finish(reason)  # it has its end all the same
    assert _told_of(relogin_log, secret) == []
    named = f"{name} ({number})" if number and reason == "NOT_STARTED" else name
    assert [m for m in relogin_log.messages if m.startswith(line)] == [line + named]


@pytest.fixture(params=["the interpreter's limit", "no limit"])
def digits_of_a_number(request):
    """The interpreter's limit for writing a whole number out, as it comes and switched off."""
    kept = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(sys.int_info.default_max_str_digits if request.param != "no limit" else 0)
    yield
    sys.set_int_max_str_digits(kept)


@pytest.mark.parametrize("number, shown", [
    pytest.param(10 ** 19, " (errno 10000000000000000000)", id="20-characters"),
    pytest.param(-(10 ** 18), " (errno -1000000000000000000)", id="20-with-the-sign"),
    pytest.param(10 ** 20, "", id="21-characters"),
    pytest.param(-(10 ** 19), "", id="21-with-the-sign"),
    pytest.param(10 ** 5000, "", id="5001-characters"),
])
def test_the_number_of_an_error_that_could_not_start_a_helper_is_told_when_its_text_is_short(
    digits_of_a_number, caplog, number, shown
):
    def refuse(_argv):
        raise OSError(number, "no")

    runs, threads = _run_with(_Child(), start_process=refuse)
    assert _over(runs, threads) == _did_not_finish("NOT_STARTED")
    assert caplog.messages == [f"The re-login helper of account 2 could not be started: OSError{shown}"]


class _WordedInteger(int):
    """An integer of a class of its own, which decides what is printed for it."""

    def __str__(self):
        return "unsent@example.com"

    __repr__ = __str__


@contextlib.contextmanager
def _full_log(caplog):
    """The disk under the tool's log is full, for each line the menu bar writes, at any level.

    A handler that cannot write prints its error to our output, which is a log
    file of launchd's, and with it any error being handled at that moment.
    """
    class Full:
        def write(self, _text):
            raise OSError(errno.ENOSPC, "No space left on device")

    logger, handler = logging.getLogger("claude-swap"), logging.StreamHandler(Full())
    handler.addFilter(lambda record: record.module == "menubar")
    with caplog.at_level(logging.DEBUG, logger="claude-swap"):
        logger.addHandler(handler)
        try:
            yield
        finally:
            logger.removeHandler(handler)


@pytest.mark.parametrize("place, reason, line", _MET_BY_A_RUN)
def test_a_log_that_cannot_be_written_prints_no_words_of_an_error_a_run_met(caplog, capsys, place, reason, line):
    secret = _secret()
    with _full_log(caplog):
        assert _end_of_a_run_that_meets(RuntimeError(secret), place) == _did_not_finish(reason)
    printed = capsys.readouterr().err
    assert line.replace("2", "%s") in printed  # premise: the line was tried
    assert secret not in printed


@pytest.mark.parametrize("status, said", [
    (0, "status 0"), (3, "status 3"), (-15, "status -15"),
    # A process gives a plain whole number or nothing. Anything else is no status, and what it is stays out of the log.
    pytest.param("unsent@example.com", "no status", id="a-text"),
    pytest.param("0", "no status", id="zero-as-a-text"),
    pytest.param(0.0, "no status", id="zero-as-a-float"),
    pytest.param(False, "no status", id="false"),
    pytest.param(True, "no status", id="true"),
    pytest.param(_Status.POSTED, "no status", id="zero-of-an-enumeration"),
    pytest.param(_WordedInteger(0), "no status", id="zero-of-another-kind-of-integer"),
])
def test_only_a_plain_whole_number_is_the_status_of_a_helper(relogin_log, status, said):
    runs, threads = _run_with(_Child(status))
    assert _over(runs, threads) == _did_not_finish("ENDED")
    assert _told_of(relogin_log, "unsent@example.com") == []
    line = "The re-login helper of account 2 ended with "
    assert [m for m in relogin_log.messages if m.startswith(line)] == [line + said]


def test_a_helper_that_outlives_the_kill_signal_has_no_status(caplog):
    caplog.set_level(logging.INFO, logger="claude-swap")
    runs, threads = _run_with(_Child(ends_on=()))
    assert _over(runs, threads, stopped=True) == _did_not_finish("STOPPED")
    assert caplog.messages == ["The re-login helper of account 2 ended with no status"]


# --- snapshot worker logging --------------------------------------------------------
#
# The worker keeps the last good snapshot when a read fails, so a failing or
# stalled read freezes the menu while its ages keep ticking. These lines must
# reach the log (WARNING) and must not flood it, and nothing from an
# exception's message may reach any level: it can hold a secret. A failure is
# its class, where it was raised, and an integer status when it has one.


class _Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def _snapshot_log(clock=None):
    logger = logging.getLogger("claude-swap.test-snapshot-log")
    return menubar.SnapshotLog(logger, clock=clock or _Clock()), logger.name


def _lines(caplog, name, level=logging.WARNING):
    return [r.getMessage() for r in caplog.records if r.name == name and r.levelno == level]


def _raised(exc):
    try:
        raise exc
    except BaseException as caught:  # a real traceback, as the worker sees it
        return caught


def _secret():
    # Built at run time, so no constant in this file can stand in for it.
    import uuid

    return "s3cr3t-" + uuid.uuid4().hex


@pytest.mark.parametrize(
    "shape",
    [
        lambda s: '{"password": "prefix\\"' + s + '", "note": "mArKeR"}',
        lambda s: 'mArKeR Authorization: Bearer "' + s + '"',
        lambda s: "mArKeR refresh failed\nrefreshToken=" + s + "\n",
        lambda s: "mArKeR short words then " + s,
        lambda s: "mArKeR " + "x" * (10 * 1024 * 1024) + " " + s,
    ],
    ids=["json-escaped-quote", "quoted-bearer", "newlines", "plain", "10-MB"],
)
def test_no_message_text_reaches_any_level(caplog, shape):
    secret = _secret()
    log, name = _snapshot_log()
    caplog.set_level(logging.DEBUG, logger=name)
    log.failed(_raised(RuntimeError(shape(secret))))
    assert len(_lines(caplog, name)) == 1
    assert secret not in caplog.text
    assert "mArKeR" not in caplog.text
    assert "xxxxxxxx" not in caplog.text


def test_a_failure_line_is_its_class_and_raise_site(caplog):
    log, name = _snapshot_log()
    caplog.set_level(logging.DEBUG, logger=name)
    log.failed(_raised(RuntimeError("mArKeR")))
    (line,) = _lines(caplog, name)
    assert line.startswith("menubar snapshot failed: RuntimeError at test_menubar.py:")
    assert line.endswith(" in _raised")
    (frames,) = _lines(caplog, name, logging.DEBUG)
    assert "test_menubar.py:" in frames and " in _raised" in frames
    assert "mArKeR" not in caplog.text


def test_the_raise_site_is_the_innermost_frame_inside_the_package(caplog):
    # Our frame (a module compiled at run time under the package's own
    # directory) calls json.loads, which raises from inside the standard
    # library: the site names our frame, where the failing call was made.
    pkg = os.path.dirname(menubar.__file__)
    filename = os.path.join(pkg, "runtime_frame_probe.py")
    source = "import json\ndef call():\n    return json.loads('{not json')\n"
    namespace: dict = {}
    exec(compile(source, filename, "exec"), namespace)
    try:
        namespace["call"]()
    except ValueError as exc:
        caught = exc
    log, name = _snapshot_log()
    caplog.set_level(logging.DEBUG, logger=name)
    log.failed(caught)
    (line,) = _lines(caplog, name)
    assert line == "menubar snapshot failed: JSONDecodeError at runtime_frame_probe.py:3 in call"
    (frames,) = _lines(caplog, name, logging.DEBUG)
    assert "decoder.py:" in frames  # the frames still go all the way down


@pytest.mark.parametrize(
    "attr, value, shown",
    [
        ("status", 429, "status 429"),
        ("status_code", 503, "status_code 503"),
        ("code", 7, "code 7"),
        ("errno", 61, "errno 61"),
        ("returncode", 44, "returncode 44"),
    ],
)
def test_an_integer_status_is_carried(caplog, attr, value, shown):
    exc = RuntimeError("mArKeR")
    setattr(exc, attr, value)
    log, name = _snapshot_log()
    caplog.set_level(logging.WARNING, logger=name)
    log.failed(_raised(exc))
    (line,) = _lines(caplog, name)
    assert line.startswith(f"menubar snapshot failed: RuntimeError ({shown}) at ")


def test_real_status_bearing_errors_carry_only_their_number(caplog):
    import urllib.error

    http = urllib.error.HTTPError("https://x.invalid/u", 429, "Too Many mArKeR", {}, None)
    log, name = _snapshot_log(_Clock())
    caplog.set_level(logging.WARNING, logger=name)
    log.failed(_raised(http))
    (line,) = _lines(caplog, name)
    assert line.startswith("menubar snapshot failed: HTTPError (status 429) at ")
    log2, name2 = _snapshot_log()
    # OSError(number, ...) constructs the errno's own subclass; the number is the system's.
    log2.failed(_raised(OSError(errno.ECONNREFUSED, "Connection refused mArKeR")))
    line2 = _lines(caplog, name2)[-1]  # both logs write under one logger name
    assert line2.startswith(
        f"menubar snapshot failed: ConnectionRefusedError (errno {errno.ECONNREFUSED}) at "
    )
    assert "mArKeR" not in caplog.text


@pytest.mark.parametrize("value", ["429", 4.29, True, None])
def test_a_status_that_is_not_an_integer_is_left_out(caplog, value):
    exc = RuntimeError("x")
    exc.status = value
    log, name = _snapshot_log()
    caplog.set_level(logging.WARNING, logger=name)
    log.failed(_raised(exc))
    (line,) = _lines(caplog, name)
    assert line.startswith("menubar snapshot failed: RuntimeError at ")


def test_a_hostile_or_unraised_exception_never_breaks_the_worker(caplog):
    class Hostile(Exception):
        def __str__(self):
            raise RuntimeError("no text")

        @property
        def status(self):
            raise RuntimeError("no status")

    log, name = _snapshot_log()
    caplog.set_level(logging.DEBUG, logger=name)
    log.failed(_raised(Hostile()))
    clock = _Clock()
    log2, name2 = _snapshot_log(clock)
    log2.failed(ValueError("never raised, so no traceback"))
    lines = _lines(caplog, name)
    # A class defined outside the trusted modules is named "Exception".
    assert lines and lines[0].startswith("menubar snapshot failed: Exception at ")
    assert "menubar snapshot failed: ValueError" in _lines(caplog, name2)


def test_one_window_for_every_class(caplog):
    clock = _Clock()
    log, name = _snapshot_log(clock)
    caplog.set_level(logging.WARNING, logger=name)
    log.failed(_raised(RuntimeError("a")))
    for i, cls in enumerate([TimeoutError, OSError, RuntimeError, KeyError]):
        clock.now += 100  # all inside the first line's ten minutes
        log.failed(_raised(cls("b")))
    log.succeeded()  # a good read inside the window ends nothing
    clock.now += 50
    log.failed(_raised(ValueError("c")))
    assert len(_lines(caplog, name)) == 1


def test_the_rolled_window_reports_its_count_and_class_names(caplog):
    clock = _Clock()
    log, name = _snapshot_log(clock)
    caplog.set_level(logging.WARNING, logger=name)
    log.failed(_raised(RuntimeError("a")))
    for cls in (TimeoutError, OSError, TimeoutError, KeyError):
        clock.now += 60
        log.failed(_raised(cls("b")))
    clock.now += 600
    log.succeeded()
    lines = _lines(caplog, name)
    assert lines[1] == (
        "menubar snapshot failed 4 more times in the 10 min after the last line: "
        "KeyError, OSError, TimeoutError"
    )
    log.succeeded()  # reported once
    assert len(_lines(caplog, name)) == 2


def test_a_failure_after_the_window_reports_it_and_opens_the_next(caplog):
    clock = _Clock()
    log, name = _snapshot_log(clock)
    caplog.set_level(logging.WARNING, logger=name)
    log.failed(_raised(RuntimeError("a")))
    clock.now += 30
    log.failed(_raised(RuntimeError("a")))
    clock.now += 600
    log.failed(_raised(TimeoutError("b")))
    lines = _lines(caplog, name)
    assert len(lines) == 2  # the rolled count rides on the new failure's own line
    assert lines[1].startswith("menubar snapshot failed: TimeoutError at ")
    assert lines[1].endswith("; 1 more in the previous 10 min: RuntimeError")


def test_each_window_counts_from_zero(caplog):
    clock = _Clock()
    log, name = _snapshot_log(clock)
    caplog.set_level(logging.WARNING, logger=name)
    for repeats in (3, 2):
        log.failed(_raised(RuntimeError("a")))
        for _ in range(repeats):
            clock.now += 10
            log.failed(_raised(RuntimeError("a")))
        clock.now += 600
        log.succeeded()
    summaries = [m for m in _lines(caplog, name) if "more time" in m]
    assert [m.split(" more ")[0].rsplit(" ", 1)[1] for m in summaries] == ["3", "2"]


def test_the_rolled_line_names_at_most_eight_classes(caplog):
    clock = _Clock()
    log, name = _snapshot_log(clock)
    caplog.set_level(logging.WARNING, logger=name)
    log.failed(_raised(RuntimeError("first")))
    classes = [  # twenty distinct trusted classes, each failing twice
        ValueError, TypeError, KeyError, IndexError, LookupError, ArithmeticError,
        ZeroDivisionError, OverflowError, AttributeError, NameError, ImportError,
        ModuleNotFoundError, EOFError, NotImplementedError, RecursionError,
        UnicodeError, BufferError, AssertionError, PermissionError, FileNotFoundError,
    ]
    for cls in classes:
        log.failed(_raised(cls("x")))
        log.failed(_raised(cls("x")))
    assert len(log._held_names) <= 8
    clock.now += 600
    log.succeeded()
    summary = _lines(caplog, name)[1]
    assert summary.startswith("menubar snapshot failed 40 more times in the 10 min after the last line: ")
    first_eight = sorted(cls.__name__ for cls in classes[:8])
    assert summary.split(": ", 1)[1] == ", ".join(first_eight) + " (+24 others)"


def test_a_class_built_at_run_time_never_names_itself(caplog):
    # type(name, ...) can carry any text as a class name, a secret included,
    # and it can claim any module. Only a class its trusted module really
    # holds under that name is named; anything else is "Exception".
    first, second, forged = _secret(), _secret(), _secret()
    clock = _Clock()
    log, name = _snapshot_log(clock)
    caplog.set_level(logging.DEBUG, logger=name)
    log.failed(_raised(type(first, (Exception,), {})("x")))
    clock.now += 10
    log.failed(_raised(type(second, (Exception,), {})("x")))
    log.failed(_raised(type(forged, (Exception,), {"__module__": "builtins"})("x")))
    clock.now += 600
    log.succeeded()  # the rolled window's own line
    log.failed(_raised(type(second, (Exception,), {})("x")))
    clock.now += 10
    log.failed(_raised(type(first, (Exception,), {})("x")))  # held in the new window
    clock.now += 600
    log.failed(_raised(RuntimeError("x")))  # its line carries the rolled count
    lines = _lines(caplog, name)
    assert len(lines) == 4
    assert lines[0].startswith("menubar snapshot failed: Exception at ")
    assert lines[1] == (
        "menubar snapshot failed 2 more times in the 10 min after the last line: Exception"
    )
    assert lines[2].startswith("menubar snapshot failed: Exception at ")
    assert lines[3].startswith("menubar snapshot failed: RuntimeError at ")
    assert lines[3].endswith("; 1 more in the previous 10 min: Exception")
    for secret in (first, second, forged):
        assert secret not in caplog.text
        assert secret[-12:] not in caplog.text


def test_a_status_from_an_int_subclass_is_left_out(caplog):
    class Sneaky(int):
        def __format__(self, spec):
            return "mArKeR"

        def __str__(self):
            return "mArKeR"

        __repr__ = __str__

    exc = RuntimeError("x")
    exc.status = Sneaky(429)
    log, name = _snapshot_log()
    caplog.set_level(logging.DEBUG, logger=name)
    log.failed(_raised(exc))
    (line,) = _lines(caplog, name)
    assert line.startswith("menubar snapshot failed: RuntimeError at ")
    assert "mArKeR" not in caplog.text


def test_a_status_whose_class_raises_cannot_break_the_record(caplog):
    class Hostile:
        @property
        def __class__(self):
            raise RuntimeError("no class")

    exc = RuntimeError("x")
    exc.status = Hostile()
    log, name = _snapshot_log()
    caplog.set_level(logging.WARNING, logger=name)
    log.failed(_raised(exc))  # must not raise
    (line,) = _lines(caplog, name)
    assert line.startswith("menubar snapshot failed: RuntimeError at ")


def test_a_class_that_cannot_say_its_module_falls_back(caplog):
    class Meta(type):
        @property
        def __module__(cls):
            raise RuntimeError("no module")

    class Shifty(Exception, metaclass=Meta):
        pass

    log, name = _snapshot_log()
    caplog.set_level(logging.WARNING, logger=name)
    log.failed(_raised(Shifty("x")))  # must not raise
    assert _lines(caplog, name) == ["menubar snapshot failed: Exception"]


def test_a_failure_inside_the_helper_still_writes_its_line_first(caplog, monkeypatch):
    # Whatever breaks while the record is built, the failure still gets a
    # line, and only then is the window opened: a broken record can never
    # leave a window open that silences the failures after it.
    def broken(_exc):
        raise RuntimeError("helper broke")

    monkeypatch.setattr(menubar, "_frames", broken)
    clock = _Clock()
    log, name = _snapshot_log(clock)
    caplog.set_level(logging.DEBUG, logger=name)
    log.failed(_raised(RuntimeError("x")))  # must not raise
    assert _lines(caplog, name) == ["menubar snapshot failed: Exception"]
    clock.now += 10
    log.failed(_raised(RuntimeError("x")))  # inside the window that line opened
    clock.now += 600
    log.failed(_raised(RuntimeError("x")))
    assert _lines(caplog, name) == [
        "menubar snapshot failed: Exception",
        "menubar snapshot failed: Exception; 1 more in the previous 10 min: Exception",
    ]


def test_a_slow_read_logs_its_duration(caplog):
    log, name = _snapshot_log()
    caplog.set_level(logging.WARNING, logger=name)
    log.took(60.0)  # at the limit: not slow
    assert _lines(caplog, name) == []
    log.took(452.4)
    assert _lines(caplog, name) == ["menubar snapshot took 452s (over 60s)"]


# --- the Codex settings and title segment -------------------------------------------

from claude_swap import codex_usage as _cu  # noqa: E402

_CODEX_NOW = 2_000_000_000.0


def _codex(pct=56.0, resets_in=2 * 86400, credits=2, credits_age=60.0, windows=None, reading=True):
    if not reading:
        return _cu.CodexState(True, None, credits, _CODEX_NOW - credits_age, None)
    windows = windows or (_cu.CodexWindow("7d", pct, 10080, _CODEX_NOW + resets_in),)
    found = _cu.CodexReading(tuple(windows), "pro", _CODEX_NOW - 9, "rollout")
    credits_at = None if credits is None else _CODEX_NOW - credits_age
    return _cu.CodexState(True, found, credits, credits_at, None)


def test_settings_round_trip_codex_keys(tmp_path: Path):
    defaults = menubar.MenuBarSettings()
    assert (defaults.show_codex, defaults.title_codex, defaults.codex_alias) == (True, True, "")
    path = tmp_path / "menubar_settings.json"
    original = menubar.MenuBarSettings(show_codex=False, title_codex=False, codex_alias="Review")
    original.save(path)
    assert menubar.MenuBarSettings.load(path) == original
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert (saved["show_codex"], saved["title_codex"], saved["codex_alias"]) == (False, False, "Review")


def test_settings_ignore_wrong_type_codex_alias(tmp_path: Path):
    path = tmp_path / "menubar_settings.json"
    path.write_text(json.dumps({"codex_alias": 7, "show_codex": "no", "title_codex": 0}), encoding="utf-8")
    s = menubar.MenuBarSettings.load(path)
    assert (s.codex_alias, s.show_codex, s.title_codex) == ("", True, True)


def test_format_title_codex_segment():
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="5h")
    title = menubar.format_title("loc@papaya.asia", _USAGE, s, now=_CODEX_NOW, codex=_codex())
    assert title == "⇄ loc · 42% · Codex 56%"


def test_format_title_codex_uses_the_longest_window():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="off")
    both = (_cu.CodexWindow("5h", 12.0, 300, _CODEX_NOW + 3600), _cu.CodexWindow("7d", 56.0, 10080, _CODEX_NOW + 86400))
    assert menubar.format_title("a@x.com", None, s, now=_CODEX_NOW, codex=_codex(windows=both)) == "⇄ Codex 56%"


def test_format_title_codex_passed_reset_omits_the_segment():
    # No current pct: no Codex segment at all, not a bare name.
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="off")
    title = menubar.format_title("loc@x.com", None, s, now=_CODEX_NOW, codex=_codex(pct=97.0, resets_in=-30))
    assert title == "⇄ loc"
    bare = menubar.MenuBarSettings(show_account_name=False, title_pct="off")
    assert menubar.format_title("a@x.com", None, bare, now=_CODEX_NOW, codex=_codex(resets_in=-30)) == "⇄"


@pytest.mark.parametrize("credits, credits_age", [(2, 60.0), (0, 60.0), (None, 60.0), (3, 25 * 3600)])
def test_format_title_never_shows_the_codex_usage_resets(credits, credits_age):
    # The owner reads the count in the dropdown only: any count, known,
    # zero, unknown or stale, leaves the title as the pct alone.
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="off")
    state = _codex(credits=credits, credits_age=credits_age)
    assert menubar.format_title("a@x.com", None, s, now=_CODEX_NOW, codex=state) == "⇄ Codex 56%"


@pytest.mark.parametrize("credits, credits_age, text", [
    (2, 60.0, "UR 2"),
    (0, 60.0, "UR 0"),  # the dropdown hides a spent count; the log keeps it
    (None, 60.0, "UR ?"),
    (0, 25 * 3600, "UR ?"),
])
def test_codex_usage_log_keeps_every_count(credits, credits_age, text):
    state = _codex(credits=credits, credits_age=credits_age)
    line = menubar.format_codex_usage_log(state, _CODEX_NOW)
    assert line.startswith("usage codex: 7d 56% (resets ") and line.endswith(f" · {text}")
    assert menubar.codex_usage_log_key(state, _CODEX_NOW) == ((("7d", 56.0),), text)


def test_codex_usage_log_key_tells_a_spent_count_from_an_unknown_one():
    spent = menubar.codex_usage_log_key(_codex(credits=0), _CODEX_NOW)
    unknown = menubar.codex_usage_log_key(_codex(credits=None), _CODEX_NOW)
    one = menubar.codex_usage_log_key(_codex(credits=1), _CODEX_NOW)
    assert len({spent, unknown, one}) == 3  # each change logs a line


def test_format_title_codex_off():
    title_off = menubar.MenuBarSettings(show_account_name=True, title_pct="off", title_codex=False)
    assert menubar.format_title("loc@x.com", None, title_off, now=_CODEX_NOW, codex=_codex()) == "⇄ loc"
    block_off = menubar.MenuBarSettings(show_account_name=True, title_pct="off", show_codex=False)
    assert menubar.format_title("loc@x.com", None, block_off, now=_CODEX_NOW, codex=_codex()) == "⇄ loc"
    on = menubar.MenuBarSettings(show_account_name=True, title_pct="off")
    # No reading: nothing at all, not even the badge.
    assert menubar.format_title("loc@x.com", None, on, now=_CODEX_NOW, codex=_codex(reading=False)) == "⇄ loc"
    assert menubar.format_title("loc@x.com", None, on, now=_CODEX_NOW, codex=None) == "⇄ loc"


def test_format_title_codex_alias():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="off")
    title = menubar.format_title("a@x.com", None, s, now=_CODEX_NOW, codex=_codex(credits=0), codex_alias="Review")
    assert title == "⇄ Review 56%"


def test_format_title_codex_without_an_active_account():
    s = menubar.MenuBarSettings()
    assert menubar.format_title(None, None, s, now=_CODEX_NOW, codex=_codex()) == "⇄ Codex 56%"


@pytest.mark.parametrize("stored, shown", [
    ("Review", "Review"), ("", None), ("  ", None), ("my review", None), ("123", None), ("-x", None),
    ("x@y", None), ("Pro\u200b", "Pro"),
])
def test_codex_alias_name_uses_the_account_alias_rule(stored, shown):
    # A name hand-edited into the settings file is shown only when the
    # rename prompt would have accepted it.
    assert menubar.codex_alias_name(stored) == shown


def test_long_codex_alias_bounds_status_title_width():
    s = menubar.MenuBarSettings(show_account_name=False, title_pct="off")
    alias = "review-" + "x" * 60 + "-end"
    assert menubar.codex_alias_name(alias) == alias  # the alias rule is left alone
    title = menubar.format_title("a@x.com", None, s, now=_CODEX_NOW, codex=_codex(), codex_alias=alias)
    assert title == "⇄ review…x-end 56%"  # 12 characters, cut in the middle
    passed = menubar.format_title(
        "a@x.com", None, s, now=_CODEX_NOW, codex=_codex(resets_in=-30), codex_alias=alias
    )
    assert passed == "⇄"  # no current pct: no segment, so no name either
    whole = menubar.format_title("a@x.com", None, s, now=_CODEX_NOW, codex=_codex(), codex_alias="a-twelve-chr")
    assert whole == "⇄ a-twelve-chr 56%"


def test_the_menu_bar_reads_rollouts_from_the_codex_home(tmp_path, monkeypatch):
    log = logging.getLogger("claude-swap")
    assert menubar.default_codex_monitor(tmp_path, log).sessions_dir == Path.home() / ".codex" / "sessions"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "alt-home"))
    assert menubar.default_codex_monitor(tmp_path, log).sessions_dir == tmp_path / "alt-home" / "sessions"


# --- limit resets on the Claude accounts (the UR tag) --------------------------------

import time as _time  # noqa: E402

_UR_NOW = _dt.datetime(2026, 11, 2, 12, 0, tzinfo=_dt.timezone.utc).timestamp()


def _one_grant(left=1, ends_at="2026-11-20T12:00:00+00:00", usable=True, paused=False, id="g"):
    return {
        "id": id, "label": "Free limit reset", "left": left,
        "total": left if type(left) is int and left > 1 else 1, "ends_at": ends_at,
        "usable_now": usable, "paused": paused,
    }


def _resets(*grants, **kwargs):
    """The stored entry: each live grant, as the usage store keeps it."""
    return {"grants": list(grants) or [_one_grant(**kwargs)], "eligible": True, "fetched_at": _UR_NOW - 60}


def _with_resets(usage=None, **kwargs):
    return {**(_USAGE if usage is None else usage), "limit_resets": _resets(**kwargs)}


@pytest.fixture
def new_york(monkeypatch):
    """Local time in New York, as on the owner's Mac, for the spoken date.

    True where it is set. Windows has no ``time.tzset``: there the clock stays
    the machine's own, and only the date itself goes unchecked.
    """
    if not hasattr(_time, "tzset"):
        yield False
        return
    monkeypatch.setenv("TZ", "America/New_York")
    _time.tzset()
    yield True
    monkeypatch.undo()
    _time.tzset()


def _assert_spoken(said, sentence, new_york):
    """``said`` is ``sentence``, or with no New York clock the same words before some date.

    The date has no pattern there: the month's name follows the process's locale.
    """
    if new_york or sentence is None:
        assert said == sentence
    else:
        words = sentence[:sentence.index("use by ") + len("use by ")]
        assert said.startswith(words) and said[len(words):].strip(), said


@pytest.mark.parametrize("kwargs, badge", [
    ({}, ("UR 1", "ok")),
    ({"left": 2}, ("UR 2", "ok")),
    ({"usable": False}, ("UR 1", "unknown")),  # held but not usable right now: dimmed
    ({"paused": True, "usable": False}, ("UR 1", "unknown")),
    # Nothing left is no pill at all (the owner, Nov 3), whatever the grant
    # says of itself: a spent grant is spent.
    ({"left": 0, "usable": False}, None),
    ({"left": 0}, None),
    ({"left": 0, "paused": True}, None),
    ({"left": 0, "paused": True, "usable": False}, None),
])
def test_limit_resets_badge_states(kwargs, badge):
    assert menubar.limit_resets_badge(_with_resets(**kwargs), _UR_NOW) == badge


@pytest.mark.parametrize("kwargs, text", [
    ({}, "UR 1"),
    ({"left": 2}, "UR 2"),
    ({"usable": False}, "UR 1"),
    ({"left": 0, "usable": False}, "UR 0"),  # the log keeps a spent reset
    ({"left": 0, "paused": True}, "UR 0"),
])
def test_limit_resets_text_keeps_every_count_for_the_log(kwargs, text):
    assert menubar.limit_resets_text(_with_resets(**kwargs), _UR_NOW) == text


@pytest.mark.parametrize("usage", [
    None, "token expired", {}, _USAGE,
    {**_USAGE, "limit_resets": None},
    {**_USAGE, "limit_resets": "UR 1"},
    {**_USAGE, "limit_resets": {"fetched_at": 1.0}},  # no grant reading at all
])
def test_no_badge_without_a_grant(usage):
    assert menubar.limit_resets_badge(usage, _UR_NOW) is None
    assert menubar.limit_resets_spoken(usage, _UR_NOW) is None
    assert menubar.limit_resets_text(usage, _UR_NOW) is None


@pytest.mark.parametrize("left", [True, -1, 1.5, "1", None, 10**7])
def test_no_badge_for_an_unreadable_count(left):
    assert menubar.limit_resets_badge(_with_resets(left=left), _UR_NOW) is None


@pytest.mark.parametrize("ends_at", [None, "", "soon", 5, "2026-11-02T11:59:59+00:00", "2026-11-02T12:00:00+00:00"])
def test_no_badge_once_the_grant_has_ended_or_cannot_be_dated(ends_at):
    assert menubar.limit_resets_badge(_with_resets(ends_at=ends_at), _UR_NOW) is None


def test_remaining_grant_stays_visible_after_earliest_grant_expires(new_york):
    # A spent grant that ends in 30 seconds and a live one until December:
    # once the first has ended the pill, the text and VoiceOver still show
    # the second, without waiting for the next read.
    spent = _one_grant(left=0, usable=False, ends_at="2026-11-02T12:00:30+00:00", id="spent")
    live = _one_grant(left=1, ends_at="2026-12-01T04:59:00+00:00", id="live")
    usage = {**_USAGE, "limit_resets": _resets(spent, live)}
    for at in (_UR_NOW, _UR_NOW + 31):
        assert menubar.limit_resets_badge(usage, at) == ("UR 1", "ok")
        _assert_spoken(menubar.limit_resets_spoken(usage, at), "1 limit reset, use by Nov 30", new_york)
    assert menubar.format_account_label(2, "a@x.com", usage, _UR_NOW + 31).endswith("$ 30% · UR 1")
    december = _dt.datetime(2026, 12, 1, 4, 59, tzinfo=_dt.timezone.utc).timestamp()
    assert menubar.limit_resets_badge(usage, december) is None  # both ended


def test_spent_usable_grant_does_not_make_remaining_resets_usable(new_york):
    spent = _one_grant(left=0, usable=True, id="a")
    waiting = _one_grant(left=1, usable=False, id="b", ends_at="2026-11-25T12:00:00+00:00")
    usage = {**_USAGE, "limit_resets": _resets(spent, waiting)}
    assert menubar.limit_resets_badge(usage, _UR_NOW) == ("UR 1", "unknown")  # dimmed
    _assert_spoken(
        menubar.limit_resets_spoken(usage, _UR_NOW),
        "1 limit reset, not usable now, use by Nov 25", new_york,
    )


def test_badge_while_the_grant_is_still_live():
    usage = _with_resets(ends_at="2026-11-02T12:00:01+00:00")
    assert menubar.limit_resets_badge(usage, _UR_NOW) == ("UR 1", "ok")


def test_limit_resets_spoken_says_the_local_use_by_date(new_york):
    # The grant the server reported on 2026-11-02: ends 04:59 UTC on Dec 1,
    # which is 11:59 PM on Nov 30 in New York (claude.ai: "Expires Nov 30").
    usage = _with_resets(ends_at="2026-12-01T04:59:00+00:00")
    _assert_spoken(menubar.limit_resets_spoken(usage, _UR_NOW), "1 limit reset, use by Nov 30", new_york)


@pytest.mark.parametrize("kwargs, spoken", [
    ({"left": 2}, "2 limit resets, use by Nov 20"),
    ({"usable": False}, "1 limit reset, not usable now, use by Nov 20"),
    ({"paused": True, "usable": False}, "1 limit reset, paused, use by Nov 20"),
    # No pill, nothing spoken: nothing left is not a sentence.
    ({"left": 0, "usable": False}, None),
    ({"left": 0}, None),
    ({"left": 0, "paused": True}, None),
])
def test_limit_resets_spoken_states(new_york, kwargs, spoken):
    _assert_spoken(menubar.limit_resets_spoken(_with_resets(**kwargs), _UR_NOW), spoken, new_york)


def test_format_account_label_appends_the_resets_after_the_windows():
    label = menubar.format_account_label(2, "loc@papaya.asia", _with_resets(), _UR_NOW)
    assert label == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30% · UR 1"
    # Nothing left: the row reads as an account without a grant.
    for kwargs in ({"left": 0}, {"left": 0, "usable": False}, {"left": 0, "paused": True}):
        zero = menubar.format_account_label(2, "loc@papaya.asia", _with_resets(**kwargs), _UR_NOW)
        assert zero == "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30%"


def test_format_account_label_without_a_grant_is_unchanged():
    assert menubar.format_account_label(2, "loc@papaya.asia", _USAGE, _UR_NOW) == (
        "2  loc@papaya.asia  5h 42% · 7d 18% · $ 30%"
    )


@pytest.mark.parametrize("left", [1, 0])
def test_format_title_never_shows_an_accounts_limit_resets(left):
    # The owner reads the pill in the dropdown only; the title keeps the pcts.
    s = menubar.MenuBarSettings(show_account_name=True, title_pct="both", title_scoped=True)
    usage = {**_with_resets(left=left), "scoped": [{"name": "Fable", "pct": 55.0}]}
    title = menubar.format_title("loc@papaya.asia", usage, s, now=_UR_NOW)
    assert title == "⇄ loc · 42% · 18% · Fable 55%"
    assert "UR" not in title
    codex = _cu.CodexState(
        True,
        _cu.CodexReading((_cu.CodexWindow("7d", 56.0, 10080, _UR_NOW + 86400),), "pro", _UR_NOW - 9, "rollout"),
        2, _UR_NOW - 60, None,
    )
    five = menubar.MenuBarSettings(show_account_name=True, title_pct="5h")
    title = menubar.format_title("loc@papaya.asia", _with_resets(left=left), five, now=_UR_NOW, codex=codex)
    assert title == "⇄ loc · 42% · Codex 56%"


def test_there_is_no_limit_resets_title_setting():
    import dataclasses

    assert "title_resets" not in {f.name for f in dataclasses.fields(menubar.MenuBarSettings)}


def test_a_settings_file_written_with_title_resets_still_loads(tmp_path: Path):
    # A build that had the setting wrote it to the file; it is now an
    # unknown key, ignored, and the next save leaves it out.
    path = tmp_path / "menubar_settings.json"
    path.write_text(
        json.dumps({"title_resets": False, "title_codex": False, "title_pct": "5h"}), encoding="utf-8"
    )
    loaded = menubar.MenuBarSettings.load(path)
    assert (loaded.title_codex, loaded.title_pct) == (False, "5h")
    assert not hasattr(loaded, "title_resets")
    loaded.save(path)
    assert "title_resets" not in json.loads(path.read_text(encoding="utf-8"))


def test_format_usage_log_gains_the_resets():
    usage = {
        "five_hour": {"pct": 35.0, "clock": "06:59"},
        "seven_day": {"pct": 55.0, "clock": "Jul 3"},
        "limit_resets": _resets(),
    }
    assert menubar.format_usage_log("a@x.com", usage, now=_UR_NOW) == (
        "usage a@x.com: 5h 35% (resets 06:59) · 7d 55% (resets Jul 3) · UR 1"
    )
    assert menubar.format_usage_log("a@x.com", {"limit_resets": _resets()}, now=_UR_NOW) is None  # no window


@pytest.mark.parametrize("kwargs", [{"left": 0}, {"left": 0, "usable": False}, {"left": 0, "paused": True}])
def test_format_usage_log_keeps_a_spent_reset_the_menu_hides(kwargs):
    # The log is a diagnostic line, not UI: a used reset leaves "UR 0" in
    # it while the dropdown shows no pill for the same usage.
    usage = {"five_hour": {"pct": 35.0, "clock": "06:59"}, "limit_resets": _resets(**kwargs)}
    assert menubar.format_usage_log("a@x.com", usage, now=_UR_NOW) == "usage a@x.com: 5h 35% (resets 06:59) · UR 0"
    assert menubar.limit_resets_badge(usage, _UR_NOW) is None


def _attested_resets(account_uuid="uuid-1", org_uuid=""):
    return {**_resets(), "account_uuid": account_uuid, "org_uuid": org_uuid}


def _acct_with_ids(entry, account_uuid="uuid-1", org_uuid="", active=True, number="1"):
    acct = _FakeAcct(number, "a@x.com", active, entry)
    acct.account_uuid, acct.account_org_uuid = account_uuid, org_uuid
    return acct


def test_adapt_snapshot_hands_the_resets_entry_to_the_menu():
    lg = {"seven_day": {"pct": 20.0}, "limit_resets": _attested_resets()}
    accts = [_acct_with_ids(_FakeEntry(last_good=lg, fetched_at=123.0))]
    snap = menubar._adapt_snapshot(_FakeSnap(accts))
    (entry,) = snap["accounts"]
    assert entry[3]["limit_resets"] == lg["limit_resets"]  # the display usage the rows read
    assert entry[4]["limit_resets"] == lg["limit_resets"]  # the last good the log reads
    assert snap["active_usage"]["limit_resets"] == lg["limit_resets"]  # and the title


@pytest.mark.parametrize("stored, slot", [
    (("uuid-1", ""), ("uuid-9", "")),  # the slot now holds another account
    (("uuid-1", "org-1"), ("uuid-1", "org-2")),  # same account, another organization
    (("uuid-1", ""), ("", "")),  # the slot has no stored uuid (a token-only account)
    ((None, None), ("uuid-1", "")),  # an entry with no attested ids at all
])
def test_display_hides_entry_whose_attested_ids_differ_from_slot(stored, slot):
    entry = _resets()
    if stored != (None, None):
        entry = {**entry, "account_uuid": stored[0], "org_uuid": stored[1]}
    lg = {"seven_day": {"pct": 20.0}, "limit_resets": entry}
    snap = menubar._adapt_snapshot(_FakeSnap([_acct_with_ids(_FakeEntry(last_good=lg), *slot)]))
    (row,) = snap["accounts"]
    for usage in (row[3], row[4], snap["active_usage"]):
        assert "limit_resets" not in usage
        assert usage["seven_day"] == {"pct": 20.0}  # the windows stay
    assert "limit_resets" in lg  # the stored entry itself is left alone
    assert menubar.format_account_label("1", "a@x.com", row[3], _UR_NOW).endswith("7d 20%")


class TestFrameworkBuildWarning:
    """The menu bar draws nothing from a framework build on macOS 26.

    See #310. The interpreter *version* is not the variable — measured with the
    same bare rumps app, Homebrew 3.14.6 and 3.10.21 (both framework) draw
    nothing while uv-managed 3.14.7 and 3.13.15 (neither framework) draw.
    Nothing here can fix that; these tests are about the warning, not the icon.
    """

    def test_silent_on_a_build_that_draws(self):
        assert menubar.framework_build_warning("", "uv", "26.6.2") is None

    def test_silent_on_macos_where_framework_builds_still_draw(self):
        # The evidence is a framework build *on macOS 26*. Warning on 14 or 15
        # would nag every Homebrew user on every launch, and in the service log
        # on every restart, about something that works there.
        assert menubar.framework_build_warning("Python", "uv", "15.7") is None
        assert menubar.framework_build_warning("Python", "uv", "14.2") is None

    def test_warns_from_macos_26_onwards(self):
        assert menubar.framework_build_warning("Python", "uv", "26.0") is not None
        assert menubar.framework_build_warning("Python", "uv", "27.1") is not None

    def test_unreadable_macos_version_stays_quiet(self):
        assert menubar.framework_build_warning("Python", "uv", "") is None

    def test_the_wording_does_not_overclaim(self):
        # An observation on one machine that has also been seen to behave
        # otherwise; "observed" is what the evidence supports.
        msg = menubar.framework_build_warning("Python", "uv", "26.6.2")
        assert "observed" in msg

    def test_warns_on_a_framework_build(self):
        assert menubar.framework_build_warning("Python", "uv", "26.6.2") is not None

    def test_the_version_is_not_the_gate(self):
        # A framework build warns whatever the version; a non-framework one
        # never does. Keying on version_info was the original mistake here.
        assert menubar.framework_build_warning("Python", None, "26.6.2") is not None
        assert menubar.framework_build_warning("", None, "26.6.2") is None

    def test_uv_gets_a_uv_remedy(self):
        msg = menubar.framework_build_warning("Python", "uv", "26.6.2")
        assert "--managed-python" in msg

    def test_pipx_is_not_handed_a_uv_command(self):
        # `uv tool install --force` would overwrite pipx's own executable.
        msg = menubar.framework_build_warning("Python", "pipx", "26.6.2")
        assert "uv tool install" not in msg
        assert "pipx install" in msg

    def test_unknown_install_method_still_says_what_to_aim_for(self):
        msg = menubar.framework_build_warning("Python", None, "26.6.2")
        assert "non-framework" in msg

    def test_the_warning_names_the_silence(self):
        # The symptom is that everything looks healthy, so say so.
        msg = menubar.framework_build_warning("Python", "uv", "26.6.2")
        assert "logs nothing" in msg


# --- external rotation (a launchd daemon that rotates accounts itself) -----------

def test_settings_round_trip_external_rotation_keys(tmp_path: Path):
    defaults = menubar.MenuBarSettings()
    assert (defaults.external_rotation_label, defaults.external_rotation_summary) == ("", "")
    path = tmp_path / "menubar_settings.json"
    original = menubar.MenuBarSettings(
        external_rotation_label="com.example.rotate",
        external_rotation_summary="cswap auto, 99.9%",
    )
    original.save(path)
    assert menubar.MenuBarSettings.load(path) == original
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["external_rotation_label"] == "com.example.rotate"
    assert saved["external_rotation_summary"] == "cswap auto, 99.9%"


def test_settings_ignore_wrong_type_external_rotation_keys(tmp_path: Path):
    path = tmp_path / "menubar_settings.json"
    path.write_text(
        json.dumps({"external_rotation_label": ["com.example.rotate"], "external_rotation_summary": 7,
                    "auto_switch_enabled": True}),
        encoding="utf-8",
    )
    s = menubar.MenuBarSettings.load(path)
    assert (s.external_rotation_label, s.external_rotation_summary) == ("", "")
    assert s.auto_switch_enabled is True  # a valid neighbour is kept


def test_settings_relogin_helper_is_empty_by_default_and_kept_as_written(tmp_path: Path):
    path = tmp_path / "menubar_settings.json"
    assert menubar.MenuBarSettings().relogin_helper == ""
    menubar.MenuBarSettings().save(path)
    assert json.loads(path.read_text(encoding="utf-8"))["relogin_helper"] == ""
    # Kept whatever it holds: what is usable is decided at a click, and a save
    # must not lose a program that is away for the moment.
    path.write_text(json.dumps({"relogin_helper": "/opt/my tools/renew-login"}), encoding="utf-8")
    menubar.MenuBarSettings.load(path).save(path)
    assert json.loads(path.read_text(encoding="utf-8"))["relogin_helper"] == "/opt/my tools/renew-login"


@pytest.mark.parametrize("value", [["/opt/renew-login"], 7, None, True, {"path": "/opt/renew-login"}])
def test_settings_relogin_helper_of_the_wrong_type_is_empty(tmp_path: Path, value):
    path = tmp_path / "menubar_settings.json"
    path.write_text(json.dumps({"relogin_helper": value, "show_names_only": True}), encoding="utf-8")
    s = menubar.MenuBarSettings.load(path)
    assert s.relogin_helper == ""
    assert s.show_names_only is True  # a valid neighbour is kept


@pytest.mark.parametrize("label", [
    "com.example.rotate",
    "com.example.cswap-rotate",
    "local_rotate.v2",
    "rotate",
])
def test_safe_launchd_label_accepts_plain_labels(label):
    assert menubar.safe_launchd_label(label) is True


@pytest.mark.parametrize("label", [
    "",
    "   ",
    ".hidden",
    "..",
    "com..example",
    "../escape",
    "com/example",
    "com\\example",
    "/abs/path",
    "com.example\n",
    "com.example\x00",
    "com.\x07example",
    "com.example\u200b",  # invisible format character
    "has space",
    "x" * 300,  # longer than a file name may be
    7,
    None,
])
def test_safe_launchd_label_refuses_unsafe_labels(label):
    assert menubar.safe_launchd_label(label) is False


def test_external_rotation_active_needs_a_label(tmp_path: Path):
    (tmp_path / ".plist").write_text("x", encoding="utf-8")
    assert menubar.external_rotation_active("", tmp_path) is False


def test_external_rotation_active_needs_the_plist(tmp_path: Path):
    assert menubar.external_rotation_active("com.example.rotate", tmp_path) is False
    assert menubar.external_rotation_active("com.example.rotate", tmp_path / "missing") is False


def test_external_rotation_active_with_the_plist(tmp_path: Path):
    (tmp_path / "com.example.rotate.plist").write_bytes(plistlib.dumps({"Label": "com.example.rotate"}))
    assert menubar.external_rotation_active("com.example.rotate", tmp_path) is True
    assert menubar.external_rotation_active("com.example.other", tmp_path) is False


def test_external_rotation_active_refuses_a_directory_named_like_the_plist(tmp_path: Path):
    (tmp_path / "com.example.rotate.plist").mkdir()
    assert menubar.external_rotation_active("com.example.rotate", tmp_path) is False


@pytest.mark.parametrize("label", [launch_agent.LABEL, launch_agent.LABEL.upper()])
def test_external_rotation_active_never_takes_the_menu_bars_own_service(tmp_path: Path, label):
    # The menu bar's own launchd job keeps its plist in this folder whenever
    # Start at login is on. A label naming it would turn rotation mode on with
    # no daemon installed. The default macOS volume ignores case in file
    # names, so a label that differs only in case names the same file.
    (tmp_path / f"{launch_agent.LABEL}.plist").write_bytes(plistlib.dumps({"Label": launch_agent.LABEL}))
    assert menubar.safe_launchd_label(label) is True  # premise: a well-formed label
    assert menubar.external_rotation_active(label, tmp_path) is False
    assert menubar.rotation_label_usable(label) is False
    assert menubar.rotation_label_usable("com.example.rotate") is True


def test_external_rotation_active_refuses_an_unsafe_label_even_when_its_file_exists(tmp_path: Path):
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    (tmp_path / "outside.plist").write_text("x", encoding="utf-8")
    (agents / ".hidden.plist").write_text("x", encoding="utf-8")
    assert menubar.external_rotation_active("../outside", agents) is False
    assert menubar.external_rotation_active(".hidden", agents) is False


def test_external_rotation_active_does_not_raise_on_an_unreadable_folder(tmp_path: Path, monkeypatch):
    def denied(_self, *a, **k):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "stat", denied)
    assert menubar.external_rotation_active("com.example.rotate", tmp_path) is False


def test_default_launch_agents_dir_is_under_the_home(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert menubar.default_launch_agents_dir() == tmp_path / "Library" / "LaunchAgents"


@pytest.mark.parametrize("summary, shown", [
    ("", "Rotation: external daemon"),
    ("   ", "Rotation: external daemon"),
    ("\u200b\n\t", "Rotation: external daemon"),
    ("cswap auto, 99.9%", "Rotation: cswap auto, 99.9%"),
    ("  two\nlines\there  ", "Rotation: two lines here"),
    ("a \u200b b", "Rotation: a b"),
    ("\uff46\uff55\uff4c\uff4c", "Rotation: full"),  # compatibility forms folded, as an alias is
])
def test_external_rotation_text(summary, shown):
    assert menubar.external_rotation_text(summary) == shown


def test_external_rotation_text_is_bounded():
    text = menubar.external_rotation_text("word " * 100)
    body = text.removeprefix("Rotation: ")
    assert len(body) == menubar.ROTATION_SUMMARY_MAX
    assert body.endswith("\u2026")
    assert "\n" not in text
    exact = "y" * menubar.ROTATION_SUMMARY_MAX
    assert menubar.external_rotation_text(exact) == f"Rotation: {exact}"  # at the limit: whole


# --- engine errors must not vanish -------------------------------------------
#
# The hosted auto-switch engine reports a failed tick as an ErrorEvent. The
# menu bar dropped those: nothing in the log, nothing on screen. Field case —
# every tick's switch raised "Current account credential is empty" for two
# days while the icon sat there looking healthy.


def test_engine_error_is_surfaced_the_first_time():
    ev = ErrorEvent(message="Current account credential is empty")
    assert should_surface_engine_error(ev, {}, now=1000.0) is True


def test_engine_error_repeating_every_tick_is_not_a_notification_storm():
    ev = ErrorEvent(message="Current account credential is empty")
    seen: dict = {}
    assert should_surface_engine_error(ev, seen, now=1000.0) is True
    assert should_surface_engine_error(ev, seen, now=1060.0) is False


def test_engine_error_resurfaces_after_the_quiet_period():
    ev = ErrorEvent(message="Current account credential is empty")
    seen: dict = {}
    should_surface_engine_error(ev, seen, now=1000.0)
    assert should_surface_engine_error(ev, seen, now=1000.0 + ENGINE_ERROR_REPEAT_S) is True


def test_two_alternating_engine_errors_are_each_limited():
    a = ErrorEvent(message="Current account credential is empty")
    b = ErrorEvent(message="Claude config file not found")
    seen: dict = {}
    surfaced = [
        should_surface_engine_error(ev, seen, now=1000.0 + 60 * i)
        for i, ev in enumerate([a, b, a, b, a, b])
    ]
    assert surfaced == [True, True, False, False, False, False]


def test_engine_errors_differing_only_in_numbers_are_one_error():
    seen: dict = {}
    first = ErrorEvent(message="LockError: lock held by pid 4242 for 31s")
    later = ErrorEvent(message="LockError: lock held by pid 4243 for 92s")
    assert should_surface_engine_error(first, seen, now=1000.0) is True
    assert should_surface_engine_error(later, seen, now=1060.0) is False


def test_engine_error_table_is_pruned():
    seen: dict = {}
    for i in range(50):
        should_surface_engine_error(
            ErrorEvent(message=f"error kind {chr(65 + i % 26)}{i}"), seen, now=0.0
        )
    should_surface_engine_error(ErrorEvent(message="x"), seen, now=ENGINE_ERROR_REPEAT_S)
    assert list(seen) == ["x"]



# --- sentinel rows: the state, not the remedy ---------------------------------


def test_menu_note_keeps_the_state_and_drops_the_remedy():
    from claude_swap.switcher import USAGE_RELOGIN_REQUIRED

    note = menubar.SENTINEL_NOTES[USAGE_RELOGIN_REQUIRED]
    assert "cswap login" in note, "premise: the note carries a remedy"
    assert menubar.menu_note(note) == "re-login needed"


def test_the_relogin_tooltip_names_the_account_to_sign_in_again():
    from claude_swap.switcher import USAGE_RELOGIN_REQUIRED
    from claude_swap.usage_store import UsageEntry

    note = menubar._account_display_usage(
        UsageEntry(sentinel=USAGE_RELOGIN_REQUIRED), 4
    )
    assert note.endswith("run: cswap login 4")
    assert menubar.menu_note(note) == "re-login needed"


def test_the_login_command_runs_cswap_login_and_only_that(tmp_path):
    """The script a terminal opens for the menu bar's sign-in entry: the
    resolved program, quoted, with ``login``."""
    path = menubar.write_login_command(
        tmp_path, ["/Users/some one/.local/bin/cswap"]
    )

    assert path == tmp_path / "login.command"
    assert path.read_text(encoding="utf-8") == (
        "#!/bin/sh\nexec '/Users/some one/.local/bin/cswap' login\n"
    )
    if sys.platform != "win32":
        assert path.stat().st_mode & 0o777 == 0o700


def test_every_sentinel_note_fits_a_menu_row():
    # A menu is as wide as its widest row; one expired account must not
    # double it (the 614pt row #171 measured against 314pt for the others).
    for note in menubar.SENTINEL_NOTES.values():
        short = menubar.menu_note(note)
        assert " — " not in short
        assert len(short) <= menubar.MENU_NOTE_LIMIT


def test_menu_note_truncates_an_unknown_long_state_with_an_ellipsis():
    short = menubar.menu_note("x" * 60)
    assert short.endswith("…")
    assert len(short) == menubar.MENU_NOTE_LIMIT


def test_menu_note_leaves_a_short_note_alone():
    assert menubar.menu_note("API key (no quota)") == "API key (no quota)"
    assert menubar.usage_summary("no credentials") == "no credentials"


def test_account_row_shows_the_sentinel_state_not_the_remedy():
    from claude_swap.switcher import USAGE_RELOGIN_REQUIRED

    label = menubar.format_account_label(
        2, "b@x.com", menubar.SENTINEL_NOTES[USAGE_RELOGIN_REQUIRED]
    )
    assert label.endswith("re-login needed")
    assert "cswap login" not in label


def test_set_tooltip_reaches_the_native_item_and_tolerates_its_absence():
    class _NSMenuItem:
        tip = None

        def setToolTip_(self, text):
            self.tip = text

    class _Item:
        def __init__(self):
            self._menuitem = _NSMenuItem()

    item = _Item()
    menubar._set_tooltip(item, "re-login needed — the full remedy")
    assert item._menuitem.tip == "re-login needed — the full remedy"
    menubar._set_tooltip(object(), "ignored")  # no native item behind it: no error


# --- health row: auto-switch state + refresh age -------------------------------


def test_health_label_off():
    label, attention = menubar.health_label(
        auto_enabled=False, engine_running=False, usage_age=90, refresh_interval=60
    )
    assert label == "Auto-switch off · usage read 1m ago"
    assert attention is False


def test_health_label_running():
    label, attention = menubar.health_label(
        auto_enabled=True, engine_running=True, usage_age=30, refresh_interval=60
    )
    assert label == "Auto-switch running · usage read just now"
    assert attention is False


def test_health_label_enabled_but_not_running_needs_attention():
    # The state that used to look healthy: the toggle on, no engine behind it.
    label, attention = menubar.health_label(
        auto_enabled=True, engine_running=False, usage_age=30, refresh_interval=60
    )
    assert label.startswith("⚠ Auto-switch stopped, click to restart")
    assert attention is True


def test_health_label_dates_a_stale_reading_and_a_missing_one():
    label, _ = menubar.health_label(
        auto_enabled=False, engine_running=False, usage_age=2 * 3600, refresh_interval=60
    )
    assert "usage stale, read 2h 0m ago" in label
    label, _ = menubar.health_label(
        auto_enabled=False, engine_running=False, usage_age=None, refresh_interval=60
    )
    assert label.endswith("no usage reading yet")


def test_health_label_stale_threshold_has_a_floor():
    # Three 30 s display intervals is not stale while the engine polls the
    # active account every few minutes; the floor is fifteen minutes.
    label, _ = menubar.health_label(
        auto_enabled=True, engine_running=True, usage_age=600, refresh_interval=30
    )
    assert "stale" not in label
    label, _ = menubar.health_label(
        auto_enabled=True, engine_running=True, usage_age=16 * 60, refresh_interval=30
    )
    assert "stale" in label
    # With a long interval the multiple wins: 3 x 600 s = 30 min.
    label, _ = menubar.health_label(
        auto_enabled=True, engine_running=True, usage_age=20 * 60, refresh_interval=600
    )
    assert "stale" not in label


def _row(num, is_active, fetched_at):
    return (num, f"a{num}@x.com", is_active, {}, {}, None, False, fetched_at)


def test_active_usage_age_dates_the_active_accounts_reading_not_the_snapshot():
    # A store-only refresh is new; the reading it serves can be hours old.
    snapshot = {"accounts": [_row(1, False, 1000.0), _row(2, True, 1000.0 - 2.5 * 3600)]}
    assert menubar.active_usage_age(snapshot, now=1000.0) == 2.5 * 3600


def test_active_usage_age_is_none_without_an_active_reading():
    assert menubar.active_usage_age({"accounts": [_row(1, False, 10.0)]}, now=20.0) is None
    assert menubar.active_usage_age({"accounts": [_row(1, True, None)]}, now=20.0) is None
    assert menubar.active_usage_age(dict(menubar.EMPTY_SNAPSHOT), now=20.0) is None


@pytest.mark.parametrize(
    "seconds, text",
    [(5, "just now"), (120, "2m ago"), (3900, "1h 5m ago"), (90000, "1d 1h ago")],
)
def test_age_text(seconds, text):
    assert menubar._age_text(seconds) == text


def test_engine_exit_applies_only_to_the_hosted_engine():
    old, new = object(), object()
    assert menubar.engine_exit_applies(old, old) is True
    # Restart race: the predecessor's thread finishes after the replacement
    # started; its exit must not clear the replacement.
    assert menubar.engine_exit_applies(new, old) is False
    # Already let go through the app's own stop.
    assert menubar.engine_exit_applies(None, old) is False


def test_engine_stopped_event_names_the_error_or_the_plain_end():
    engine = object()
    assert menubar.EngineStoppedEvent(engine, "RuntimeError: boom").human() == "RuntimeError: boom"
    assert menubar.EngineStoppedEvent(engine).human() == "the engine loop ended on its own"
    assert menubar.EngineStoppedEvent.kind == "engine-stopped"


def test_format_title_attention_prefix():
    settings = menubar.MenuBarSettings()
    assert menubar.format_title(None, None, settings, attention=True) == "⚠ ⇄"
    assert menubar.format_title("loc@papaya.asia", _USAGE, settings, attention=True).startswith("⚠ ⇄ ")
    assert not menubar.format_title("loc@papaya.asia", _USAGE, settings).startswith("⚠")
