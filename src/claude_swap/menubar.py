"""macOS menu bar app for claude-swap (``cswap --menubar``).

A thin GUI shell over ``ClaudeAccountSwitcher`` and the core auto-switch engine
(``claude_swap.autoswitch``) — it never re-implements account, usage, or
auto-switch logic. Usage for display comes from ``switcher.accounts_snapshot()``
(backed by the shared usage store); auto-switching, when enabled, runs the same
``AutoSwitchEngine`` the CLI's ``cswap auto`` drives, sharing
``autoswitch_state.json`` and the ``autoswitch.*`` settings. The menu bar keeps
only its own display preferences.

Built on ``rumps`` (an optional extra, macOS only). The pure helpers below
(settings, formatting, log parsing) are import-safe without rumps so they can be
unit-tested in CI; ``rumps`` is imported lazily inside the app glue.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import plistlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime, timezone
from enum import Enum, auto
from pathlib import Path
from typing import ClassVar

from claude_swap import launch_agent, oauth, pace, spawn
from claude_swap.codex_usage import CodexState, ur_text
from claude_swap.exceptions import (
    AccountNotFoundError,
    ClaudeSwitchError,
    CredentialReadError,
    LockError,
)
from claude_swap.fsutil import atomic_write_text
from claude_swap.locking import FileLock
from claude_swap.models import clean_alias_text, normalize_alias
from claude_swap.printer import warning
from claude_swap.json_output import DEAD_LOGIN_SENTINELS
from claude_swap.process_detection import is_pid_alive
from claude_swap.switcher import (
    SENTINEL_NOTES,
    TOKEN_PLACEHOLDER_DOMAIN,
    USAGE_RELOGIN_REQUIRED,
    LoginExpiry,
    sentinel_note,
)

ICON = "⇄"
REFRESH_CHOICES: tuple[int, ...] = (30, 60, 300)
AUTO_THRESHOLD_CHOICES: tuple[int, ...] = (80, 90, 95, 98)
TITLE_PCT_CHOICES: tuple[str, ...] = ("off", "5h", "7d", "both")
SWITCH_HISTORY_LIMIT = 10
# How long an identical engine error stays quiet after being surfaced. The
# engine retries every tick, so an unconditional notification is a storm; an
# unconditional drop is how a broken auto-switch looked healthy for two days.
ENGINE_ERROR_REPEAT_S = 3600.0
NOTIFICATION_BUNDLE_ID = "com.claude-swap.menubar"


def ensure_notification_identity(
    executable: Path | None = None,
    *,
    platform: str = sys.platform,
) -> Path | None:
    """Ensure rumps can resolve a bundle identifier for notifications.

    Fallback for runs outside the wrapper bundle (``claude_swap.app_bundle``),
    whose Info.plist already carries the identifier: a bare command-line
    interpreter has no app bundle, so rumps looks for an ``Info.plist`` beside
    it. uv/pipx reinstalls can recreate that environment; repair the tiny
    plist on every launch when needed.
    """
    if platform != "darwin":
        return None
    path = (executable or Path(sys.executable)).parent / "Info.plist"
    data: dict = {}
    try:
        if path.exists():
            try:
                loaded = plistlib.loads(path.read_bytes())
            except Exception:
                loaded = None  # unreadable/corrupt — rebuild from scratch
            if isinstance(loaded, dict):
                data = loaded
        changed = False
        if not data.get("CFBundleIdentifier"):
            data["CFBundleIdentifier"] = NOTIFICATION_BUNDLE_ID
            changed = True
        if not data.get("CFBundleName"):
            data["CFBundleName"] = "claude-swap"
            changed = True
        if changed or not path.exists():
            # atomic: an interrupted write must not leave a half-written plist
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_bytes(plistlib.dumps(data))
            os.replace(tmp, path)
    except (OSError, plistlib.InvalidFileException, ValueError) as exc:
        logging.getLogger("claude-swap").warning(
            "Could not prepare menu-bar notification identity: %s", exc
        )
        return None
    return path


@dataclass
class MenuBarSettings:
    """User-configurable menu bar display behavior, persisted as JSON.

    Only display preferences and the auto-switch on/off toggle live here.
    Auto-switch *policy* (threshold, cooldown, hysteresis, …) is core config,
    read/written through ``claude_swap.settings`` (the ``autoswitch.*`` keys),
    so the CLI and the menu bar share one source of truth.
    """

    show_account_name: bool = True
    title_pct: str = "both"  # one of TITLE_PCT_CHOICES
    title_scoped: bool = False  # append per-model weekly limits (e.g. Fable) to the title
    refresh_interval: int = 60
    auto_switch_enabled: bool = False
    show_usage_bars: bool = True  # draw each account as a panel of usage bars
    show_names_only: bool = False  # an aliased account shows its alias without the email
    show_codex: bool = True  # the Codex block after the accounts; off stops every Codex read
    title_codex: bool = True  # append Codex's weekly pct to the title
    codex_alias: str = ""  # the Codex block's name; empty is "Codex" (display only)
    # A launchd daemon that rotates accounts itself (``external_rotation_active``).
    # While its plist is installed the menu bar never runs its own engine.
    external_rotation_label: str = ""  # the daemon's launchd label; empty is none
    external_rotation_summary: str = ""  # what it does, for the Settings menu (display only)
    # A program that renews one account when called as ``<program> N``: an
    # absolute path (``relogin_choice``). Empty runs ``cswap login N``.
    relogin_helper: str = ""

    @classmethod
    def load(cls, path: Path) -> "MenuBarSettings":
        """Load settings, falling back to defaults on any problem.

        Unknown keys are ignored; a value whose type doesn't match the field
        default is dropped (that field keeps its default). A missing or
        unparseable file yields all-defaults.
        """
        defaults = cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return defaults
        if not isinstance(raw, dict):
            return defaults
        kwargs = {}
        for f in fields(cls):
            if f.name in raw and isinstance(raw[f.name], type(getattr(defaults, f.name))):
                kwargs[f.name] = raw[f.name]
        return cls(**kwargs)

    def save(self, path: Path) -> None:
        """Write settings as pretty JSON, creating parent directories.

        Atomic, because the CLI and the running menu bar both write this file
        and :meth:`load` reads a torn write as all-defaults, which would turn
        auto-switch off without anyone touching the menu.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, json.dumps(asdict(self), indent=2), mode=0o600)


# ---- pure display helpers (operate on the usage-window dict shape produced by
# ---- oauth.build_usage_result / stored in UsageEntry.last_good) --------------

def tightest_pct(usage: dict | str | None) -> float | None:
    """Highest 5h/7d utilization percentage, or None if unknown.

    Surfaces the binding window's utilization for display. Spend is excluded —
    it isn't a rate-limit window.
    """
    if not isinstance(usage, dict):
        return None
    pcts = [
        window["pct"]
        for window in (usage.get("five_hour"), usage.get("seven_day"))
        if isinstance(window, dict) and isinstance(window.get("pct"), (int, float))
    ]
    return max(pcts) if pcts else None


def _window_pct(usage: dict | str | None, key: str) -> float | None:
    """Utilization pct for a usage window (``five_hour``/``seven_day``), or None."""
    if isinstance(usage, dict):
        window = usage.get(key)
        if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)):
            return float(window["pct"])
    return None


def _resets_at_ts(window: dict | str | None) -> float:
    """POSIX timestamp of a usage window's ``resets_at``; inf if missing/bad."""
    if isinstance(window, dict):
        ra = window.get("resets_at")
        if isinstance(ra, str):
            try:
                return datetime.fromisoformat(ra).timestamp()
            except ValueError:
                pass
    return float("inf")


def _live_countdown(window: dict | str | None, now: float) -> str | None:
    """Time until a usage window resets, computed live from ``resets_at``.

    The cached usage dict's ``countdown`` string is frozen at fetch time, so a
    stale (e.g. last-known-good) entry would show a wrong remaining time. Deriving
    it from the absolute ``resets_at`` keeps it correct between/without refetches.
    Returns ``None`` when there's no ``resets_at`` or it has already passed.
    """
    ts = _resets_at_ts(window)
    if ts == float("inf"):
        return None
    return _countdown_until(ts, now)


def _countdown_until(ts: float, now: float) -> str | None:
    """Time left until ``ts`` as the rows show it ("4d 22h", "2h 5m", "28m").

    ``None`` once ``ts`` has passed.
    """
    remaining = int(ts - now)
    if remaining <= 0:
        return None
    days, rem = divmod(remaining, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _title_figure(window: dict | None, now: float) -> str | None:
    """A window's figure for the title: ``"47%"``, or ``"?"`` once its
    recorded reset has passed (``oauth.window_reset_passed``: the stored
    figure describes the window that ended). The placeholder keeps the other
    figures in place, since the title tells 5h from 7d by position alone.
    None for a window the account lacks or one reported without a figure.
    """
    if oauth.window_reset_passed(window, now):
        return "?"
    if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)):
        return f"{window['pct']:.0f}%"
    return None


MENU_NOTE_LIMIT = 40

# A reading older than this many display intervals is called stale in the
# health row, but never sooner than STALE_USAGE_FLOOR_S: while the engine
# runs, the display reads store-only and the engine polls the active account
# on its own cadence, so three short display intervals would be too strict.
STALE_REFRESH_INTERVALS = 3
STALE_USAGE_FLOOR_S = 15 * 60


@dataclass(frozen=True)
class EngineStoppedEvent:
    """Queued by the menu bar's engine thread when its ``run_loop`` ends.

    Carries the engine object, not just a flag: a restart starts the
    replacement before the old thread has finished, so the old thread's exit
    must be matched against the engine the app hosts *now* before anything is
    cleared (see :func:`engine_exit_applies`). ``error`` is the exception that
    ended the loop, or None when it returned on its own.
    """

    kind: ClassVar[str] = "engine-stopped"
    engine: object
    error: str | None = None

    def human(self) -> str:
        return self.error or "the engine loop ended on its own"


def engine_exit_applies(current, stopped) -> bool:
    """Whether a stopped engine is the one the menu bar currently hosts.

    False for a predecessor that finished after a restart, and for an engine
    the app already let go of through its own stop.
    """
    return current is not None and current is stopped


def _age_text(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "just now"
    minutes, hours, days = seconds // 60, seconds // 3600, seconds // 86400
    if hours < 1:
        return f"{minutes}m ago"
    if days < 1:
        return f"{hours}h {minutes % 60}m ago"
    return f"{days}d {hours % 24}h ago"


def active_usage_age(snapshot: dict, now: float | None = None) -> float | None:
    """Seconds since the active account's usage was last read, or None.

    The health row dates the measurement, not the display's last look at the
    store: a store-only refresh (the engine paces all fetching while it runs)
    would otherwise call a two-hour-old reading "just now".
    """
    now = time.time() if now is None else now
    for row in snapshot.get("accounts") or []:
        if row[2]:  # is_active
            fetched_at = row[7]
            return max(0.0, now - fetched_at) if fetched_at else None
    return None


def health_label(
    *,
    auto_enabled: bool,
    engine_running: bool,
    usage_age: float | None,
    refresh_interval: int,
) -> tuple[str, bool]:
    """The menu's first row: ``(label, attention)``.

    Four states hide behind "the icon is there": auto-switch off in settings,
    enabled with the engine running, enabled with no engine (it failed to
    start or its thread died), and usage that stopped being read. The row
    names the first three and dates the fourth from the active account's last
    reading (:func:`active_usage_age`); ``attention`` is True for the state
    that needs a click, so the caller can wire a restart to the row and flag
    the title.
    """
    if not auto_enabled:
        status, attention = "Auto-switch off", False
    elif engine_running:
        status, attention = "Auto-switch running", False
    else:
        status, attention = "⚠ Auto-switch stopped, click to restart", True
    stale_after = max(STALE_REFRESH_INTERVALS * refresh_interval, STALE_USAGE_FLOOR_S)
    if usage_age is None:
        usage = "no usage reading yet"
    elif usage_age > stale_after:
        usage = f"usage stale, read {_age_text(usage_age)}"
    else:
        usage = f"usage read {_age_text(usage_age)}"
    return f"{status} · {usage}", attention


def menu_note(note: str, limit: int = MENU_NOTE_LIMIT) -> str:
    """The state half of a sentinel note, sized for a menu row.

    ``SENTINEL_NOTES`` carry a remedy after an em dash ("re-login needed —
    refresh token dead; run: cswap login"), which
    ``cswap list`` has the width for. A menu is as wide as its widest row, so
    one expired account otherwise doubles the menu and pushes every other
    row's numbers to the far edge. The row keeps the state; the full note
    travels as the row's tooltip (see ``rebuild_menu``).
    """
    state = note.split(" — ", 1)[0].strip()
    if len(state) > limit:
        state = state[: limit - 1].rstrip() + "…"
    return state


def _set_tooltip(item, text: str | None) -> None:
    """Attach ``text`` as the row's hover tooltip, or clear it with None; NSMenuItem carries one natively."""
    ns_item = getattr(item, "_menuitem", None)
    if ns_item is not None and hasattr(ns_item, "setToolTip_"):
        ns_item.setToolTip_(text)


def row_tooltip(display) -> str | None:
    """An account row's tooltip: a sentinel's full note when the row shows only its state half.

    None when the row carries no remedy (a reading, or a note short enough to
    show whole), so a row redrawn in place drops a remedy that no longer holds.
    """
    if isinstance(display, str) and display != menu_note(display):
        return display
    return None


def usage_summary(
    usage: dict | str | None, now: float | None = None, fetched_at: float | None = None
) -> str:
    """One-line usage summary for an account row (reset countdown computed live).

    ``fetched_at`` is the underlying measurement's fetch time (may be older
    than ``now`` when serving last-good data) — used only to flag a weekly
    window that's meaningfully ahead of pace (issue #125), never the 5h one.
    """
    if isinstance(usage, str):
        return menu_note(usage)
    if usage is None:
        return "usage unavailable"
    if now is None:
        now = time.time()
    parts: list[str] = []
    rejected = usage.get("rejected")
    if isinstance(rejected, dict):
        # A refused setup-token probe leads the row: the account is at its
        # limit until the refusal ends, however low the windows below read.
        seg = "rejected (!)"
        countdown = _live_countdown(rejected, now)
        if countdown:
            seg += f" ({countdown})"
        parts.append(seg)
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        window = usage.get(key)
        if oauth.window_reset_passed(window, now):
            # The stored figure describes the window that ended: no figure,
            # and nothing to measure against pace.
            parts.append(f"{label} ?")
            continue
        pace_result = None
        if key == "seven_day":
            pace_result = pace.compute_pace(window, fetched_at=fetched_at)
        if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)):
            seg = f"{label} {window['pct']:.0f}%"
            if key == "seven_day" and pace_result and pace_result.ahead:
                seg += " (ahead)"
            countdown = _live_countdown(window, now)
            if countdown:
                seg += f" ({countdown})"  # time until this window resets
            parts.append(seg)
    # Per-model weekly limits (e.g. Fable), from the usage API's ``limits`` array.
    for window in usage.get("scoped") or []:
        if oauth.window_reset_passed(window, now):
            if window.get("name"):
                parts.append(f"{window['name']} ?")  # as the 5h/7d rows above
            continue
        pace_result = pace.compute_pace(window, fetched_at=fetched_at)
        if isinstance(window, dict) and isinstance(window.get("pct"), (int, float)) and window.get("name"):
            seg = f"{window['name']} {window['pct']:.0f}%"
            if window["pct"] >= 100:
                seg += " (!)"  # maxed model — the usual reason to switch
            elif pace_result and pace_result.ahead:
                seg += " (ahead)"
            countdown = _live_countdown(window, now)
            if countdown:
                seg += f" ({countdown})"
            parts.append(seg)
    spend = usage.get("spend")
    if isinstance(spend, dict) and isinstance(spend.get("pct"), (int, float)):
        parts.append(f"$ {spend['pct']:.0f}%")
    return " · ".join(parts) if parts else "usage unavailable"


# ---- held or paused --------------------------------------------------------
#
# cswap keeps one disabled flag per account. The owner sets it (``cswap
# disable``) to pause an account, and the rotation daemon (``cswap-rotate``,
# a separate script) sets the same flag for its 5-hour guard, holding an
# account out of rotation for a while near its 5-hour limit. The daemon
# records each of its holds in a marker file; that file is the only way to
# tell the two apart, so the menu bar reads it, with the daemon's own
# tolerant rules (``read_hold_marker`` in that script).

HOLD_MARKER_NAME = "cswap-rotate.hold5h"
_HOLD_SLOT_RE = re.compile(r"^\d+$")
_HOLD_RELEASE_STATES = ("releasing", "released")


def hold_marker_path() -> Path:
    """The rotation daemon's hold marker (resolved on each call, from ``$HOME``)."""
    return Path.home() / "Library" / "Logs" / HOLD_MARKER_NAME


def _hold_time(text: str) -> float | None:
    """Epoch seconds of an ISO 8601 time with an offset; None for anything else."""
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if when.tzinfo is None:
        return None  # the daemon refuses a time without an offset too
    return when.timestamp()


def read_hold_marker(path: Path | None = None) -> dict[str, tuple[str | None, float | None, str | None]] | None:
    """The rotation guard's holds on disk: slot -> (email, release time, release state).

    Mirrors the daemon's parser. Each whitespace-separated entry is
    ``N:email:<ISO release time>``, with ``:releasing`` (the guard is
    enabling it; still the guard's) or ``:released`` (the guard is done with
    it) appended while a release is under way. Older entries are a bare
    ``N`` or ``N:email``. A missing file is no holds (``{}``); a file that
    cannot be read, or any entry that does not parse, is unknown (``None``):
    nothing in it can be trusted then. ``path`` defaults to
    ``hold_marker_path()``.
    """
    try:
        raw = (path if path is not None else hold_marker_path()).read_bytes().decode("utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, RuntimeError, UnicodeDecodeError):  # RuntimeError: no home directory
        return None
    out: dict[str, tuple[str | None, float | None, str | None]] = {}
    for token in raw.split():
        num, _, rest = token.partition(":")
        if not _HOLD_SLOT_RE.match(num):
            return None
        email, _, when = rest.partition(":")
        state = None
        for candidate in _HOLD_RELEASE_STATES:
            if when == candidate or when.endswith(":" + candidate):
                state = candidate
                when = "" if when == candidate else when[: -len(":" + candidate)]
                break
        until = _hold_time(when) if when else None
        if when and until is None:
            return None
        out[num] = (email or None, until, state)
    return out


@dataclass(frozen=True)
class GuardHold:
    """The rotation guard's hold on one account."""

    until: float | None  # when the guard is due to release it (epoch seconds), if recorded


def guard_hold(holds, num, email: str) -> GuardHold | None:
    """The rotation guard's hold on this account, from a ``read_hold_marker`` read.

    An entry counts only when it names this slot AND this email, as the
    daemon checks: a hold belongs to the account it was taken on, not to
    whoever sits in the slot now, and a bare slot names no account. A
    ``released`` entry is the guard done with it, so a slot still disabled
    is the owner's. An unknown read (``None``) holds nothing.
    """
    entry = (holds or {}).get(str(num))
    if entry is None:
        return None
    held_email, until, state = entry
    if held_email is None or held_email != email or state == "released":
        return None
    return GuardHold(until)


def out_of_rotation_word(hold: GuardHold | None, now: float) -> str:
    """Why a disabled account is out of rotation: "held · 28m", "held" or "paused".

    "held" is the rotation guard's temporary hold, followed by the time
    until its recorded release in the rows' countdown format; just "held"
    when no release time is recorded or it has passed (the guard lets it go
    on its next tick). Any other disable is the owner's: "paused".
    """
    if hold is None:
        return "paused"
    countdown = _countdown_until(hold.until, now) if hold.until is not None else None
    return f"held · {countdown}" if countdown else "held"


def format_account_label(
    num,
    email: str,
    usage: dict | str | None,
    now: float | None = None,
    alias: str | None = None,
    disabled: bool = False,
    fetched_at: float | None = None,
    login_expires_at: float | None = None,
    quarantined: bool = False,
    *,
    names_only: bool = False,
    holds=None,
) -> str:
    """Build one account row's menu label.

    A disabled account says why, from ``holds`` (the snapshot's read of the
    rotation guard's marker): "(held · 28m)" or "(paused)". An account
    holding a limit reset carries its tag: "... · UR 1". The row ends with
    ``· re-login in 5d 12h`` while the slot's stored login is due
    (:func:`oauth.format_login_expiry`, the same judgement the CLI/TUI views
    use), last so its position is what stays constant in a proportional-font
    NSMenu row.
    """
    if now is None:
        now = time.time()
    marker = f"  ({out_of_rotation_word(guard_hold(holds, num, email), now)})" if disabled else ""
    identity = account_identity(email, alias, names_only=names_only)
    row = f"{num}  {identity}{marker}  {usage_summary(usage, now, fetched_at)}"
    badge = limit_resets_badge(usage, now)
    if badge:
        row = f"{row} · {badge[0]}"
    note = oauth.format_login_expiry(login_expires_at, quarantined, now)
    return f"{row} · {note}" if note else row


def account_identity(email: str, alias: str | None = None, names_only: bool = False) -> str:
    """How an account names itself in a menu row.

    ``alias  (email)`` when it has an alias, else the email; with
    ``names_only`` (Settings → Show names only) an aliased account is just
    its alias. The single source for the text rows, the panels, the rename
    submenu and the accessibility label.
    """
    if not alias:
        return email
    return alias if names_only else f"{alias}  ({email})"


def _local_part(email: str, limit: int = 12) -> str:
    """Email text before '@', truncated with a trailing '*' marker."""
    local = email.split("@", 1)[0]
    if len(local) > limit:
        return local[: limit - 1] + "*"
    return local


# ---- limit resets (the UR tag on an account) ---------------------------------
#
# An account whose usage carries a ``limit_resets`` entry (oauth.parse_limit_resets,
# kept by the usage store) holds a banked limit reset. The tag shows how
# many are left, "UR 1", in the same pill the Codex block uses. Nothing
# left is no tag at all, exactly as for an account without a grant (the
# owner, Nov 3, 2026: an empty count is absence, not an alarm). Only the
# usage log keeps "UR 0" (``limit_resets_text``), so a used reset leaves a
# trace in claude-swap.log.

def limit_resets_entry(usage: dict | str | None, now: float) -> dict | None:
    """An account's limit resets as they stand at ``now``, or None.

    The stored grants summed up when the menu draws
    (``oauth.summarize_limit_resets``): a grant that has ended since the
    last read drops out, and the others still show. None for a sentinel or
    no usage, and when no stored grant is live and readable.
    """
    if not isinstance(usage, dict):
        return None
    return oauth.summarize_limit_resets(usage.get("limit_resets"), now)


def limit_resets_text(usage: dict | str | None, now: float) -> str | None:
    """The account's limit resets as the usage log writes them: "UR 1" or "UR 0".

    Every count, zero included, so a used reset leaves a trace in the log;
    the pill (``limit_resets_badge``) shows none at zero. None without a
    live grant.
    """
    entry = limit_resets_entry(usage, now)
    return None if entry is None else f"UR {entry['left']}"


def _pill_resets(usage: dict | str | None, now: float) -> dict | None:
    """``limit_resets_entry`` when the account shows a pill: something is left.

    Nothing left is no pill and nothing spoken, whatever ``paused`` or
    ``usable_now`` say: a spent grant is spent.
    """
    entry = limit_resets_entry(usage, now)
    if entry is None or entry["left"] == 0:
        return None
    return entry


def limit_resets_badge(usage: dict | str | None, now: float) -> tuple[str, str] | None:
    """The account's UR pill: ("UR 1", "ok") or ("UR 1", "unknown"), else None.

    Dimmed ("unknown") while the grant is paused or not usable right now.
    None without a live grant, and when nothing is left: the menu shows no
    pill rather than a zero.
    """
    entry = _pill_resets(usage, now)
    if entry is None:
        return None
    text = f"UR {entry['left']}"
    if entry.get("paused") is True or entry.get("usable_now") is not True:
        return text, "unknown"
    return text, "ok"


def limit_resets_spoken(usage: dict | str | None, now: float) -> str | None:
    """What VoiceOver says for the pill: "1 limit reset, use by Nov 30".

    The date is the grant's end in local time; a paused or not-yet-usable
    grant says so before the date. None where there is no pill: no live
    grant, or nothing left.
    """
    entry = _pill_resets(usage, now)
    if entry is None:
        return None
    left = entry["left"]
    parts = [f"{left} limit reset{'' if left == 1 else 's'}"]
    if entry.get("paused") is True:
        parts.append("paused")
    elif entry.get("usable_now") is not True:
        parts.append("not usable now")
    ends = datetime.fromtimestamp(oauth.iso_epoch(entry["ends_at"]), timezone.utc).astimezone()
    parts.append(f"use by {ends:%b} {ends.day}")
    return ", ".join(parts)


CODEX_NAME = "Codex"
TITLE_NAME_MAX = 12  # the title's longest name, as ``_local_part`` cuts an email


def _title_name(name: str, limit: int = TITLE_NAME_MAX) -> str:
    """``name`` cut in the middle to ``limit`` characters for the menu bar title.

    The status item takes whatever width its title asks for, so a long
    (valid) alias would push other menu bar items aside. The dropdown and
    the alias itself keep the full name.
    """
    if len(name) <= limit:
        return name
    head = limit // 2
    return name[:head] + "\u2026" + name[-(limit - 1 - head):]


def codex_alias_name(text: str) -> str | None:
    """The Codex block's alias as stored, when the account alias rule accepts it.

    The rename prompt only ever stores names ``normalize_alias`` accepts; a
    name edited into the settings file by hand is held to the same rule, and
    anything it refuses (or an empty name) shows as "Codex".
    """
    try:
        return normalize_alias(text)
    except (TypeError, ValueError):
        return None


ROTATION_SUMMARY_MAX = 60  # the longest daemon summary the Settings menu shows
_LAUNCHD_LABEL_RE = re.compile(r"[A-Za-z0-9_.-]+")
_LAUNCHD_LABEL_MAX = 249  # a file name is at most 255 bytes, and ".plist" takes 6


def default_launch_agents_dir() -> Path:
    """The per-user LaunchAgents folder, where an external rotation daemon's plist lives."""
    return Path.home() / "Library" / "LaunchAgents"


def safe_launchd_label(label: object) -> bool:
    """Whether ``label`` is a plain launchd label that names one file safely.

    The label becomes ``<label>.plist`` inside the LaunchAgents folder, so
    it may hold only letters, digits, ``.``, ``_`` and ``-``: no path
    separator, no control or invisible character, no space. A leading dot
    (a hidden file) and ``..`` anywhere are refused as well.
    """
    if not isinstance(label, str) or not label or len(label) > _LAUNCHD_LABEL_MAX:
        return False
    if label.startswith(".") or ".." in label:
        return False
    return _LAUNCHD_LABEL_RE.fullmatch(label) is not None  # a "$" anchor would pass a final newline


def rotation_label_usable(label: object) -> bool:
    """Whether ``label`` can name an external rotation daemon.

    A safe launchd label that is not the menu bar's own service
    (``launch_agent.LABEL``): that job's plist sits in the same folder
    whenever Start at login is on, so naming it would turn rotation mode on
    with no daemon installed. Compared without case, since the default
    macOS volume ignores case in file names.
    """
    return safe_launchd_label(label) and label.casefold() != launch_agent.LABEL.casefold()


def external_rotation_active(label: str, launch_agents_dir: Path) -> bool:
    """Whether an external daemon rotates accounts: a usable label whose plist exists.

    A single stat, cheap enough for every menu rebuild. An empty or unsafe
    label, or the menu bar's own service label (``rotation_label_usable``),
    is off without touching the disk; a folder that cannot be read is off
    too.
    """
    if not rotation_label_usable(label):
        return False
    try:
        return (launch_agents_dir / f"{label}.plist").is_file()
    except (OSError, ValueError):
        return False


def external_rotation_text(summary: str) -> str:
    """The Settings menu line for the daemon: ``Rotation: <summary>``.

    The summary is free text from the settings file, held to one line the
    way an alias is cleaned: line breaks and tabs become spaces, invisible
    characters are dropped, runs of spaces close up, and anything past
    ``ROTATION_SUMMARY_MAX`` characters is cut with an ellipsis. Nothing
    left reads "external daemon".
    """
    text = " ".join(clean_alias_text(" ".join(summary.split())).split())
    if len(text) > ROTATION_SUMMARY_MAX:
        text = text[: ROTATION_SUMMARY_MAX - 1].rstrip() + "\u2026"
    return f"Rotation: {text or 'external daemon'}"


def codex_title_segments(
    settings: MenuBarSettings, codex: CodexState | None, alias: str | None, now: float
) -> list[str]:
    """The title's Codex segment: ``["Codex 56%"]``, or none.

    Shown with the block and "Codex in title" on, while the reading has a
    current percentage: the longest window's (the weekly one today). With
    no reading, or once that window's reset time has passed (never rolled
    forward), there is no segment at all, not a bare name. The usage-resets
    count is never in the title: the owner reads it in the dropdown.
    """
    if not (settings.show_codex and settings.title_codex) or codex is None or codex.reading is None:
        return []
    windows = codex.reading.windows
    if not windows:
        return []
    window = max(windows, key=lambda w: w.window_minutes)
    if window.resets_at is not None and _countdown_until(window.resets_at, now) is None:
        return []
    return [f"{_title_name(alias or CODEX_NAME)} {window.pct:.0f}%"]


def _scoped_weekly_stand_in(usage: dict, now: float) -> str | None:
    """The 7d slot's figure for an account with no overall weekly window.

    Team and Enterprise seats report ``seven_day`` as null; their only weekly
    limit is a per-model ``scoped`` window (#476). The fullest one whose reset
    lies ahead stands in, named so it is not read as an overall weekly cap:
    ``"Fable 12%"``. Only when the usage has no ``seven_day`` window at all.
    """
    if isinstance(usage.get("seven_day"), dict):
        return None
    scoped = [
        w for w in usage.get("scoped") or []
        if isinstance(w, dict) and w.get("name") and isinstance(w.get("pct"), (int, float))
    ]
    if not scoped:
        return None
    window = max(scoped, key=lambda w: (not oauth.window_reset_passed(w, now), w["pct"]))
    figure = _title_figure(window, now)
    return f"{window['name']} {figure}" if figure is not None else None


def format_title(
    active_email: str | None,
    active_usage: dict | str | None,
    settings: MenuBarSettings,
    now: float | None = None,
    alias: str | None = None,
    *,
    codex: CodexState | None = None,
    codex_alias: str | None = None,
    attention: bool = False,
) -> str:
    """Build the menu-bar title from the active account, Codex and settings.

    ``attention`` prefixes a warning sign: auto-switch is enabled but not
    running, which the closed menu would otherwise never show.
    """
    icon = f"⚠ {ICON}" if attention else ICON
    if now is None:
        now = time.time()
    segments: list[str] = []
    if active_email is not None:
        segments.extend(_account_title_segments(active_email, active_usage, settings, now, alias))
    segments.extend(codex_title_segments(settings, codex, codex_alias, now))
    if not segments:
        return icon
    return f"{icon} " + " · ".join(segments)


def _account_title_segments(active_email, active_usage, settings, now, alias) -> list[str]:
    """The active account's title segments: name, windows, model limits.

    Never the limit resets: the owner reads those in the dropdown only.
    """
    segments: list[str] = []
    if settings.show_account_name:
        segments.append(alias if alias else _local_part(active_email))
    if isinstance(active_usage, dict) and isinstance(active_usage.get("rejected"), dict):
        segments.append("rejected (!)")
    windows = active_usage if isinstance(active_usage, dict) else {}
    for key, shown_in in (("five_hour", ("5h", "both")), ("seven_day", ("7d", "both"))):
        if settings.title_pct in shown_in:
            figure = _title_figure(windows.get(key), now)
            if figure is not None:
                segments.append(figure)
            elif key == "seven_day" and not settings.title_scoped:
                fallback = _scoped_weekly_stand_in(windows, now)
                if fallback is not None:
                    segments.append(fallback)
    if settings.title_scoped:
        # Per-model weekly limits (e.g. Fable), same shape as the dropdown
        # rows; named so multiple scoped models stay distinguishable.
        for window in windows.get("scoped") or []:
            figure = _title_figure(window, now)
            if figure is not None and window.get("name"):
                segments.append(f"{window['name']} {figure}")
    return segments


CODEX_LAUNCH_LOG = "menubar_codex_launches.json"  # beside the menu bar settings
CODEX_RENAME_SPACES = "Names cannot contain spaces; use - or _"


def default_codex_monitor(backup_dir: Path, logger):
    """The Codex monitor the menu bar runs: the rollouts in ``codex_home()``'s
    sessions folder (the same home the app-server child resolves), the CLI
    on its usual paths, and the launch budget's log beside the menu bar
    settings."""
    from claude_swap.codex_usage import CodexMonitor, LaunchBudget, codex_home, find_codex_binary

    try:
        sessions = codex_home() / "sessions"
    except RuntimeError:  # no home directory: no rollouts to read
        sessions = Path("/nonexistent/.codex/sessions")
    return CodexMonitor(sessions, LaunchBudget(Path(backup_dir) / CODEX_LAUNCH_LOG), find_codex_binary(), logger)


def codex_usage_log_key(state: CodexState | None, now: float):
    """De-dupe key for the Codex usage line: each window's pct and the reset count.

    Like the account rows' key, it leaves out the reading's age and reset times, so
    an idle account is not logged again on every read. The count is the log's
    text (``ur_text``), zero included, so a used reset logs a line of its own.
    """
    if state is None or state.reading is None:
        return None
    count = ur_text(state.reset_credits, state.credits_known(now))
    return tuple((w.label, w.pct) for w in state.reading.windows), count


def format_codex_usage_log(state: CodexState | None, now: float) -> str | None:
    """"usage codex: 7d 56% (resets Nov 4 10:12) · UR 2", or None without a reading.

    The count is always written, "UR 0" included, though the dropdown shows
    no pill at zero: this is a diagnostic line, not UI.
    """
    if state is None or state.reading is None:
        return None
    from claude_swap.oauth import reset_clock_string

    parts = []
    for window in state.reading.windows:
        seg = f"{window.label} {window.pct:.0f}%"
        if window.resets_at is not None:
            when = datetime.fromtimestamp(window.resets_at, timezone.utc)
            seg += f" (resets {reset_clock_string(when, datetime.fromtimestamp(now, timezone.utc))})"
        parts.append(seg)
    parts.append(ur_text(state.reset_credits, state.credits_known(now)))
    return "usage codex: " + " · ".join(parts)


def format_usage_log(email: str, usage: dict | str | None, *, now: float | None = None) -> str | None:
    """A log line of an account's session (5h) and weekly (7d) limits.

    Uses each window's absolute reset ``clock`` rather than a live countdown,
    since log lines are already timestamped. Returns ``None`` when no numeric
    window is available (sentinels, ``None``, or spend-only) so callers can skip
    logging nothing. An account holding a limit reset ends with "· UR 1", and
    one that has used it with "· UR 0": the dropdown hides a zero, the log
    keeps it.
    """
    parts: list[str] = []
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        pct = _window_pct(usage, key)
        if pct is None:
            continue
        window = usage.get(key)  # a dict — _window_pct found a numeric pct in it
        clock = window.get("clock") if isinstance(window, dict) else None
        seg = f"{label} {pct:.0f}%"
        if clock:
            seg += f" (resets {clock})"
        parts.append(seg)
    if not parts:
        return None
    resets = limit_resets_text(usage, time.time() if now is None else now)
    if resets:
        parts.append(resets)
    return f"usage {email}: " + " · ".join(parts)


def _usage_log_key(usage: dict | str | None) -> tuple[float | None, float | None]:
    """De-dupe key for usage logging: the (5h, 7d) percentages only.

    Reset clocks change every refresh; keying on the percentages means an idle
    account isn't re-logged every cycle.
    """
    return (_window_pct(usage, "five_hour"), _window_pct(usage, "seven_day"))


_SWITCH_LOG_RE = re.compile(r"Switched from account (\d+) to (\d+)")


def should_surface_engine_error(event, surfaced: dict, now: float) -> bool:
    """Whether a hosted engine's error event should reach the log and the user.

    ``surfaced`` maps each message to when it was last surfaced (monotonic
    seconds) and is updated when this returns True. A message not seen within
    ``ENGINE_ERROR_REPEAT_S`` is surfaced; otherwise it stays quiet — per
    message, so two errors alternating tick by tick can't defeat the limit.
    """
    message = getattr(event, "message", None)
    if not message:
        return False
    # Digits stripped so a message carrying a changing id, count or time is
    # still one error, and stale entries pruned so the table stays bounded.
    key = re.sub(r"\d+", "#", message)
    for k in [k for k, t in surfaced.items() if now - t >= ENGINE_ERROR_REPEAT_S]:
        del surfaced[k]
    if key in surfaced:
        return False
    surfaced[key] = now
    return True


def parse_switch_history(log_text: str, limit: int = SWITCH_HISTORY_LIMIT) -> list[str]:
    """Recent account switches from the log, most-recent first.

    Reads the ``Switched from account X to Y`` lines the switcher logs and pairs
    each with its timestamp (trimmed to the minute). Returns at most ``limit``
    entries like ``"3 → 1   2026-06-27 02:06"``. Any unparseable line is skipped.
    """
    out: list[str] = []
    for line in log_text.splitlines():
        m = _SWITCH_LOG_RE.search(line)
        if not m:
            continue
        stamp = line.split(" - ", 1)[0].strip()[:16]  # "YYYY-MM-DD HH:MM"
        out.append(f"{m.group(1)} → {m.group(2)}   {stamp}")
    return out[-limit:][::-1]


def purge_menu_callbacks(registry: dict, nsmenu) -> None:
    """Drop every native item of ``nsmenu`` (and its submenus) from ``registry``.

    ``registry`` is rumps' process-global ``NSApp._ns_to_py_and_callback``,
    which ``Menu.clear()`` never prunes; see ``rebuild_menu``. Items whose
    content is a custom view (the usage-bar panels) are ordinary entries of
    ``itemArray()``, so they are covered the same way.
    """
    for item in nsmenu.itemArray():
        registry.pop(item, None)
        sub = item.submenu()
        if sub is not None:
            purge_menu_callbacks(registry, sub)


# ---- snapshot worker log -------------------------------------------------------
#
# The snapshot worker keeps the last good snapshot when a read fails, so a
# failing or stalled read freezes the menu while its ages keep ticking on
# every draw. These lines are the only trace of that, so they are WARNINGs,
# rate-limited so a read failing every minute cannot flood the log.
#
# A failure is logged as its class, where it was raised and, when it has
# one, an integer status. Nothing from the exception's message reaches any
# level: the usage and credential paths can put a secret in it, and no
# pattern can be trusted to find every secret's shape. For the same reason
# a class is named only when a trusted module really holds it under that
# name (a class built at run time can be named anything), and a status is
# printed only when it is exactly an int.

SNAPSHOT_FAILURE_WINDOW_S = 600.0  # one failure line per window, any class
SNAPSHOT_FAILURE_NAMES_MAX = 8  # class names a rolled window's line lists
SLOW_SNAPSHOT_S = 60.0  # a read longer than this logs its duration
# Integer attributes that say what failed without saying anything secret
# (HTTPError.status/.code, OSError.errno, CalledProcessError.returncode).
STATUS_ATTRIBUTES = ("status", "status_code", "code", "errno", "returncode")
# Modules whose exception classes are named in the log: the builtins (the
# OSError family included), this package, and the libraries its reads use.
TRUSTED_EXCEPTION_MODULES = (
    "builtins", "claude_swap", "requests", "urllib", "urllib3", "http", "ssl",
    "socket", "subprocess", "json", "keyring",
)
UNNAMED_FAILURE = "Exception"  # the name for any class not trusted to name itself
FALLBACK_FAILURE_LINE = f"menubar snapshot failed: {UNNAMED_FAILURE}"
_PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))


def _frames(exc: BaseException) -> list[tuple[str, bool]]:
    """Each traceback frame as ("file.py:123 in func", inside this package),
    outermost first. Never source lines: a frame's own source could hold a
    secret, and the log does not need it."""
    out = []
    tb = exc.__traceback__
    while tb is not None:
        code = tb.tb_frame.f_code
        path = os.path.abspath(code.co_filename)
        out.append((
            f"{os.path.basename(path)}:{tb.tb_lineno} in {code.co_name}",
            path.startswith(_PACKAGE_DIR + os.sep),
        ))
        tb = tb.tb_next
    return out


def _raise_site(frames: list[tuple[str, bool]]) -> str | None:
    """The innermost frame inside this package, else the innermost frame."""
    ours = [site for site, inside in frames if inside]
    if ours:
        return ours[-1]
    return frames[-1][0] if frames else None


def _status(exc: BaseException) -> str | None:
    """The first status-style attribute that is exactly an int, as "status
    429", or None. ``type()`` and ``int.__repr__`` run no code of the value's:
    an int subclass could print anything, and ``isinstance`` would consult a
    ``__class__`` the value defines."""
    for attr in STATUS_ATTRIBUTES:
        try:
            value = getattr(exc, attr, None)
        except Exception:
            continue
        if type(value) is int:
            return f"{attr} {int.__repr__(value)}"
    return None


def _class_name(cls: type) -> str:
    """The class's name when a trusted module holds this very class under
    it, else ``UNNAMED_FAILURE``. A class's own ``__module__`` is not proof:
    ``type(name, bases, {"__module__": "builtins"})`` claims it freely."""
    module, qualname = cls.__module__, cls.__qualname__
    if type(module) is not str or type(qualname) is not str:
        return UNNAMED_FAILURE
    if not any(module == m or module.startswith(m + ".") for m in TRUSTED_EXCEPTION_MODULES):
        return UNNAMED_FAILURE
    held = sys.modules.get(module)
    for part in qualname.split("."):
        held = getattr(held, part, None)
    return qualname if held is cls else UNNAMED_FAILURE


def failure_record(exc: BaseException) -> tuple[str, str, str]:
    """``(class name, WARNING line, DEBUG frames)`` for a failed read: the
    class (``_class_name``), its integer status and its raise site. May
    raise on a hostile exception; ``SnapshotLog.failed`` falls back then."""
    name = _class_name(type(exc))
    status = _status(exc)
    frames = _frames(exc)
    site = _raise_site(frames)
    line = (
        f"menubar snapshot failed: {name}"
        + (f" ({status})" if status else "")
        + (f" at {site}" if site else "")
    )
    return name, line, "; ".join(frame for frame, _inside in frames)


class SnapshotLog:
    """What the menu bar's snapshot worker writes to the log.

    One window of ``SNAPSHOT_FAILURE_WINDOW_S`` for every class: the first
    failure writes its line (``failure_record``) and opens the window; later
    failures inside it are only counted, with up to
    ``SNAPSHOT_FAILURE_NAMES_MAX`` of their class names. When the window has
    rolled, the next failure writes its own line with that count and those
    names appended and opens the next window; a good read (``succeeded``)
    writes them as a line of its own. The record is built before any window
    is touched, and a record that cannot be built becomes
    ``FALLBACK_FAILURE_LINE``: a failure always gets its line, and a broken
    one can never leave a window open that silences the ones after it.
    ``took`` writes the duration of a read slower than ``SLOW_SNAPSHOT_S``.
    ``clock`` is monotonic so a clock change cannot open or close a window;
    the worker also times its reads with it.
    """

    def __init__(
        self,
        logger: logging.Logger,
        clock=time.monotonic,
        window_s: float = SNAPSHOT_FAILURE_WINDOW_S,
        slow_s: float = SLOW_SNAPSHOT_S,
        names_max: int = SNAPSHOT_FAILURE_NAMES_MAX,
    ) -> None:
        self._logger = logger
        self.clock = clock
        self._window_s = window_s
        self._slow_s = slow_s
        self._names_max = names_max
        self._lock = threading.Lock()
        self._window_start: float | None = None
        self._held_back = 0  # failures inside the window after its line
        self._held_names: set[str] = set()  # at most names_max of their classes
        self._held_unnamed = 0  # held-back failures whose class is not in the set

    def took(self, seconds: float) -> None:
        if seconds > self._slow_s:
            self._logger.warning(
                "menubar snapshot took %.0fs (over %.0fs)", seconds, self._slow_s
            )

    def failed(self, exc: BaseException) -> None:
        try:
            name, line, frames = failure_record(exc)
        except Exception:
            name, line, frames = UNNAMED_FAILURE, FALLBACK_FAILURE_LINE, None
        now = self.clock()
        with self._lock:
            rolled = self._roll(now)
            if self._window_start is not None:
                self._held_back += 1
                if name not in self._held_names:
                    if len(self._held_names) < self._names_max:
                        self._held_names.add(name)
                    else:
                        self._held_unnamed += 1
                return
            self._window_start = now
        if rolled:
            held_back, listed = rolled
            line += f"; {held_back} more in the previous {self._window_s / 60:.0f} min: {listed}"
        self._logger.warning(line)
        if frames is not None:
            self._logger.debug("menubar snapshot failure frames, outermost first: %s", frames)

    def succeeded(self) -> None:
        with self._lock:
            rolled = self._roll(self.clock())
        if rolled:
            held_back, listed = rolled
            self._logger.warning(
                "menubar snapshot failed %d more %s in the %.0f min after the last line: %s",
                held_back, "time" if held_back == 1 else "times", self._window_s / 60, listed,
            )

    def _roll(self, now: float) -> tuple[int, str] | None:
        """Close a window that has rolled (lock held): what it held back, as
        ``(count, "A, B (+K others)")``, if anything."""
        if self._window_start is None or now - self._window_start < self._window_s:
            return None
        held_back, names, unnamed = self._held_back, sorted(self._held_names), self._held_unnamed
        self._window_start = None
        self._held_back = 0
        self._held_names = set()
        self._held_unnamed = 0
        if not held_back:
            return None
        return held_back, ", ".join(names) + (f" (+{unnamed} others)" if unnamed else "")


LOGIN_COMMAND_NAME = "login.command"


def write_login_command(backup_dir: Path, program: list[str]) -> Path:
    """Write the script that runs ``cswap login`` in a terminal window.

    Claude Code's sign-in is a terminal prompt and the menu bar has no
    terminal. macOS opens a ``.command`` file in the user's terminal app, so
    the menu item hands the sign-in over through one. The file holds the
    command line and nothing else.
    """
    path = backup_dir / LOGIN_COMMAND_NAME
    atomic_write_text(path, f"#!/bin/sh\nexec {shlex.join([*program, 'login'])}\n")
    path.chmod(0o700)
    return path


def _account_display_usage(entry, account_num: str | int | None = None) -> dict | str | None:
    """Menu-display usage for a ``UsageEntry``.

    A human-readable note for a sentinel state (token expired / API key /
    keychain unavailable), otherwise the last-good measurement dict, otherwise
    ``None``.
    """
    if entry.sentinel:
        return sentinel_note(entry.sentinel, account_num)
    return entry.last_good


def _attested_for_slot(usage, account_uuid: str, org_uuid: str):
    """``usage`` with its limit-resets entry only while it was attested for
    this slot's current account: the entry's ``account_uuid`` and
    ``org_uuid`` (what the server said the asking token belonged to) must be
    the slot's stored uuid and organization now. Anything else (a slot
    since given to another account, a token-only slot, an entry with no
    attested ids) shows without it. The stored entry is left as it is.
    """
    if not isinstance(usage, dict) or "limit_resets" not in usage:
        return usage
    entry = usage["limit_resets"]
    if (
        isinstance(entry, dict)
        and account_uuid
        and entry.get("account_uuid") == account_uuid
        and (entry.get("org_uuid") or "") == (org_uuid or "")
    ):
        return usage
    return {key: value for key, value in usage.items() if key != "limit_resets"}


EMPTY_SNAPSHOT: dict = {
    "accounts": [],
    "active_email": None,
    "active_usage": None,
    "active_alias": None,
    "orgs": {},  # account number -> organization uuid ("" = personal)
    "holds": {},  # the rotation guard's holds (read_hold_marker); None when unreadable
    "dead_logins": frozenset(),  # numbers of the slots whose login is dead
    "api_keys": frozenset(),  # numbers of the slots that hold an API key
}


def _adapt_snapshot(snap, *, marker_path: Path | None = None) -> dict:
    """Adapt an ``AccountsSnapshot`` to the menu bar's render dict.

    Shape: ``{"accounts": [(num, email, is_active, display_usage, last_good, alias, disabled, fetched_at, login_expires_at, quarantined), ...],
    "active_email": str | None, "active_usage": dict | str | None,
    "active_alias": str | None, "holds": ..., "dead_logins": ...}``. The snapshot itself is
    produced by ``SnapshotSource`` (the paced read path), so this fetches
    nothing; its one read is the rotation guard's small hold marker
    (``read_hold_marker``, at ``marker_path``), taken here once per snapshot
    on the worker thread so that every row, panel and redraw of this
    snapshot agrees on which accounts are held, and no menu draw touches the
    disk. Per-account ``fetched_at`` is the underlying measurement's fetch
    time, used only for the pace marker (issue #125).
    ``login_expires_at``/``quarantined`` are the same fields the TUI's re-login
    note reads (``AccountSnapshot.login_expires_at``, sentinel ==
    ``USAGE_RELOGIN_REQUIRED``) — no extra credential read.
    """
    accounts = []
    orgs = {}
    active_email = None
    active_usage = None
    active_alias = None
    for acc in snap.accounts:
        orgs[acc.number] = getattr(acc, "org_uuid", "") or ""
        # A limit-resets entry reaches the menu only while it is this slot's
        # current account's (the pill, text row, VoiceOver, title and log
        # all read these two): the slot's stored uuid and organization, read
        # together after the collection.
        account_uuid = getattr(acc, "account_uuid", "") or ""
        account_org = getattr(acc, "account_org_uuid", "") or ""
        display = _attested_for_slot(
            _account_display_usage(acc.usage, acc.number), account_uuid, account_org
        )
        last_good = _attested_for_slot(acc.usage.last_good, account_uuid, account_org)
        accounts.append(
            (
                acc.number, acc.email, acc.is_active, display, last_good,
                acc.alias, acc.disabled, acc.usage.fetched_at,
                acc.login_expires_at, acc.usage.sentinel == USAGE_RELOGIN_REQUIRED,
            )
        )
        if acc.is_active:
            active_email, active_usage, active_alias = acc.email, display, acc.alias
    return {
        "accounts": accounts,
        "active_email": active_email,
        "active_usage": active_usage,
        "active_alias": active_alias,
        "orgs": orgs,
        "holds": read_hold_marker(marker_path),
        # Slots only the user can fix, by their sentinel: the note names the
        # slot ("re-login needed ... cswap login 3"), so its text is no key.
        "dead_logins": frozenset(
            acc.number for acc in snap.accounts if acc.usage.sentinel in DEAD_LOGIN_SENTINELS
        ),
        # By the slot's stored kind, which ``cswap login`` refuses by.
        "api_keys": frozenset(
            acc.number for acc in snap.accounts if getattr(acc, "kind", "oauth") == "api_key"
        ),
    }


# ---- the Re-login submenu's rows --------------------------------------------------

@dataclass(frozen=True)
class ReloginRow:
    """One account in the Re-login submenu, as ``relogin_rows`` orders them."""

    num: str
    email: str
    org: str | None  # with ``num`` and ``email``, the account a click means; None: not known
    account: str  # the left column: the slot number and ``account_identity``
    time: str  # the right column: "6d 14h", "needed", or "" with no time known
    spoken: str
    due: bool  # the sign-in is over, or ends within ``oauth.LOGIN_DUE_WITHIN_S``
    divider_before: bool = False  # the first row that is not due, after one that is
    index: int = 0  # its place among the rows, from the top
    off: bool = False  # greyed, and cannot be clicked: a sign-in runs


SIGNING_IN = "signing in…"  # the right column of the account that is being signed in
RELOGIN_STOP = "Stop signing in"  # the submenu's last row while a sign-in runs


# What would break a text out of its line (a row's name, a notice's string), or
# take the row's one tab: the control characters, the tab and the line breaks
# among them, and Unicode's own two line breaks.
_LINE_CONTROLS_RE = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]+")


def _account_on_one_line(email: str, alias: str | None, *, names_only: bool) -> str:
    """``account_identity`` on one line, whatever a roster edited by hand holds."""
    return _LINE_CONTROLS_RE.sub(" ", account_identity(email, alias, names_only=names_only))


def _is_ascii_digits(text: str) -> bool:
    """Plain ASCII digits; ``str.isdigit`` alone takes other scripts' digits too."""
    return text.isascii() and text.isdigit()


def _is_slot_number(text: str) -> bool:
    """A slot number in the one form the tool writes: plain digits with no leading zero.

    The tool numbers its slots from 1 (``_get_next_account_number``; a slot
    named by the user is refused below 1), so ``0`` is none either.
    """
    return _is_ascii_digits(text) and not text.startswith("0")


def _is_account_of(row: ReloginRow, email: str, org: str | None) -> bool:
    """Whether ``(email, org)``, in whatever slot, is the account of ``row``:
    the rule of the store's ``_holds_identity``, on what a snapshot has."""
    return row.email == email and (row.org is None or (org or "") == row.org)


def _entry_of(row: ReloginRow, snap: dict) -> tuple | None:
    """The entry ``snap`` has of the account of ``row``.

    That of the row's own slot while the account is in it, also when another
    slot holds it as well; else that of the one other slot that holds it now.
    None when no slot does, or when more than one other does: a row whose
    organization is not known can fit two, and a roster edited by hand can
    hold an account twice.
    """
    orgs = snap.get("orgs") or {}
    entries = [entry for entry in snap["accounts"] if _is_account_of(row, entry[1], orgs.get(entry[0]))]
    found = [entry for entry in entries if str(entry[0]) == row.num] or entries
    return found[0] if len(found) == 1 else None


def relogin_rows(
    snap: dict, *, names_only: bool, now: float, signing_in: ReloginRow | None = None
) -> list[ReloginRow]:
    """The accounts that can be signed in again, the most urgent first.

    Sign-ins that are over (a dead login, a time that has passed) lead, then
    the known times in order, then the accounts with no time known; the slot
    number settles a tie. ``due`` is the judgement of the note under an
    account's panel (``oauth.login_time_left``), so the divider and the notes
    agree. The two kinds ``cswap login`` refuses are left out: an API key, and
    an account added from a token that has only a placeholder address. So is a
    slot of a roster edited by hand whose number is not in the form the tool
    writes (``_is_slot_number``, ``relogin_choice``).
    A stored name is shown on one line, whatever it holds.

    ``signing_in`` is the row that was clicked while its account is being
    signed in: that account's row says so, and every row is off. It keeps the
    index it had at the click (the last place when fewer rows are left) and
    is ``due`` as it was then, whatever its own login and the other rows do. A
    helper stores the new login before it ends, the old one can run out, and
    another account's row can change its place; by any of these the row would
    leave the place where it was clicked. The others stand in their order
    around it.
    """
    dead = snap.get("dead_logins") or ()
    api_keys = snap.get("api_keys") or ()
    orgs = snap.get("orgs") or {}
    keyed, running = [], None
    for num, email, _active, _display, _last_good, alias, _disabled, _fetched_at, *extra in snap["accounts"]:
        number = str(num)
        if num in api_keys or email.endswith(TOKEN_PLACEHOLDER_DOMAIN) or not _is_slot_number(number):
            continue
        expires_at = extra[0] if extra else None
        left = None if expires_at is None else expires_at - now
        if num in dead or (left is not None and left <= 0):
            time_text, note, due, urgency = "needed", "re-login needed", True, (0, 0.0)
        elif left is None:
            time_text, note, due, urgency = "", "", False, (2, 0.0)
        else:
            time_text = oauth.format_countdown(left)
            note = f"re-login in {time_text}"
            due = oauth.login_time_left(expires_at, False, now) is not None
            urgency = (1, left)
        account = f"{number}  {_account_on_one_line(email, alias, names_only=names_only)}"
        row = ReloginRow(
            num=number, email=email, org=orgs.get(num), account=account, time=time_text,
            spoken=f"{account}, {note}" if note else account, due=due, off=signing_in is not None,
        )
        if signing_in is not None and signing_in.num == number and _is_account_of(signing_in, email, orgs.get(num)):
            running = replace(row, time=SIGNING_IN, spoken=f"{account}, signing in", due=signing_in.due)
        else:
            keyed.append(((urgency, len(number), number), row))  # by length, then text: 9 before 10
    rows = [row for _key, row in sorted(keyed, key=lambda pair: pair[0])]
    if running is not None:
        rows.insert(signing_in.index, running)  # past the end is the last place
    # One divider at the most. The rows' own order gives no second place for one;
    # around a row that keeps its index, one below it can become due.
    divider = next((i for i in range(1, len(rows)) if rows[i - 1].due and not rows[i].due), None)
    return [replace(row, index=i, divider_before=i == divider) for i, row in enumerate(rows)]


# ---- a command in a Terminal window: the dashboard, a re-login --------------------
#
# A menu can only show rows of text; the Textual dashboard (``cswap watch``)
# already draws the usage bars, so the menu bar opens it in a Terminal window
# rather than re-implementing it. ``cswap login`` needs a terminal too: it is a
# prompt. The menu bar writes a small launcher script under the backup
# directory and asks Terminal to open that file: no command line passes
# through the login shell's quoting, and ``open`` needs no Automation
# permission.
#
# One mechanism serves both. A ``TerminalJob`` brings what differs: the texts,
# the file name's prefix and when the window waits for Return. The command
# search, the environment, the working directory and the sweep are the same for
# every job; those that say "dashboard" in their names are not the dashboard's
# alone.

DASHBOARD_NAMES: tuple[str, ...] = ("cswap", "claude-swap")
# One launcher file per click, named by mkstemp: two menu bars sharing a
# backup directory can never overwrite each other's script. The name is
# "<the job's prefix><pid>.<random>.command", where <pid> is the menu bar that
# created it, so a later sweep can tell whose file it is without a clock.
DASHBOARD_SCRIPT_PREFIX = "open-dashboard."
RELOGIN_SCRIPT_PREFIX = "open-relogin."
DASHBOARD_SCRIPT_SUFFIX = ".command"
TERMINAL_BUNDLE_ID = "com.apple.Terminal"  # by id, so a renamed Terminal.app resolves
OPEN_TIMEOUT = 30  # seconds


@dataclass(frozen=True)
class TerminalJob:
    """What one use of the Terminal launcher says, and how its window ends."""

    prefix: str  # of the script's file name, the final dot included
    name: str  # what the menu bar's own messages call it
    subject: str  # what the script's messages call it
    status_var: str  # the shell variable for the exit status; "status" is read-only in zsh
    open_failed: str  # the log line and the notification's title when no window opened
    intro: str = ""  # a line the script prints before the command
    remedy: str = ""  # the end of the script's failure messages
    always_waits: bool = False  # wait for Return after success too, not only after a failure


DASHBOARD_JOB = TerminalJob(
    prefix=DASHBOARD_SCRIPT_PREFIX,
    name="dashboard",
    subject="the dashboard",
    status_var="dashboard_status",
    open_failed="Could not open dashboard",
    remedy=" Run: cswap watch",
)
# The result of a sign-in must stay readable whatever the Terminal profile
# does with a finished window, so this one waits after success as well.
RELOGIN_JOB = TerminalJob(
    prefix=RELOGIN_SCRIPT_PREFIX,
    name="re-login",
    subject="the re-login",
    status_var="relogin_status",
    open_failed="Could not open the re-login",
    always_waits=True,
)
TERMINAL_JOBS: tuple[TerminalJob, ...] = (DASHBOARD_JOB, RELOGIN_JOB)  # the sweep knows each prefix


def relogin_job(num: str) -> TerminalJob:
    """The re-login of account ``num``: its window says whose it is."""
    return replace(RELOGIN_JOB, intro=f"cswap: re-login of account {num}")


def _is_package_main(path: str) -> bool:
    """True when ``path`` is this package's ``__main__.py`` (a ``-m`` launch)."""
    return (
        os.path.basename(path) == "__main__.py"
        and os.path.basename(os.path.dirname(path)) == "claude_swap"
    )


def cswap_executable(
    argv0: str | None = None,
    which=shutil.which,
    python: str = sys.executable,
) -> list[str]:
    """Argv that runs the cswap that launched this process, its subcommand to follow.

    Reusing the launching executable keeps pipx, uv tool, and venv installs on
    their own build instead of whatever ``cswap`` happens to be first on PATH.
    Order: the launching console script; a ``python -m claude_swap`` launch
    (the same interpreter, before PATH can pick another install); PATH; and
    finally the current interpreter. Every result is absolute, because
    Terminal starts the command in the user's home directory, not our cwd.
    A module launch runs with ``-P``, as every Python child of the tool does
    (``launch_agent.resolve_program``): the folder it starts in is not put on
    ``sys.path``, so nothing there can stand in for the package.
    """
    arg = sys.argv[0] if argv0 is None else argv0
    if arg and os.path.basename(arg) in DASHBOARD_NAMES:
        if os.path.dirname(arg):
            return [os.path.abspath(arg)]
        found = which(arg)  # bare name: abspath would anchor it to the cwd
        if found:
            return [os.path.abspath(found)]
    if arg and _is_package_main(arg):
        return [python, "-P", "-m", "claude_swap"]
    for name in DASHBOARD_NAMES:
        found = which(name)
        if found:
            return [os.path.abspath(found)]
    return [python, "-P", "-m", "claude_swap"]


def dashboard_executable(
    argv0: str | None = None,
    which=shutil.which,
    python: str = sys.executable,
) -> list[str]:
    """Argv for the watch dashboard, of the cswap that launched this process."""
    return [*cswap_executable(argv0, which, python), "watch"]


def relogin_helper_problem(path: str) -> str | None:
    """Why ``path`` cannot be run as the re-login helper; None when it can.

    A helper is an absolute path to a regular file that the user may execute.
    """
    if not os.path.isabs(path):
        return "not an absolute path"
    if not os.path.exists(path):
        return "no such file"
    if not os.path.isfile(path):
        return "not a regular file"
    if not os.access(path, os.X_OK):
        return "not executable"
    return None


class ReloginProgram(Enum):
    """The program that renews an account."""

    OWN = auto()  # the tool's own ``cswap login N``, which needs a terminal
    HELPER = auto()  # the one the ``relogin_helper`` setting names


def relogin_command(
    num: str, helper: str, *, live_signed_out: bool | None
) -> tuple[list[str], str | None]:
    """The command of ``relogin_choice``, and why a set ``helper`` is not the one that runs."""
    _program, cmd, problem = relogin_choice(num, helper, live_signed_out=live_signed_out)
    return cmd, problem


def relogin_choice(
    num: str, helper: str, *, live_signed_out: bool | None
) -> tuple[ReloginProgram, list[str], str | None]:
    """The program that renews account ``num``, its argv, and why a set ``helper`` is not it.

    The tool's own ``cswap login N``, unless ``helper`` (the ``relogin_helper``
    setting) names a usable program, which is called as ``<program> N``. For
    the live account while it is signed out it is always the tool's own:
    only that command writes the live login as well as the saved one. The
    same when ``live_signed_out`` is None, not known: the tool's command is
    right for every account, the helper only for one known not to be that.

    Raises ValueError for a ``num`` that is no slot number as the tool writes
    one (``_is_slot_number``): ``cswap login`` would read a word there as an
    alias or an address, and so sign in some other account. The launcher
    shows the message, as it does any failure.
    """
    if not _is_slot_number(num):
        raise ValueError(f"{num!r} is not an account number. Nothing was started.")
    problem = None
    if helper and live_signed_out is False:
        problem = relogin_helper_problem(helper)
        if problem is None:
            return ReloginProgram.HELPER, [helper, num], None
    return ReloginProgram.OWN, [*cswap_executable(), "login", num], problem


class ReloginRoute(Enum):
    """Where a click on a Re-login row runs."""

    DROPPED = auto()  # nowhere, and nothing is said
    REFUSED = auto()  # nowhere, and the click is told that its account left the slot
    OWN_IN_TERMINAL = auto()
    HELPER_IN_TERMINAL = auto()
    HELPER_IN_BACKGROUND = auto()


class ReloginRead(Enum):
    """What the read of the time an account's sign-in ends came to, at a click."""

    DONE = auto()  # also when the login carries no such time
    NOT_HELD = auto()  # the slot holds another account by now, or none
    FAILED = auto()


def relogin_route(
    *, running: bool, program: ReloginProgram | None, marked: bool, read_before: Callable[[], ReloginRead]
) -> ReloginRoute:
    """Where a click runs, the first of these that holds.

    1. A background sign-in is ``running``, for any account: the click is
       dropped. The rows are off while one runs, so it was already on its way.
       ``program`` may be None here: a dropped click needs no choice.
    2. The program is the tool's own command: a Terminal window. It prints a
       link and takes a pasted code.
    3. The account is ``marked``, its last background sign-in did not finish:
       the helper in a Terminal window, where it can take a code as well.
    4. ``read_before`` looks when the account's sign-in ends. It found another
       account in the slot, or none: the click is refused, as it is when the
       roster check finds that. It failed: the helper in a Terminal window,
       where it says itself how it went. Out of sight nobody could tell, with
       nothing to compare.
    5. The helper in the background.

    ``read_before`` asks the keychain, so it is called at step 4 and at no
    other.
    """
    if running:
        return ReloginRoute.DROPPED
    if program is not ReloginProgram.HELPER:
        return ReloginRoute.OWN_IN_TERMINAL
    if marked:
        return ReloginRoute.HELPER_IN_TERMINAL
    return {
        ReloginRead.NOT_HELD: ReloginRoute.REFUSED,
        ReloginRead.FAILED: ReloginRoute.HELPER_IN_TERMINAL,
        ReloginRead.DONE: ReloginRoute.HELPER_IN_BACKGROUND,
    }[read_before()]


class ReloginRun(Enum):
    """How the helper's run in the background went."""

    ENDED = auto()  # by itself, whatever its exit status
    STOPPED = auto()  # by the person
    TIMED_OUT = auto()
    NOT_STARTED = auto()  # it could not be


class ReloginResult(Enum):
    """What a background sign-in came to."""

    SIGNED_IN_AGAIN = auto()
    DID_NOT_FINISH = auto()
    ACCOUNT_MOVED = auto()


@dataclass(frozen=True)
class ReloginEnd:
    """How a background sign-in ended, as ``relogin_end`` decides it."""

    result: ReloginResult
    reason: ReloginRun | None = None  # of DID_NOT_FINISH; ENDED says no more than that
    ends_at: float | None = None  # of SIGNED_IN_AGAIN: when the new sign-in ends


def relogin_end(
    *, held: bool, before: float | None, after: float | None, now: float, run: ReloginRun
) -> ReloginEnd:
    """How a background sign-in ended, the first of these that holds.

    1. The account is no longer ``held`` by the slot of the click, under its
       address and organization: it moved, and the slot's login is not its own.
    2. Its sign-in ends later than it did (``after`` than ``before``, None: no
       time known), or its end is known where it was not, and that end is
       still ahead of ``now``: signed in again, however the run went. A
       sign-in the person approved stands, also when they then stopped the
       helper.
    3. It did not finish, and ``run`` is the reason.

    The helper's exit status is not asked for. A helper can end with 0 and
    have saved nothing, and can be interrupted after its sign-in stands.
    """
    if not held:
        return ReloginEnd(ReloginResult.ACCOUNT_MOVED)
    if after is not None and after > now and (before is None or after > before):
        return ReloginEnd(ReloginResult.SIGNED_IN_AGAIN, ends_at=after)
    return ReloginEnd(ReloginResult.DID_NOT_FINISH, reason=run)


# How long a background sign-in may take, in seconds. The sign-in itself takes
# a minute; a helper may first wait for locks of its own.
RELOGIN_RUN_LIMIT = 30 * 60

_RELOGIN_REASONS: dict[ReloginRun, str] = {
    ReloginRun.STOPPED: "It was stopped. ",
    ReloginRun.TIMED_OUT: f"It took longer than {RELOGIN_RUN_LIMIT // 60} minutes. ",
    ReloginRun.NOT_STARTED: "The helper could not be started. ",
    ReloginRun.ENDED: "",  # nothing the menu bar knows more of
}


def relogin_notice(
    end: ReloginEnd, row: ReloginRow, snap: dict, *, names_only: bool, now: float
) -> tuple[str, str]:
    """The subtitle and the message of the notice that tells how the background
    sign-in of ``row``, as it was clicked, ended.

    The account is named as its row in ``snap`` names it, in whichever slot it
    is by now, with single spaces: the name stands in a sentence here, and the
    two before an address are a column's. One that ``snap`` does not hold is
    named by the number the person clicked, and its address is not told: the
    person may show it by a name, and nobody can say so any more. So is one
    that moved while the run went on: who it was is not in that slot now.
    """
    if end.result is ReloginResult.ACCOUNT_MOVED:
        return (
            f"The sign-in of account {row.num} did not finish",
            "The account was removed or moved while it ran.",
        )
    entry, name = _entry_of(row, snap), None
    if entry is not None:
        name = re.sub(" +", " ", _account_on_one_line(row.email, entry[5], names_only=names_only))
    if end.result is ReloginResult.SIGNED_IN_AGAIN:
        lasts = oauth.format_countdown(end.ends_at - now)
        return (
            f"{name or f'Account {row.num}'} is signed in again",
            f"The sign-in lasts {lasts}. You can close its browser window.",
        )
    return (
        f"The sign-in of {name or f'account {row.num}'} did not finish",
        f"{_RELOGIN_REASONS[end.reason]}Click the account again to do it in a Terminal window.",
    )


# Environment variables that decide which profile, data directory, and copy of
# the package the dashboard runs with. The dashboard starts in a fresh Terminal
# shell whose rc files may export their own values, so each key is pinned to
# the menu bar's state: set to its value when the menu bar has it (even when
# empty), removed when it does not. Nothing else from the environment is
# touched. PYTHONPATH keeps a checkout-run ``python -m`` install importable.
# HOME is here because the account store (~/.claude-swap-backup) and, with
# CLAUDE_CONFIG_DIR unset, the default profile both resolve through it; a
# menu bar started with another HOME than Terminal's login shell would
# otherwise open a different store. The launcher's own ``cd`` uses the
# absolute working directory, so nothing in the script depends on HOME.
DASHBOARD_ENV_KEYS: tuple[str, ...] = (
    "CLAUDE_CONFIG_DIR",
    "CLAUDE_SECURESTORAGE_CONFIG_DIR",
    "XDG_DATA_HOME",
    "PYTHONPATH",
    "HOME",
)

# macOS's BSD env supports ``-u`` (checked: ``env -u HOME env`` prints no
# HOME=).
ENV_PROGRAM = "/usr/bin/env"

DASHBOARD_CWD_GONE = (
    "The menu bar's working directory no longer exists; restart the menu bar."
)


def dashboard_env(environ=None) -> dict[str, str | None]:
    """Each of DASHBOARD_ENV_KEYS mapped to its value, or None when unset.

    Values are never rewritten: the keychain service name is derived from the
    exact CLAUDE_CONFIG_DIR string, so absolutizing a relative value would
    make the dashboard read a different credential. A relative value keeps its
    meaning because the dashboard starts in the menu bar's working directory.
    """
    source = os.environ if environ is None else environ
    return {key: source.get(key) for key in DASHBOARD_ENV_KEYS}


def dashboard_cwd(getcwd=os.getcwd) -> str | None:
    """The menu bar's working directory, or None if it no longer exists.

    None means the dashboard must not be opened: without the cd, relative
    profile and PYTHONPATH values would resolve somewhere else.
    """
    try:
        return getcwd()
    except OSError:
        return None


_PAUSE = (
    "printf '%s\\n' 'Press Return to close this window.' >&2\n"
    "read -r _ || :\n"
)


def _indent(text: str, prefix: str) -> str:
    return "".join(prefix + line + "\n" for line in text.splitlines())


def terminal_script(
    job: TerminalJob,
    cmd: list[str],
    env: dict[str, str | None] | None,
    cwd: str,
) -> str:
    """The launcher script Terminal runs for ``job``.

    It deletes itself first (the shell keeps reading its open copy), prints
    the job's intro if it has one, enters the menu bar's working directory,
    and runs ``env -u ... K=v ... <cmd>`` in the foreground. It does not
    ``exec``: it stays behind so that when the command cannot start or exits
    with an error, it can say so. Both that case and a directory Terminal
    cannot enter (a privacy-protected folder, say) print a message and wait
    for Return, because Terminal runs the file as ``<file> ; exit;`` and a
    profile set to close the window when the shell exits would otherwise hide
    it. A job that ``always_waits`` has its one pause at the end, after a
    clean exit as well. The script never calls ``exit``.

    env takes its first ``NAME=value`` operand as an assignment, so a program
    path containing ``=`` is run through ``/bin/sh -c 'exec "$0" "$@"'``
    rather than being env's utility operand.
    """
    argv = list(cmd)
    if env:
        unset = [key for key, value in env.items() if value is None]
        assigned = [f"{key}={value}" for key, value in env.items() if value is not None]
        if "=" in argv[0]:
            argv = ["/bin/sh", "-c", 'exec "$0" "$@"', *argv]
        argv = [ENV_PROGRAM, *(arg for key in unset for arg in ("-u", key)), *assigned, *argv]
    cd_message = (
        f"cswap: cannot open {job.subject} from {cwd} "
        f"(Terminal may not have access to it).{job.remedy}"
    )
    after_failure = "" if job.always_waits else _PAUSE
    return (
        "#!/bin/sh\n"
        'rm -f -- "$0"\n'
        + (f"printf '%s\\n' {shlex.quote(job.intro)}\n" if job.intro else "")
        + f"if cd {shlex.quote(cwd)}; then\n"
        f"    {' '.join(shlex.quote(part) for part in argv)}\n"
        f"    {job.status_var}=$?\n"
        f'    if [ "${job.status_var}" -ne 0 ]; then\n'
        f"        printf '%s\\n' \"cswap: {job.subject} exited with status"
        f" ${job.status_var}.{job.remedy}\" >&2\n"
        + _indent(after_failure, "        ")
        + "    fi\n"
        "else\n"
        f"    printf '%s\\n' {shlex.quote(cd_message)} >&2\n"
        + _indent(after_failure, "    ")
        + "fi\n"
        + (_PAUSE if job.always_waits else "")
    )


def dashboard_script(cmd: list[str], env: dict[str, str | None] | None, cwd: str) -> str:
    """The launcher script Terminal runs to open the dashboard."""
    return terminal_script(DASHBOARD_JOB, cmd, env, cwd)


def create_terminal_script(directory: Path, text: str, prefix: str) -> Path:
    """Write ``text`` to a new, uniquely named owner-only executable.

    mkstemp picks a name no other creation collides with, so the name is
    never reused across launches: one menu bar's click cannot overwrite the
    script another click (or another menu bar sharing the backup directory)
    is about to run. On any failure the file is removed.
    """
    fd, name = tempfile.mkstemp(
        dir=directory,
        prefix=f"{prefix}{os.getpid()}.",
        suffix=DASHBOARD_SCRIPT_SUFFIX,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.chmod(name, 0o700)
    except BaseException:
        _remove_quietly(name)
        raise
    return Path(name)


def create_dashboard_script(directory: Path, text: str) -> Path:
    """``create_terminal_script`` under the dashboard's file name."""
    return create_terminal_script(directory, text, DASHBOARD_JOB.prefix)


PID_MAX = 2**31 - 1  # pid_t is a signed 32-bit int


def _launcher_pid(name: str) -> int | None:
    """The creating pid from a launcher script name, or None for any other name.

    A launcher's name is the prefix of a job, the pid, a dot, mkstemp's
    random part, which holds no dot, and the suffix. A name that differs in
    any of it is someone's own file. Only plain ASCII digits with no leading
    zero, as the launcher writes its pid, and up to PID_MAX count; anything
    else is not a pid this sweep can reason about.
    """
    prefix = next((job.prefix for job in TERMINAL_JOBS if name.startswith(job.prefix)), None)
    if prefix is None or not name.endswith(DASHBOARD_SCRIPT_SUFFIX):
        return None
    segment, _, middle = name[len(prefix):-len(DASHBOARD_SCRIPT_SUFFIX)].partition(".")
    if not middle or "." in middle:
        return None
    if not _is_ascii_digits(segment) or segment.startswith("0"):
        return None
    pid = int(segment)
    return pid if pid <= PID_MAX else None


def _pid_alive(pid: int) -> bool:
    """Whether a process with this pid exists. Unknown counts as alive."""
    if sys.platform == "win32":  # os.kill(pid, 0) is a console interrupt there
        return pid > PID_MAX or is_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:  # PermissionError: it exists but belongs to someone else
        return True
    except (OverflowError, ValueError):  # not representable as a pid_t
        return True
    return True


def sweep_stale_dashboard_scripts(directory: Path) -> int:
    """Delete launcher scripts, of any job, left by menu bars that are no longer running.

    A script normally deletes itself when Terminal runs it, but ``open`` can
    succeed while Terminal never runs the file (quit mid-launch, a cancelled
    dialog), and the menu bar that made it may then quit. Each name carries
    the creating pid; a file is removed only when that process is gone, so a
    running instance's pending launch is never touched, whatever the clock
    does. Names of any other form (``_launcher_pid``), and anything that is
    not a regular file, are left alone. Returns how many were removed. Never raises: an
    unexpected error on one entry is logged at debug and the sweep goes on.
    """
    try:
        entries = list(os.scandir(directory))
    except Exception:  # OSError for a missing directory; anything else too
        return 0
    removed = 0
    for entry in entries:
        try:
            pid = _launcher_pid(entry.name)
            if pid is None or not entry.is_file(follow_symlinks=False):
                continue
            if not _pid_alive(pid):
                os.unlink(entry.path)
                removed += 1
        except OSError:
            continue
        except Exception:
            # One odd entry must never block the launch that is sweeping.
            logging.getLogger("claude-swap").debug(
                "Skipped launcher %s during sweep", entry.name, exc_info=True
            )
            continue
    return removed


def _remove_quietly(path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def open_in_terminal(
    job: TerminalJob,
    cmd: list[str],
    script_dir: Path,
    cwd: str,
    env: dict[str, str | None] | None = None,
    run=None,
    create=None,
) -> tuple[bool, str]:
    """Write ``job``'s launcher script for ``cmd`` and open it in Terminal. Returns (ok, message).

    Never raises. When ``open`` fails, nothing will run the script, so it is
    removed here; otherwise the script removes itself. ``run`` defaults to
    ``subprocess.run``, looked up at call time, and ``create`` to
    ``create_terminal_script`` under the job's file name.
    """
    create = create or (lambda directory, text: create_terminal_script(directory, text, job.prefix))
    try:
        script_path = create(script_dir, terminal_script(job, cmd, env=env, cwd=cwd))
    except OSError as exc:
        return False, f"Could not write the {job.name} launcher script: {exc}"
    run = run or subprocess.run
    try:
        proc = run(
            ["open", "-b", TERMINAL_BUNDLE_ID, str(script_path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=OPEN_TIMEOUT,
        )
    except FileNotFoundError:
        _remove_quietly(script_path)
        return False, "the open command was not found"
    except subprocess.TimeoutExpired:
        _remove_quietly(script_path)
        return False, f"open did not finish within {OPEN_TIMEOUT}s"
    except OSError as exc:
        _remove_quietly(script_path)
        return False, f"open failed to start: {exc}"
    if proc.returncode != 0:
        _remove_quietly(script_path)
        reason = (proc.stderr or "").strip().splitlines()
        return False, (reason[-1][:200] if reason else f"open exited with status {proc.returncode}")
    return True, f"Opened {job.name} in Terminal"


def open_dashboard_terminal(
    cmd: list[str],
    script_dir: Path,
    cwd: str,
    env: dict[str, str | None] | None = None,
    run=None,
    create=create_dashboard_script,
) -> tuple[bool, str]:
    """``open_in_terminal`` for the dashboard."""
    return open_in_terminal(DASHBOARD_JOB, cmd, script_dir, cwd, env=env, run=run, create=create)


def _open_from_here(script_dir: Path, open_terminal) -> tuple[bool, str]:
    """``open_terminal(cwd)`` from the menu bar's working directory.

    Runs on a launcher's worker thread. Stale scripts from launches Terminal
    never ran are swept first, before this launch creates its own.
    """
    sweep_stale_dashboard_scripts(script_dir)
    cwd = dashboard_cwd()
    if cwd is None:
        return False, DASHBOARD_CWD_GONE  # fail closed rather than drop the cd
    return open_terminal(cwd)


def _open_dashboard_from_here(script_dir: Path) -> tuple[bool, str]:
    """Open the dashboard with this process's install, profile, and cwd."""
    return _open_from_here(
        script_dir,
        lambda cwd: open_dashboard_terminal(dashboard_executable(), script_dir, cwd, env=dashboard_env()),
    )


def open_relogin_from_here(num: str, cmd: list[str], script_dir: Path) -> tuple[bool, str]:
    """Run ``cmd``, the re-login of account ``num``, with this process's profile and cwd."""
    return _open_from_here(
        script_dir,
        lambda cwd: open_in_terminal(relogin_job(num), cmd, script_dir, cwd, env=dashboard_env()),
    )


class TerminalLauncher:
    """Opens a job's window on a worker thread so the menu never freezes.

    rumps runs click handlers on the main thread, so writing the launcher
    script and waiting on ``open`` (up to OPEN_TIMEOUT) inline would stall
    every menu action and timer. Mirrors the refresh
    worker: an in-flight flag drops repeat clicks, the worker only stores a
    failure, and the main-thread sync tick collects every one with
    :meth:`take_error` to show it under ``job.open_failed``.

    ``open_fn`` runs on the worker with whatever the click gave
    :meth:`start`, and returns ``(ok, message)``.
    """

    def __init__(self, logger, job: TerminalJob, open_fn, start_thread=None):
        self._logger = logger
        self.job = job
        self._open = open_fn
        self._start_thread = start_thread or (
            lambda target: threading.Thread(target=target, daemon=True).start()
        )
        self._lock = threading.Lock()
        self._errors: list[str] = []  # in the order they happened, until the tick takes them
        self.in_flight = False

    def start(self, *args) -> bool:
        """Begin opening the window; False if an open is already running."""
        if self.in_flight:
            return False
        self.in_flight = True
        try:
            self._start_thread(lambda: self._run(*args))
        except Exception as exc:
            self.in_flight = False
            self._fail(str(exc) or type(exc).__name__)
        return True

    def _run(self, *args) -> None:
        try:
            try:
                ok, message = self._open(*args)
            except Exception as exc:  # the helper returns errors; this is a backstop
                ok, message = False, str(exc) or type(exc).__name__
            if not ok:
                self._fail(message)
        finally:
            self.in_flight = False

    def _fail(self, message: str) -> None:
        self._logger.warning("%s: %s", self.job.open_failed, message)
        with self._lock:
            self._errors.append(message)

    def take_error(self) -> str | None:
        """Return and clear the oldest pending failure message (main thread).

        Two starts can both fail between two ticks: call it until it gives
        None, so that each failure is told.
        """
        with self._lock:
            return self._errors.pop(0) if self._errors else None


class DashboardLauncher(TerminalLauncher):
    """The launcher of the dashboard, whose scripts go to ``script_dir``."""

    def __init__(self, logger, script_dir=None, open_fn=None, start_thread=None):
        if open_fn is None:
            if script_dir is None:
                raise ValueError("DashboardLauncher needs script_dir or open_fn")
            script_dir = Path(script_dir)
            open_fn = lambda: _open_dashboard_from_here(script_dir)  # noqa: E731
        super().__init__(logger, DASHBOARD_JOB, open_fn, start_thread)


# ---- a re-login helper in the background -------------------------------------------
#
# The helper that ``relogin_helper`` names does its work through the browser, so
# it needs no terminal: it runs out of sight, and the store says how it went.

RELOGIN_STOP_WAIT = 20  # seconds a helper has to end by itself after the terminate signal


def start_relogin_helper(argv: list[str]) -> subprocess.Popen:
    """Start the helper with nothing to read and nowhere to write.

    Its output can name an account and hold the link of the sign-in, so
    nobody keeps it. It leads a session of its own: it is no part of the
    menu bar's process group and goes on when the menu bar quits. The
    environment and the working directory are the menu bar's.

    ``subprocess`` directly: ``spawn.run`` waits for its program, and hands a
    call that asks for a session to ``subprocess`` anyway.
    """
    return subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def signal_relogin_helper(pid: int, *, kill: bool) -> None:
    """The terminate signal to the helper alone, or with ``kill`` the kill signal to its group.

    The helper leads its group, so ``pid`` is the group's number as well. For
    a helper that has not been reaped yet: until then the number is its own.
    """
    try:
        if kill:
            os.killpg(pid, signal.SIGKILL)
        else:
            os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass  # it has ended; macOS refuses a signal to a group whose ended leader alone is left


def _failure_name(exc: Exception) -> str:
    """How a log line of the Re-login item names an error: by the log's own rule
    (``_class_name``), which may raise on a hostile class. Never raises.

    Its callers write the line after the ``except`` clause and not in it: a log
    handler that cannot write prints the error being handled together with its
    own, and with it the words that the line leaves out.
    """
    try:
        return _class_name(type(exc))
    except Exception:
        return UNNAMED_FAILURE


_ERROR_NUMBER_MAX = 20  # characters; no system's error number comes near it


def _start_failure_name(exc: Exception) -> str:
    """``_failure_name`` for a helper that could not be started, with the error's
    number when it has a short one: "OSError (errno 8)". Never raises.

    There the number says what the class does not. It is the one a failed read's
    line has (``_status``), never the system's words for it (``strerror``): an
    error can carry any text as those. A number can carry one as well, in its
    digits, and whether a long one can be written out at all is a setting of
    the interpreter; so only a short one is told.
    """
    name = _failure_name(exc)
    try:
        status = _status(exc) or ""
    except Exception:  # longer than the interpreter writes out
        status = ""
    _attribute, _space, number = status.partition(" ")
    return f"{name} ({status})" if 0 < len(number) <= _ERROR_NUMBER_MAX else name


@dataclass(frozen=True)
class ReloginDone:
    """A background sign-in that is over: the row that was clicked, and its end."""

    row: ReloginRow
    end: ReloginEnd


class BackgroundRelogin:
    """Runs the re-login helper of one account out of sight, one run for the whole app.

    Mirrors :class:`TerminalLauncher`, for a run that takes minutes: each run
    has a worker thread, which starts the helper, waits for it, and asks the
    store how the sign-in ended; the main-thread sync tick collects that with
    :meth:`take`. One run is held from its :meth:`start` until its end was
    taken, and a start in between is refused: the helper is one program for
    every account, and would refuse a second run of itself minutes later.
    :attr:`running` alone says which account is being signed in, and whoever
    sees one there can :meth:`stop` it: the two begin and end together.

    ``look(row)`` says whether the row's account still holds its slot and when
    its sign-in ends, from one look at the store at that moment, and raises
    when the store cannot be read. The rest are seams for tests, and the
    waits, in seconds.
    """

    def __init__(
        self,
        logger,
        *,
        look: Callable[[ReloginRow], LoginExpiry],
        start_process=None,
        signal_process=None,
        start_thread=None,
        clock=time.monotonic,
        now=time.time,
        limit: float = RELOGIN_RUN_LIMIT,
        stop_wait: float = RELOGIN_STOP_WAIT,
        poll: float = 0.2,
    ):
        self._logger = logger
        self._look = look
        self._start_process = start_process or start_relogin_helper
        self._signal_process = signal_process or signal_relogin_helper
        self._start_thread = start_thread or (
            lambda target: threading.Thread(target=target, daemon=True).start()
        )
        self._clock = clock
        self._now = now
        self._limit = limit
        self._stop_wait = stop_wait
        self._poll = poll
        self._lock = threading.Lock()
        self._row: ReloginRow | None = None  # of the run that is held; None: none is
        self._stop = threading.Event()  # the same run's, a new one for each
        self._done: ReloginDone | None = None  # its end, until the tick takes it

    def start(self, row: ReloginRow, argv: list[str], before: float | None) -> bool:
        """Begin a run of ``argv`` for the account of ``row``; False while one is held.

        ``before`` is when the account's sign-in ends, read right before this
        (None: its login carries no time).
        """
        with self._lock:
            if self._row is not None:
                return False
            self._row, stop = row, threading.Event()
            self._stop = stop
        failure = None
        try:
            self._start_thread(lambda: self._work(row, before, lambda: self._run(row, argv, stop)))
        except Exception as exc:
            failure = _start_failure_name(exc)
        if failure is not None:
            self._work(row, before, lambda: ReloginRun.NOT_STARTED)
            self._not_started(row, failure)  # last: were it to raise before, the run would have no end
        return True

    @property
    def running(self) -> ReloginRow | None:
        """The row of the run that is held, as it was clicked; None while none is."""
        with self._lock:
            return self._row

    def stop(self, row: ReloginRow) -> None:
        """End the run of ``row``, the very object :attr:`running` gave; nothing when it
        is ending already, or when another run is held by now, or none."""
        with self._lock:
            if self._row is row:
                self._stop.set()

    @property
    def stopping(self) -> bool:
        """Whether the run that is held was told to stop."""
        with self._lock:
            return self._row is not None and self._stop.is_set()

    @property
    def ended(self) -> ReloginDone | None:
        """The end of the run that is held, once it has one. The run stays held until
        :meth:`take`: what the next start goes by is put right in between."""
        with self._lock:
            return self._done

    def take(self) -> ReloginDone | None:
        """Return the end of the run, once (main thread); the next one can start then."""
        with self._lock:
            done, self._done = self._done, None
            if done is not None:
                self._row = None
            return done

    def _not_started(self, row: ReloginRow, why: str) -> None:
        self._logger.warning("The re-login helper of account %s could not be started: %s", row.num, why)

    def _work(self, row: ReloginRow, before: float | None, go: Callable[[], ReloginRun]) -> None:
        """One run: what ``go`` does, and then how the sign-in ended, whichever
        way the run went. Whatever happens here, it comes to an end, or the
        menu would say that the account is being signed in for good."""
        run, failure = ReloginRun.ENDED, None
        end = ReloginEnd(ReloginResult.DID_NOT_FINISH, reason=run)
        try:
            try:
                run = go()
            except Exception as exc:
                failure = _failure_name(exc)
            if failure is not None:
                self._unforeseen(row, failure)
            end = self._judge(row, before, run)
        finally:
            with self._lock:
                self._done = ReloginDone(row, end)

    def _unforeseen(self, row: ReloginRow, why: str) -> None:
        self._logger.warning("The background sign-in of account %s stopped unexpectedly: %s", row.num, why)

    def _run(self, row: ReloginRow, argv: list[str], stop: threading.Event) -> ReloginRun:
        """Start the helper and wait for it to end, by itself or early.

        Once it was started, whatever fails here ends it as a stop does: with
        a helper that nobody waits for, the next run could start beside it.
        """
        deadline = self._clock() + self._limit
        if dashboard_cwd() is None:
            # As for the Terminal window (``_open_from_here``): the helper runs
            # in this directory, and a relative path in its environment would
            # lead nowhere.
            self._not_started(row, DASHBOARD_CWD_GONE)
            return ReloginRun.NOT_STARTED
        failure = None
        try:
            proc = self._start_process(argv)
        except Exception as exc:
            failure = _start_failure_name(exc)
        if failure is not None:
            self._not_started(row, failure)
            return ReloginRun.NOT_STARTED
        run = ReloginRun.ENDED
        try:
            while proc.poll() is None:
                if stop.wait(self._poll):
                    early = ReloginRun.STOPPED
                elif self._clock() >= deadline:
                    early = ReloginRun.TIMED_OUT
                else:
                    continue
                if proc.poll() is None:  # else it ended by itself since the last look
                    run = early
                    self._end_early(row, proc)
                break
        except Exception as exc:
            failure = _failure_name(exc)
        if failure is not None:
            # Not one that was waited for, whose number is not its own any more, nor
            # one that was to be ended early already: the steps are tried once.
            if proc.returncode is None and run is ReloginRun.ENDED:
                self._end_early(row, proc)
            self._unforeseen(row, failure)  # last: were it to raise before, nobody would end the helper
        # The status alone. It decides nothing, and the helper's output is not kept.
        # Only a plain whole number is one; None is that of a helper no signal has ended.
        status = proc.returncode
        said = f"status {status}" if type(status) is int else "no status"
        self._logger.info("The re-login helper of account %s ended with %s", row.num, said)
        return run

    def _end_early(self, row: ReloginRow, proc: subprocess.Popen) -> None:
        """The terminate signal, a wait, and the kill signal for a helper that did not end.

        A helper that is terminated can end its own work in its own order: the
        sign-in it was at, its locks. A kill leaves that half done. One that
        is still there after both waits is given up.

        A signal that could not be sent does not end the wait: the helper may
        end all the same, and a run left here would lose sight of it. The log
        has a line for it, or nothing would say why a helper was given up. It
        is written once the steps are over: were it to raise in between, the
        steps that are left would not be tried.

        A wait that fails says no more than one whose time ran out, that the
        helper has not ended yet, and like it has no line. Each step is tried
        once. When the helper's status is known by then it was waited for, and
        its number is not its own any more: no signal follows.
        """
        failures = []
        for kill in (False, True):
            try:
                self._signal_process(proc.pid, kill=kill)
            except Exception as exc:
                failures.append(_failure_name(exc))
            try:
                proc.wait(timeout=self._stop_wait)
                break
            except Exception:  # ``TimeoutExpired``, or an error of the wait itself
                if proc.returncode is not None:
                    break
        for failure in failures:
            self._logger.warning("The re-login helper of account %s could not be signalled: %s", row.num, failure)

    def _judge(self, row: ReloginRow, before: float | None, run: ReloginRun) -> ReloginEnd:
        """How the sign-in ended, as the store has it now (``relogin_end``).

        One look gives the slot's holder and the time: in two, the slot could
        change hands in between and another account's sign-in be told as this
        one's. A store that cannot be read shows no new sign-in, nor that the
        account moved: the sign-in did not finish as far as anyone can tell.
        """
        try:
            found = self._look(row)
            return relogin_end(
                held=found.held, before=before, after=found.expires_at, now=self._now(), run=run
            )
        except Exception as exc:
            failure = _failure_name(exc)  # its name alone: a message could quote what was read
        self._logger.debug("How the sign-in of account %s ended could not be read: %s", row.num, failure)
        return ReloginEnd(ReloginResult.DID_NOT_FINISH, reason=run)


# ---- notices ----------------------------------------------------------------------

# The program that posts the notices: the system's script runner. Measured on
# macOS 27.3: a notice it posts shows as a banner, and the same one posted by
# the library (``rumps.notification``, the system's older notification
# interface) does not show. None: no runner, every notice goes to the library.
NOTICE_RUNNER: str | None = "/usr/bin/osascript"
NOTICE_TIMEOUT = 10  # seconds


def applescript_string(text: str) -> str:
    """``text`` as one string of AppleScript, on one line whatever it holds.

    The script is sent as UTF-8. Half of a surrogate pair, which an
    undecodable file name in an error's words holds, has no such form and
    becomes a question mark.
    """
    line = _LINE_CONTROLS_RE.sub(" ", text).encode("utf-8", "replace").decode("utf-8")
    return '"' + line.replace("\\", "\\\\").replace('"', '\\"') + '"'


def notice_script(title: str, subtitle: str, message: str) -> str:
    """The one statement that posts a notice."""
    return (
        f"display notification {applescript_string(message)}"
        f" with title {applescript_string(title)}"
        f" subtitle {applescript_string(subtitle)}"
    )


def notify(title: str, subtitle: str, message: str, *, run=None) -> None:
    """Post one notice; raises no error (what is no ``Exception`` passes through).

    Through the system's script runner, or through the library when that did
    not post. The caller waits for the runner (a call took 0.15 seconds), so
    two notices come in the order they were posted. A runner that ran out of
    time may have posted before it hung; the library is asked all the same,
    since a notice told twice is better than one not told.

    A notice can name an account. Other programs on the Mac can read the
    runner's arguments, so the script goes to its standard input. And nothing
    is said to the log, also not when neither posted: an error, its class's
    name and what a failing log handler prints can each carry a notice's text.
    ``run`` defaults to ``spawn.run``, looked up at call time.
    """
    if NOTICE_RUNNER:
        try:
            proc = (run if run is not None else spawn.run)(
                [NOTICE_RUNNER],
                input=notice_script(title, subtitle, message).encode("utf-8"),
                capture_output=True,
                timeout=NOTICE_TIMEOUT,
            )
            status = getattr(proc, "returncode", None)  # guarded too: ``run`` may give back anything
            if type(status) is int and status == 0:  # only a plain integer is a status, not a boolean
                return
        except Exception:
            pass  # not posted: the library's turn
    try:
        import rumps  # lazy, as everywhere here: this module loads without it

        rumps.notification(title, subtitle, message)
    except Exception:
        pass  # lost without a trace


def _take_worker_snapshot(
    snapshot_source, *, full: bool, has_engine: bool, fresh: bool = False
) -> tuple[dict, bool]:
    """Take and adapt one display snapshot; returns ``(snap, store_only)``.

    Routine ticks read store-only while the hosted auto-switch engine is
    running; an explicit Refresh now (``full=True``) still runs a store-governed
    on-demand pass. ``fresh`` (a Refresh now press) re-measures every account
    now, as ``cswap list --fresh`` does, engine or not.
    """
    store_only = has_engine and not (full or fresh)
    raw = snapshot_source.take(full=full, store_only=store_only, fresh=fresh)
    return _adapt_snapshot(raw), store_only


# macOS 26 stopped drawing status items for processes launched through an
# exec trampoline, and a CPython *framework* build is exactly that: its
# ``bin/python3.x`` is a stub that posix_spawns into ``Python.app``
# (Mac/Tools/pythonw.c). Homebrew and python.org ship framework builds;
# uv-managed and most other interpreters do not.
#
# Measured on macOS 26.6.2 with rumps 0.4.0, same bare rumps app throughout:
#
#   Homebrew 3.14.6   sys._framework 'Python'   no status item
#   Homebrew 3.10.21  sys._framework 'Python'   no status item
#   uv 3.14.7         sys._framework ''         status item drawn
#   uv 3.13.15        sys._framework ''         status item drawn
#
# The interpreter version is not the variable; the build is.


MIN_AFFECTED_MACOS = 26


def _macos_major(mac_ver: str | None = None) -> int | None:
    """Major version of the running macOS, or None if it cannot be read."""
    raw = platform.mac_ver()[0] if mac_ver is None else mac_ver
    head = raw.split(".")[0]
    return int(head) if head.isdigit() else None


def framework_build_warning(
    framework=None, install_method=None, mac_ver: str | None = None
) -> str | None:
    """Text to show when this interpreter cannot draw a status item.

    Returns None wherever the menu bar is known to work. Both halves of the
    condition matter: the evidence is a framework build *on macOS 26*, and
    framework builds draw fine on earlier releases — gating on the build alone
    would nag every Homebrew user on macOS 14 or 15, on every launch and in
    the service log on every restart.

    Nothing here can fix the incompatibility. The point is that it fails
    silently, with a healthy process and empty logs, so it is worth one line.
    """
    fw = getattr(sys, "_framework", "") if framework is None else framework
    if not fw:
        return None

    major = _macos_major(mac_ver)
    if major is None or major < MIN_AFFECTED_MACOS:
        return None

    if install_method is None:
        from claude_swap.update_check import _detect_install_method

        install_method = _detect_install_method()

    if install_method == "uv":
        remedy = (
            "  uv tool install --managed-python --force 'claude-swap[menubar]'"
        )
    elif install_method == "pipx":
        remedy = (
            "  Reinstall against a non-framework interpreter, e.g. one from "
            "`uv python install 3.13`:\n"
            "  pipx install --force --python <that python> 'claude-swap[menubar]'"
        )
    else:
        remedy = (
            "  Reinstall against a non-framework interpreter "
            "(uv-managed ones are; Homebrew and python.org are not)."
        )

    return (
        "This is a framework build of Python, which on macOS 26 has been "
        "observed not to draw the menu bar icon: the process runs and logs "
        "nothing, but no status item appears.\n" + remedy
    )


def run(switcher) -> int:
    """Entry point for ``cswap --menubar``. Blocks until the user quits."""
    try:
        import rumps  # lazy: optional dependency, imported only when launching
        import AppKit  # ships with rumps (pyobjc-framework-Cocoa), never fails alone
    except ImportError as e:
        # This module is import-safe without rumps by design, so the CLI's
        # guard around ``from claude_swap.menubar import run`` can never see a
        # missing extra — the failure lands here at call time. Raise the
        # error type the CLI already renders cleanly instead of a traceback.
        raise ClaudeSwitchError(
            "Menu bar mode requires 'rumps'. "
            "Install with: pip install 'claude-swap[menubar]'"
        ) from e

    from claude_swap import app_bundle

    # Hop into the wrapper .app before anything AppKit-side is set up, so the
    # status item's owner has a bundle identifier that menu bar managers can
    # key on. Returns only when staying in this interpreter (already bundled,
    # opted out, framework build, or the bundle could not be built).
    app_bundle.maybe_reexec(switcher.backup_dir)
    if not app_bundle.in_bundle():
        ensure_notification_identity()
    try:
        # Pid and build of this worker, so a later `cswap menubar` or
        # `cswap upgrade` can tell an instance of an old build from the
        # installed one. Never worth failing the start over.
        launch_agent.write_worker_stamp(switcher.backup_dir)
    except OSError:
        switcher._logger.debug("could not write the menu bar worker stamp", exc_info=True)
    _warn = framework_build_warning()
    if _warn:
        # stderr, not stdout: launchd sends stdout to the .log file where it
        # would sit in a block buffer for the life of the process, and the
        # install output points the user at the .err file anyway. stderr stays
        # line-buffered even when redirected, so it lands immediately.
        warning(_warn, file=sys.stderr)

    # rumps never sets an activation policy, so under a framework Python the
    # process launches as a regular app and parks a "Python" icon in the Dock
    # for as long as the menu bar runs. Accessory keeps the status item and
    # dialog windows but stays out of the Dock and the Cmd-Tab switcher.
    AppKit.NSApplication.sharedApplication().setActivationPolicy_(
        AppKit.NSApplicationActivationPolicyAccessory
    )

    create_app(switcher).run()
    return 0


def plain_text_entry(prompt) -> None:
    """Keep a rumps prompt's field to what the user types.

    Its field editor comes with text replacement, spelling correction and
    completion on, and inline prediction at the system default; any of them
    can put characters into a name that the user did not type (an owner's
    "Personal" arrived with an invisible character). All are turned off
    before the prompt runs. Anything else (a stand-in in tests, a rumps
    without these internals, a nil field editor) is left as it is.
    """
    import AppKit

    try:
        field = prompt._textfield
        window = prompt._alert.window()
    except AttributeError:
        return
    editor = window.fieldEditor_forObject_(True, field) if window is not None else None
    if field is None or editor is None:
        return  # nothing to adjust; the prompt still opens
    for setter in (
        "setAutomaticTextReplacementEnabled_",
        "setAutomaticSpellingCorrectionEnabled_",
        "setAutomaticTextCompletionEnabled_",
        "setAutomaticQuoteSubstitutionEnabled_",
        "setAutomaticDashSubstitutionEnabled_",
        "setAutomaticDataDetectionEnabled_",
        "setAutomaticLinkDetectionEnabled_",
        "setContinuousSpellCheckingEnabled_",
    ):
        getattr(editor, setter)(False)
    if editor.respondsToSelector_("setInlinePredictionType:"):
        editor.setInlinePredictionType_(getattr(AppKit, "NSTextInputTraitTypeNo", 1))
    if field.respondsToSelector_("setAutomaticTextCompletionEnabled:"):
        field.setAutomaticTextCompletionEnabled_(False)


def create_app(switcher, codex_monitor=None, launch_agents_dir=None):
    """Build the menu bar app for ``switcher`` without starting its event loop.

    ``run`` starts it; tests drive the returned app directly (rebuilds, the
    sync tick, panel activation) with a fake switcher. ``codex_monitor``
    replaces the Codex monitor (``default_codex_monitor``), and
    ``launch_agents_dir`` the folder an external rotation daemon's plist is
    looked for in (``default_launch_agents_dir``), for tests.
    """
    import rumps

    from claude_swap.autoswitch import AutoSwitchEngine
    from claude_swap.settings import load_settings, set_setting
    from claude_swap.snapshot_source import SnapshotSource

    settings_path = switcher.backup_dir / "menubar_settings.json"
    log_path = switcher.backup_dir / "claude-swap.log"
    agents_dir = launch_agents_dir if launch_agents_dir is not None else default_launch_agents_dir()

    class MenuBarApp(rumps.App):
        def __init__(self):
            super().__init__(ICON, quit_button=None)
            self.switcher = switcher
            self.settings = MenuBarSettings.load(settings_path)
            # The supported paced read path: per refresh it fetches only the
            # active account plus (at most once per freshness window) one stale
            # alternate, so an open menu costs O(1) requests per window instead
            # of a full pass per tick — which kept every token at its per-account
            # rate-limit edge. Reused across refreshes to hold its pacing state.
            self._snapshot_source = SnapshotSource(switcher)
            self._snapshot_log = SnapshotLog(switcher._logger)
            self.snapshot = dict(EMPTY_SNAPSHOT)
            self._dirty = False
            self._snapshot_at = 0.0
            self._refreshing = False
            self._config_path = switcher._get_claude_config_path()
            self._config_mtime = 0.0
            self._config_email: str | None = None  # the account the config last named
            self._last_usage_log: dict = {}  # account num -> last-logged ((5h, 7d), UR tag) key
            # Auto-switch engine (the same one `cswap auto` runs), hosted in a
            # background thread while enabled.
            self._engine = None
            # An external daemon rotates accounts while its plist is installed
            # (``external_rotation_active``): the engine stays off and Settings
            # names the daemon. Read again on every rebuild.
            self._external_rotation = False
            # Why the engine is not running although auto-switch is enabled:
            # a failed start or a thread that died. Shown in the health row.
            self._engine_failure: str | None = None
            self._engine_events: list = []
            self._event_lock = threading.Lock()
            self._engine_errors_surfaced: dict[str, float] = {}
            self._health_item = None
            self._health_attention = False
            self._dashboard = DashboardLauncher(switcher._logger, switcher.backup_dir)
            self._relogin = TerminalLauncher(switcher._logger, RELOGIN_JOB, self._open_relogin)
            self._relogin_warned: set = set()  # (helper, reason) pairs the log already has
            # Runs a helper out of sight; the sync tick takes the end of a run.
            # It alone knows which account is being signed in (``running``).
            self._relogin_background = BackgroundRelogin(switcher._logger, look=self._relogin_look)
            # The accounts whose last background sign-in did not finish
            # (``_relogin_account``): the next click runs the helper in a
            # Terminal window. In memory only.
            self._relogin_marks: set = set()
            # Native menu support (usage panels, deferred rebuilds). The
            # target and the delegate live as long as the app; rebuilds
            # never replace them.
            self._menu_open = False
            self._rebuild_pending = False  # a rebuild waiting for the menu to close
            self._bars_broken = False  # a panel failed to draw: text rows this session
            self._account_target = None
            # Store changes that take the account lock (renames, pause and
            # resume) run off the main thread, one at a time in the order asked
            # (a FIFO of ("rename" | "toggle", args) drained by a single
            # worker); outcomes queue for the tick.
            self._rename_queue: list = []
            self._rename_worker_running = False
            self._rename_outcomes: list = []
            self._renames_in_flight = 0
            self._toggles_in_flight = 0  # pause or resume jobs not yet answered
            # Set by Quit: a rename still waiting for the account lock gives up.
            self._renames_abandoned = False
            # Guards "compare generation, then publish" in the refresh worker
            # against "apply rename, bump generation" on the main thread.
            self._snapshot_lock = threading.Lock()
            # Bumped by a local change to the store (a rename, a pause or
            # resume); a refresh started under an older generation must not
            # overwrite it.
            self._snapshot_gen = 0
            self._refresh_again = False  # a refresh asked for while one ran
            self._fresh_again = False  # ... and it must re-measure (Refresh now)
            # Refresh now keeps the menu open: set from the press until its
            # reading has been shown, while the row says "Refreshing…".
            self._press_pending = False
            self._refresh_row = None  # the Refresh now row's view in the current menu
            self._shown_rows: list = []  # (number, item) of the current menu's account rows
            # Codex runs on its own worker (see codex_usage), never in the
            # snapshot worker above. Its reads publish a state; the app only
            # marks the menu dirty when that state changed.
            self._codex = (
                codex_monitor if codex_monitor is not None
                else default_codex_monitor(switcher.backup_dir, switcher._logger)
            )
            self._codex.enabled = self.settings.show_codex  # off: no read runs at all
            self._codex_seen = self._codex.state  # the state last reported (worker thread)
            self._last_codex_log = None  # codex_usage_log_key of the last line logged
            self._setup_native_menu()
            self.rebuild_menu()
            # Background display refresh on the user's interval, plus a fast
            # UI-sync tick that applies snapshots + engine events on the main thread.
            self.refresh_timer = rumps.Timer(self.on_refresh_tick, self.settings.refresh_interval)
            self.refresh_timer.start()
            self.sync_timer = rumps.Timer(self.on_sync_tick, 1)
            self.sync_timer.start()
            self.refresh_async()  # first display fetch
            if self.settings.show_codex:
                self._request_codex()  # first Codex read: the rollouts, and the launch at start
            if self.settings.auto_switch_enabled:
                self._start_engine()

        # ---- display refresh plumbing ----------------------------------------
        def refresh_async(self, full=False, *, fresh=False):
            if self._refreshing:
                return  # in-flight guard: one worker at a time (SnapshotSource
                        # pacing state is only touched by this single worker)
            self._refreshing = True
            try:
                threading.Thread(
                    target=self._worker, args=(full,),
                    kwargs={"generation": self._snapshot_gen, "fresh": fresh}, daemon=True,
                ).start()
            except BaseException:
                self._refreshing = False  # no worker started; do not block the next read
                raise

        def _request_refresh(self):
            """Refresh now, or right after the refresh already running.

            One read pays for a read already owed: with nothing running, the
            read started here takes the owed one's place and keeps its
            re-measure (a Refresh now pressed while another read ran), so a
            change never adds a second read and never downgrades a fresh one.
            """
            if self._refreshing:
                self._refresh_again = True  # an owed re-measure stays owed
                return
            fresh = False
            if self._refresh_again:
                self._refresh_again = False
                fresh, self._fresh_again = self._fresh_again, False
            self._start_owed_read(fresh)

        def _start_owed_read(self, fresh):
            """Start a read that is owed, already taken off the owed flags.

            When no thread can start (the process is out of threads), the
            read stays owed, with its re-measure, and the next sync tick
            tries again: nothing in flight blocks it (``refresh_async``
            clears its own flag) and nothing owed is lost. Returns whether
            the read started.
            """
            try:
                self.refresh_async(full=fresh, fresh=fresh)
                return True
            except Exception:
                self.switcher._logger.debug("could not start a refresh; it stays owed", exc_info=True)
                self._refresh_again = True
                self._fresh_again = self._fresh_again or fresh
                return False

        def _worker(self, full, *, generation=0, fresh=False):
            # Lock-free handoff: worker only rebinds plain attributes (atomic in
            # CPython); the main-thread sync tick reads them. While the engine
            # runs it already paces all fetching, so routine display ticks read
            # store-only; Refresh now (``fresh``) re-measures all the same, as
            # ``cswap list --fresh`` may while ``cswap auto`` runs.
            log = self._snapshot_log
            try:
                started = log.clock()
                try:
                    snap, store_only = _take_worker_snapshot(
                        self._snapshot_source,
                        full=full,
                        has_engine=self._engine is not None,
                        fresh=fresh,
                    )
                except Exception as exc:
                    # Keep the last good snapshot rather than blanking the menu,
                    # and say so in the log (rate-limited, never the message).
                    log.took(log.clock() - started)
                    log.failed(exc)
                    return
                log.took(log.clock() - started)
                log.succeeded()
                self._log_usage(snap)
                with self._snapshot_lock:  # one step: nothing lands between check and publish
                    if generation != self._snapshot_gen:
                        # Read before a local change (a rename, a pause or
                        # resume) landed: showing it would undo that change.
                        # Drop it and read again.
                        self._refresh_again = True
                        return
                    self.snapshot = snap
                    self._snapshot_at = time.time()
                    self._dirty = True  # picked up by on_sync_tick on the main thread
                if store_only:
                    self._snapshot_source.refresh_plans()
            finally:
                self._refreshing = False
                if self._press_pending:
                    # The sync tick cannot run while the menu is open; this
                    # reaches the main thread at once either way.
                    self._report_refresh()

        def _report_refresh(self):
            """Hand the end of a reading to the main thread (``_refresh_finished``)."""
            try:
                from claude_swap import menubar_panel_view as pv

                pv.call_on_main(self._refresh_finished)
            except Exception:
                # The sync tick finishes the press once the menu has closed.
                self.switcher._logger.debug("could not report a refresh to the main thread", exc_info=True)

        def on_refresh_pressed(self):
            """Refresh now: re-measure every account; the open menu redraws in place.

            Runs on the main thread, during menu tracking when the row was
            pressed, so it only marks the row and starts (or queues) the
            reading. The reading's end comes back in ``_refresh_finished``.
            """
            if self._press_pending:
                return  # the row already says Refreshing…
            self._press_pending = True
            self._show_refreshing(True)
            if self.settings.show_codex:
                # Its own worker; the launch budget decides whether this one
                # may start the app-server (at most once per half hour).
                self._request_codex(manual=True)
            if self._refreshing:
                # One worker at a time: the reading asked for runs as soon as
                # the one in flight reports back.
                self._refresh_again = True
                self._fresh_again = True
            else:
                self.refresh_async(full=True, fresh=True)

        def _refresh_finished(self):
            """A reading ended while a press waited (main thread, also during tracking).

            The open menu takes the current snapshot in place when its rows
            still fit; otherwise it is rebuilt after it closes, as always. A
            reading still owed to the press (it came while another ran, or a
            rename dropped one) starts now, whether or not the repaint
            worked: while the menu tracks, nothing else would start it. The
            row stays Refreshing… until that reading answers, and ends as
            Refresh now only once no reading is owed, so it never stays
            Refreshing… however the reading ended. Idempotent: the hop and
            the sync tick may both call it.
            """
            if not self._press_pending or self._refreshing:
                return  # nothing waits, or the reading in flight reports back itself
            try:
                if self._menu_open and not self.apply_snapshot_in_place(self.snapshot):
                    self._rebuild_pending = True  # rows changed: rebuild after the close
            except Exception:
                self.switcher._logger.debug("Refresh now could not repaint in place", exc_info=True)
                self._rebuild_pending = True  # today's way: rebuild after the close
            if self._refresh_again:
                self._refresh_again = False
                fresh, self._fresh_again = self._fresh_again, False
                # Nothing was reading (checked above), so this starts one.
                # Whether it did is known here, not from _refreshing later:
                # a quick reading may already have finished by then.
                try:
                    self.refresh_async(full=fresh, fresh=fresh)
                except Exception:
                    self.switcher._logger.debug("Refresh now could not start its reading", exc_info=True)
                    self._refreshing = False  # no worker started; do not block the next one
                else:
                    return  # it reports back in turn; the row stays Refreshing…
            self._press_pending = False
            self._show_refreshing(False)

        def _show_refreshing(self, busy):
            row = self._refresh_row
            if row is None:
                return
            try:
                row.set_busy(busy)
            except Exception:
                self.switcher._logger.debug("could not update the Refresh now row", exc_info=True)

        def apply_snapshot_in_place(self, snap) -> bool:
            """Redraw the open menu from ``snap`` without rebuilding it; False when a rebuild is owed.

            A rebuild swaps every row under the pointer, so it waits for the
            menu to close (``rebuild_menu``). The account rows and the Codex
            row are matched apart: a part whose rows still stand for the same
            accounts (or the same block) at the same heights takes the new
            reading where it is, each panel view its new model or each text
            row its new title; a part that changed (an account added, the
            Codex block gaining a window or going away) keeps its drawing
            until the rebuild, and False says one is owed. Every panel drawn
            shares one layout, so the columns still line up. The menu bar
            title follows the account rows. ``snapshot`` and ``_dirty`` are
            left as they are, so the rebuild after the menu closes draws this
            same snapshot, submenus included.
            """
            from claude_swap import menubar_panel_view as pv
            from claude_swap.menubar_panel import CODEX_KEY, fits_in_place

            codex = self._codex_shown()  # read once, as the snapshot is
            rows = self._shown_rows
            views = [item._menuitem.view() for _num, item in rows]
            holds = snap.get("holds")
            applied = {}  # part (is_codex) -> whether it took the new reading

            def part(pairs, is_codex):
                return [pair for pair in pairs if (pair[0] == CODEX_KEY) == is_codex]

            if views and all(isinstance(view, pv.CswapUsagePanelView) for view in views):
                keyed = self._panels_for(snap, codex, time.time())
                probe = pv.PanelLayout([panel for _key, panel in keyed])  # heights need only the fonts
                shown = [(num, view) for (num, _item), view in zip(rows, views)]
                drawn = []  # (view, panel): the new model where its part fits, else its own
                for is_codex in (False, True):
                    part_views = [view for _num, view in part(shown, is_codex)]
                    part_panels = [panel for _k, panel in part(keyed, is_codex)]
                    applied[is_codex] = fits_in_place(
                        [(view.panel.num, view.frame().size.height) for view in part_views],
                        [(panel.num, probe.height(panel)) for panel in part_panels],
                    )
                    if applied[is_codex]:
                        drawn.extend(zip(part_views, part_panels))
                    else:
                        drawn.extend((view, view.panel) for view in part_views)
                layout = pv.PanelLayout([panel for _view, panel in drawn])
                for view, panel in drawn:
                    pv.update_panel_view(view, panel, layout)
                if applied[False]:
                    # The native item's tooltip is the remedy of the row it
                    # draws: it follows the new reading with the panel.
                    for (_num, item), entry in zip(part(rows, False), snap["accounts"]):
                        _set_tooltip(item, row_tooltip(entry[3]))
            elif all(view is None for view in views):
                sources = [(entry[0], entry) for entry in snap["accounts"]]
                if codex is not None:
                    sources.append((CODEX_KEY, codex))
                for is_codex in (False, True):
                    part_rows, part_sources = part(rows, is_codex), part(sources, is_codex)
                    applied[is_codex] = fits_in_place(
                        [(num, None) for num, _item in part_rows], [(key, None) for key, _s in part_sources]
                    )
                    if not applied[is_codex]:
                        continue
                    for (_num, item), (key, source) in zip(part_rows, part_sources):
                        if key == CODEX_KEY:
                            self._label_codex_row(item, source)
                        else:
                            self._label_text_row(item, source, holds)
            else:
                return False
            if applied[False]:
                self._set_title(snap, codex)
            return applied[False] and applied[True]

        def _log_usage(self, snap):
            """Log each account's session/weekly limits when they change.

            Runs on every refresh (background thread; the logger is thread-safe)
            but de-dupes per account on the (5h, 7d) percentages so an idle
            machine doesn't churn the rotating log with identical lines.
            """
            now = time.time()
            for num, email, _is_active, _display, last_good, _alias, _disabled, _fetched_at, *_extra in snap["accounts"]:
                pcts = _usage_log_key(last_good)
                key = (pcts, limit_resets_text(last_good, now))  # a used reset is logged too
                if pcts == (None, None) or self._last_usage_log.get(num) == key:
                    continue
                line = format_usage_log(email, last_good, now=now)
                if line:
                    self.switcher._logger.info(line)
                    self._last_usage_log[num] = key

        def on_refresh_tick(self, _timer):
            self.refresh_async()
            if self.settings.show_codex:
                self._request_codex()

        # ---- Codex -----------------------------------------------------------
        def _request_codex(self, manual=False):
            """Start (or queue) a Codex read on its own worker. Never raises."""
            try:
                self._codex.request(manual=manual, on_done=self._on_codex_done)
            except Exception:
                self.switcher._logger.debug("could not start a Codex read", exc_info=True)

        def _on_codex_done(self, state):
            """A Codex read ended (the Codex worker thread): log it, and redraw on a change.

            Only plain attributes are written here; the sync tick rebuilds.
            While the menu is open the sync tick cannot run, so the change
            is also carried to the main thread (``_codex_repaint``), as the
            end of a reading is in ``_report_refresh``.
            """
            self._log_codex_usage(state)
            if state != self._codex_seen:
                self._codex_seen = state
                self._dirty = True
                if self._menu_open:
                    try:
                        from claude_swap import menubar_panel_view as pv

                        pv.call_on_main(self._codex_repaint)
                    except Exception:
                        # The rebuild after the close still shows it.
                        self.switcher._logger.debug("could not report a Codex read to the main thread", exc_info=True)

        def _codex_repaint(self):
            """A Codex reading came in while the menu was open (main thread): show it in place."""
            if not self._menu_open:
                return  # closed meanwhile: the sync tick rebuilds (_dirty)
            try:
                if not self.apply_snapshot_in_place(self.snapshot):
                    self._rebuild_pending = True
            except Exception:
                self.switcher._logger.debug("Codex could not repaint in place", exc_info=True)
                self._rebuild_pending = True

        def _log_codex_usage(self, state):
            now = time.time()
            key = codex_usage_log_key(state, now)
            if key is None or key == self._last_codex_log:
                return
            line = format_codex_usage_log(state, now)
            if line:
                self.switcher._logger.info(line)
                self._last_codex_log = key

        def _codex_shown(self):
            """The Codex state to draw, read once per draw; None when the block is hidden."""
            if not self.settings.show_codex:
                return None
            state = self._codex.state
            return state if state.present else None

        def _codex_alias(self):
            return codex_alias_name(self.settings.codex_alias)

        def _codex_panel(self, codex, now):
            from claude_swap.menubar_panel import build_codex_panel

            return build_codex_panel(
                codex, now, alias=self._codex_alias(), names_only=self.settings.show_names_only
            )

        def _panels_for(self, snap, codex, now):
            """``(key, panel)`` for every row the menu shows, in order: the accounts, then Codex."""
            from claude_swap.menubar_panel import CODEX_KEY, build_account_panel

            names_only = self.settings.show_names_only
            holds = snap.get("holds")
            dead_logins = snap.get("dead_logins")
            keyed = [
                (
                    entry[0],
                    build_account_panel(
                        entry, now, names_only=names_only, holds=holds, dead_logins=dead_logins
                    ),
                )
                for entry in snap["accounts"]
            ]
            if codex is not None:
                keyed.append((CODEX_KEY, self._codex_panel(codex, now)))
            return keyed

        def _label_codex_row(self, item, codex):
            """The Codex text row: its title, no checkmark, and the spoken label."""
            from claude_swap.menubar_panel import accessibility_label

            panel = self._codex_panel(codex, time.time())
            item.title = panel.text_label
            item.state = 0
            item._menuitem.setAccessibilityTitle_(accessibility_label(panel))

        def on_sync_tick(self, _timer):
            # Every tick, rebuild or not: an engine must stop promptly when a
            # rotation daemon is installed, even while a redraw is deferred or
            # reads are failing. (rumps timers pause while the menu is being
            # tracked; the engine's own gate holds it back until this runs.)
            self._follow_external_rotation()  # a flip marks the menu dirty
            if self._dirty or (self._rebuild_pending and not self._menu_open):
                self._dirty = False
                self.rebuild_menu()  # defers again by itself while the menu is open
            self._detect_active_change()
            self._drain_engine_events()
            self._drain_rename_outcomes()
            self._drain_relogin_end()  # after the renames: its notice names the account
            if self._refresh_again and not self._refreshing:
                self._refresh_again = False
                fresh, self._fresh_again = self._fresh_again, False
                self._start_owed_read(fresh)
            elif self._press_pending and not self._refreshing:
                self._refresh_finished()  # its hop has not landed yet, or never will
            for launcher in (self._dashboard, self._relogin):
                while (error := launcher.take_error()) is not None:
                    notify("claude-swap", launcher.job.open_failed, error)
            self._refresh_health_row()

        def _health(self, *, snap=None):
            """The health row's ``(label, attention)``, dated from ``snap``
            (the rebuild's one read of the snapshot), else the current one.

            ``(None, False)`` while an external daemon rotates accounts: the
            in-process engine is meant to be off then, so there is no row to
            draw, no warning mark and nothing to restart.
            """
            if self._external_rotation:
                return None, False
            return health_label(
                auto_enabled=self.settings.auto_switch_enabled,
                engine_running=self._engine is not None,
                usage_age=active_usage_age(self.snapshot if snap is None else snap),
                refresh_interval=self.settings.refresh_interval,
            )

        def _refresh_health_row(self):
            """Keep the first row current between rebuilds.

            Rebuilds follow successful refreshes; a refresh that keeps failing
            never triggers one, so the row would say "read 2m ago" for hours,
            which is the very state it exists to show. Text changes go in
            place; a change of state (attention on or off) rebuilds, since the
            row's action and the title change with it.
            """
            if self._health_item is None:
                return
            label, attention = self._health()
            if label is None or attention != self._health_attention:
                self.rebuild_menu()
            elif label != self._health_item.title:
                self._health_item.title = label

        def _detect_active_change(self):
            # Reflect account switches from any source (menu, CLI, auto engine)
            # within ~1s. A switch rewrites the account ~/.claude.json names,
            # and reading that is cheap -- no Keychain or usage API -- so we can
            # do it on every tick. We gate the read on the file's mtime (a cheap
            # stat) so a large config isn't parsed each second, and only kick a
            # refresh when the named email actually changed (Claude Code rewrites
            # this file often for unrelated reasons). The refresh then reads
            # which account is active from the login. The name is compared
            # with the last name seen, not with the active account: the two
            # can differ for as long as another host's relabel stands, and
            # every rewrite of the file would start a refresh.
            if self._refreshing:
                return  # a worker is already in-flight; it refreshes the marker
            try:
                mtime = self._config_path.stat().st_mtime
            except OSError:
                return
            if mtime == self._config_mtime:
                return
            self._config_mtime = mtime
            current = self.switcher._get_current_account()
            email = current[0] if current else None
            if email and email != self._config_email:
                self._config_email = email
                self.refresh_async()

        # ---- auto-switch engine ----------------------------------------------
        def _start_engine(self):
            """Run the core AutoSwitchEngine (live) in a background thread.

            Never while an external daemon rotates accounts: two switchers
            with different thresholds would fight over the active account.
            """
            if self._engine is not None:
                return
            # Decided on the read that records the mode, or a plist gone again
            # by a second read would leave the engine refused with the mode
            # recorded off, and nothing would ever bring it back. This call is
            # the start, so leaving the mode starts nothing more here.
            if self._follow_external_rotation(start_on_leave=False):
                return
            try:
                engine = AutoSwitchEngine(
                    self.switcher,
                    load_settings(self.switcher.backup_dir),
                    self._on_engine_event,
                    dry_run=False,
                    may_act=self._engine_gate(),
                )
            except Exception as e:  # never let a bad start crash the menu bar
                self.switcher._logger.warning("auto-switch engine failed to start: %s", e)
                notify("claude-swap", "Auto-switch failed to start", str(e))
                self._engine_failure = str(e)
                self._dirty = True  # the health row picks it up on the next tick
                return
            if self._follow_external_rotation(start_on_leave=False):
                # Installed while the engine was built (settings and policy
                # reads block); from here on the engine's own gate covers it.
                engine.stop()
                return
            self._engine = engine
            self._engine_failure = None
            threading.Thread(target=self._run_engine, args=(engine,), daemon=True).start()

        def _run_engine(self, engine):
            # Engine thread. Whatever ends the loop, tell the main thread which
            # engine ended; it decides whether that is still the hosted one.
            error = None
            try:
                engine.run_loop()
            except Exception as e:
                error = f"{type(e).__name__}: {e}"
                self.switcher._logger.debug("auto-switch engine crashed", exc_info=True)
            finally:
                self._on_engine_event(EngineStoppedEvent(engine, error))

        def _stop_engine(self):
            if self._engine is not None:
                self._engine.stop()
                self._engine = None
            self._engine_failure = None

        def _engine_gate(self):
            """The engine's ``may_act``: open unless the rotation daemon is installed.

            It runs on the engine thread, so it holds only the label string
            (fixed for the app's life) and the folder, and costs one stat.
            With no usable label the mode can never turn on, and the engine
            gets no gate at all: it runs exactly as it always has.
            """
            label = self.settings.external_rotation_label
            if not rotation_label_usable(label):
                return None
            return lambda: not external_rotation_active(label, agents_dir)

        def _follow_external_rotation(self, *, start_on_leave: bool = True) -> bool:
            """Read the mode once, record it, act on it, and return it.

            The app's only read of the mode (the engine thread's gate reads
            on its own, and only ever holds the engine back). Every decision
            that stops or refuses the engine on the mode is made on the
            value returned here, never on a second read. The daemon
            appearing stops a running engine; it going starts the engine
            again when "Auto-switch accounts" is on, unless the caller is
            ``_start_engine`` itself (``start_on_leave=False``), which keeps
            the two from starting each other. ``auto_switch_enabled`` is
            never rewritten. A change marks the menu dirty so Settings is
            redrawn.
            """
            was = self._external_rotation
            self._external_rotation = external_rotation_active(
                self.settings.external_rotation_label, agents_dir
            )
            if was != self._external_rotation:
                self._dirty = True
            if self._external_rotation:
                self._stop_engine()
            elif was and start_on_leave and self.settings.auto_switch_enabled:
                self._start_engine()
            return self._external_rotation

        def _restart_engine(self):
            """Apply changed core settings by restarting the running engine."""
            if self._engine is not None:
                self._stop_engine()
                self._start_engine()

        def _on_engine_event(self, event):
            # Runs on the engine thread; must not raise. Queue for the main
            # thread, which surfaces notifications and reacts on the sync tick.
            with self._event_lock:
                self._engine_events.append(event)

        def _drain_engine_events(self):
            with self._event_lock:
                events, self._engine_events = self._engine_events, []
            for ev in events:
                if ev.kind == "switch" and not getattr(ev, "dry_run", False):
                    notify("claude-swap", "Auto-switched account", ev.human())
                    self.refresh_async()  # reflect the switch promptly
                elif ev.kind == "account-quarantined":
                    notify("claude-swap", "Account quarantined", ev.human())
                elif ev.kind == "all-exhausted":
                    notify("claude-swap", "All accounts exhausted", ev.human())
                elif ev.kind == "config-warning":
                    # e.g. an autoswitch.model name no account reports — the
                    # engine emits it once per run; dropping it would leave a
                    # menu-bar user with a silently inert filter.
                    notify("claude-swap", "Configuration warning", ev.human())
                elif ev.kind == "error":
                    # A failed tick. The engine retries by itself, so dropping
                    # this hid a switch that could never succeed; say it once
                    # per distinct message, then stay quiet for a while.
                    if should_surface_engine_error(
                        ev, self._engine_errors_surfaced, time.monotonic()
                    ):
                        self.switcher._logger.warning("auto-switch %s", ev.human())
                        notify("claude-swap", "Auto-switch error", ev.human())
                elif ev.kind == "engine-stopped":
                    # The thread behind the hosted engine ended without us
                    # stopping it. Before this the reference stayed set: the
                    # display kept reading store-only for an engine that no
                    # longer fetched, and the menu kept looking enabled.
                    if engine_exit_applies(self._engine, ev.engine):
                        self._engine = None
                        self._engine_failure = ev.human()
                        self.switcher._logger.warning(
                            "auto-switch stopped (%s); the menu bar keeps showing "
                            "usage but will not switch until it is restarted",
                            self._engine_failure,
                        )
                        notify(
                            "claude-swap",
                            "Auto-switch stopped",
                            f"{self._engine_failure}. Open the menu to restart it.",
                        )
                        self.rebuild_menu()
                        self.refresh_async()  # display fetching resumes on its own

        def _threshold(self) -> int:
            """Current auto-switch threshold from core settings (for the menu)."""
            try:
                return int(load_settings(self.switcher.backup_dir).threshold)
            except Exception:
                return 0

        # ---- menu construction -----------------------------------------------
        def rebuild_menu(self):
            if self._menu_open:
                # Rebuilding purges the rumps callbacks of the items on
                # screen and swaps rows under the pointer; wait for close.
                self._rebuild_pending = True
                return
            self._rebuild_pending = False
            self._follow_external_rotation()
            # Read once: a worker refresh can replace self.snapshot at any
            # moment, and every part of this menu must describe one snapshot.
            snap = self.snapshot
            codex = self._codex_shown()  # likewise read once
            health, attention = self._health(snap=snap)
            self._health_attention = attention
            self._set_title(snap, codex)
            # Stop a rumps memory leak: rumps registers each menu item's callback
            # in the process-global NSApp._ns_to_py_and_callback, but Menu.clear()
            # never removes them, so rebuilding the whole menu on every refresh
            # leaks every item forever (~1GB after days on a busy machine). Purge
            # this menu's entries before we tear it down. We walk the *native*
            # NSMenu tree (itemArray, recursing into submenus) rather than the
            # rumps Python dict: that dict is keyed by title and silently drops
            # same-title items, which would leave leaked entries behind.
            # Guard the private rumps attribute: if a future rumps release renames
            # it, degrade to "leaks again" rather than crashing on every rebuild.
            _reg = getattr(rumps.rumps.NSApp, "_ns_to_py_and_callback", None)
            if _reg is not None:
                purge_menu_callbacks(_reg, self.menu._menu)
            self.menu.clear()
            account_items = self._account_items(snap, codex)
            refresh_item = rumps.MenuItem("Refresh now", callback=self.on_refresh_now)
            self._attach_refresh_row(refresh_item)

            health_item = None
            if health is not None:  # no row under external rotation
                health_item = rumps.MenuItem(
                    health, callback=self.on_restart_engine if attention else None
                )
                if attention and self._engine_failure:
                    _set_tooltip(health_item, self._engine_failure)
            self._health_item = health_item

            self.menu = [
                *([health_item, None] if health_item is not None else []),
                *account_items,
                None,
                rumps.MenuItem("Open dashboard…", callback=self.on_open_dashboard),
                None,
                rumps.MenuItem("Rotate to next", callback=self._switch(None)),
                rumps.MenuItem("Switch to best", callback=self._switch("best")),
                rumps.MenuItem("Next available", callback=self._switch("next-available")),
                None,
                self._add_menu(rumps),
                self._disable_menu(rumps, snap=snap),
                self._rename_menu(rumps, snap, codex),
                self._relogin_menu(rumps, snap=snap),
                self._remove_menu(rumps, snap=snap),
                rumps.MenuItem("Refresh current credentials", callback=self.on_refresh_creds),
                self._history_menu(rumps),
                None,
                # Refresh now, the frequent action, is kept off Quit.
                refresh_item,
                self._settings_menu(rumps),
                rumps.MenuItem("Quit", callback=self.on_quit),
            ]

        def _set_title(self, snap, codex=None):
            # The warning mark follows the health row as the last rebuild
            # drew it; an in-place redraw keeps it.
            self.title = format_title(
                snap["active_email"],
                snap["active_usage"],
                self.settings,
                alias=snap.get("active_alias"),
                codex=codex,
                codex_alias=self._codex_alias(),
                attention=self._health_attention,
            )

        def _attach_refresh_row(self, item):
            """Draw Refresh now as a row whose press keeps the menu open.

            If the row cannot be made, the native item stays: it closes the
            menu, as it always did, and still re-measures.
            """
            self._refresh_row = None
            if self._account_target is None:
                return
            try:
                from claude_swap import menubar_panel_view as pv

                view = pv.make_refresh_row_view(target=self._account_target, busy=self._press_pending)
                item._menuitem.setView_(view)
            except Exception:
                self.switcher._logger.debug("Refresh now row unavailable; native item", exc_info=True)
                return
            self._refresh_row = view

        def _label_text_row(self, item, entry, holds=None):
            """An account text row's title, checkmark and accessible name.

            ``holds`` is the snapshot's read of the rotation guard's marker.
            A row ends with the re-login note while its login is due, and a
            sentinel's full note (state and remedy) is the row's tooltip.
            """
            num, email, is_active, display, _last_good, alias, disabled, fetched_at, *extra = entry
            login_expires_at = extra[0] if len(extra) > 0 else None
            quarantined = bool(extra[1]) if len(extra) > 1 else False
            now = time.time()  # one clock: the two labels' countdowns agree
            item.title = format_account_label(
                num, email, display, now, alias=alias, disabled=disabled,
                fetched_at=fetched_at, names_only=self.settings.show_names_only, holds=holds,
                login_expires_at=login_expires_at, quarantined=quarantined,
            )
            item.state = 1 if is_active else 0
            # The accessible name (AXTitle, what VoiceOver reads) is always the
            # full row: with names only the visible row hides an alias's email.
            item._menuitem.setAccessibilityTitle_(format_account_label(
                num, email, display, now, alias=alias, disabled=disabled, fetched_at=fetched_at,
                holds=holds, login_expires_at=login_expires_at, quarantined=quarantined,
            ))
            # The row shows the state; the remedy is a hover away. A row
            # labelled again in place drops a remedy its new reading lacks.
            _set_tooltip(item, row_tooltip(display))

        def _account_items(self, snap, codex=None):
            """One row per account, then the Codex block when shown: text rows,
            drawn as usage panels when enabled. The Codex row is not a switch
            (no callback)."""
            from claude_swap.menubar_panel import CODEX_KEY

            rows = []  # (account number or CODEX_KEY, item)
            holds = snap.get("holds")
            for entry in snap["accounts"]:
                num = entry[0]
                item = rumps.MenuItem(str(num), callback=self._make_switch_to(num))
                self._label_text_row(item, entry, holds)
                rows.append((num, item))
            head = [] if rows else [rumps.MenuItem("No managed accounts", callback=None)]
            if codex is not None:
                item = rumps.MenuItem(CODEX_NAME, callback=None)
                self._label_codex_row(item, codex)
                rows.append((CODEX_KEY, item))
            self._shown_rows = rows
            if not rows:
                return head
            if (
                self.settings.show_usage_bars
                and not self._bars_broken
                and self._account_target is not None
            ):
                self._attach_usage_bars(rows, snap, codex)
            return head + [item for _num, item in rows]

        def _attach_usage_bars(self, rows, snap, codex=None):
            """Draw every row (accounts, then Codex) as a usage panel, or leave them all as text.

            Panels are paired with rows by account number (the Codex row by
            its key). Any failure here (building, attaching, installing the
            delegate) is rolled back by ``attach_usage_panels`` to the exact
            text rows.
            """
            try:
                from claude_swap import menubar_panel_view as pv

                panels = dict(self._panels_for(snap, codex, time.time()))
                pv.attach_usage_panels(
                    [(item, panels[num]) for num, item in rows],
                    target=self._account_target,
                    on_draw_failure=self._panel_draw_failed,
                    after_attach=self._install_menu_delegate,
                )
            except Exception:
                self.switcher._logger.debug("usage bars unavailable; showing text rows", exc_info=True)

        def _setup_native_menu(self):
            try:
                from claude_swap import menubar_panel_view as pv

                self._account_target = pv.make_account_target(
                    self._activate_account,
                    is_open=lambda: self._menu_open,
                    menu=self.menu._menu,
                    on_refresh=self.on_refresh_pressed,
                )
                self._install_menu_delegate()
            except Exception:
                self.switcher._logger.debug("native menu support unavailable", exc_info=True)

        def _install_menu_delegate(self):
            from claude_swap import menubar_panel_view as pv

            pv.install_menu_delegate(
                self.menu._menu, on_open=self._menu_will_open, on_close=self._menu_did_close
            )

        def _menu_will_open(self):
            self._menu_open = True

        def _menu_did_close(self):
            self._menu_open = False  # a pending rebuild runs on the next sync tick

        def _activate_account(self, num):
            """Switch for a usage panel, checked against the snapshot current now.

            The panel was drawn from an earlier snapshot; the account may have
            been removed since, in which case nothing is switched.
            """
            if not any(str(entry[0]) == num for entry in self.snapshot["accounts"]):
                self.switcher._logger.info(
                    "Menu bar: account %s is no longer listed; not switching", num
                )
                return
            self._make_switch_to(num)(None)

        def _panel_draw_failed(self):
            # Called from inside a panel's drawRect_ error handler.
            if not self._bars_broken:
                self._bars_broken = True
                self.switcher._logger.warning(
                    "Menu bar usage bars failed to draw; showing text rows", exc_info=True
                )
            self._rebuild_pending = True

        def _add_menu(self, rumps):
            menu = rumps.MenuItem("Add account")
            menu.add(rumps.MenuItem(
                "Sign in to another account…", callback=self.on_add_signin
            ))
            menu.add(rumps.MenuItem("From current login", callback=self.on_add_login))
            if hasattr(self.switcher, "add_account_from_token"):
                menu.add(rumps.MenuItem("From setup-token…", callback=self.on_add_token))
            return menu

        def _remove_menu(self, rumps, *, snap):
            menu = rumps.MenuItem("Remove account")
            accounts = snap["accounts"]
            if not accounts:
                menu.add(rumps.MenuItem("No managed accounts", callback=None))
            for num, email, _is_active, _display, _last_good, alias, _disabled, _fetched_at, *_extra in accounts:
                label = f"{num}  {alias}  ({email})" if alias else f"{num}  {email}"
                menu.add(rumps.MenuItem(label, callback=self._make_remove(num)))
            return menu

        def _disable_menu(self, rumps, *, snap):
            # cswap's disable flag, named for what the owner does with it: a
            # pause is theirs, unlike a hold of the rotation guard.
            menu = rumps.MenuItem("Pause / resume account")
            accounts = snap["accounts"]
            if not accounts:
                menu.add(rumps.MenuItem("No managed accounts", callback=None))
            for num, email, _is_active, _display, _last_good, alias, disabled, _fetched_at, *_extra in accounts:
                name = f"{alias}  ({email})" if alias else email
                item = rumps.MenuItem(
                    f"{num}  {name}", callback=self._make_toggle_disabled(num, disabled)
                )
                # A check-mark reads as "out of rotation" (paused, or held by
                # the rotation guard): the active row's glyph, not "selected".
                item.state = 1 if disabled else 0
                menu.add(item)
            return menu

        def _rename_menu(self, rumps, snap, codex=None):
            menu = rumps.MenuItem("Rename account")
            accounts = snap["accounts"]
            if not accounts:
                menu.add(rumps.MenuItem("No managed accounts", callback=None))
            saving = bool(self._renames_in_flight)
            for num, email, _is_active, _display, _last_good, alias, _disabled, _fetched_at, *_extra in accounts:
                # Always the full identity here: the email says which account.
                title = f"{num}  {account_identity(email, alias)}"
                if saving:
                    # One rename at a time: the next prompt opens once this saved.
                    menu.add(rumps.MenuItem(f"{title} (saving…)", callback=None))
                    continue
                menu.add(rumps.MenuItem(
                    title,
                    callback=self._make_rename(num, email, alias, snap.get("orgs", {}).get(num)),
                ))
            if codex is not None:
                # Last, while the block is shown. Its name is the menu bar's
                # own setting, not the account store's: no lock, no worker.
                menu.add(rumps.MenuItem(
                    account_identity(CODEX_NAME, self._codex_alias()), callback=self._make_codex_rename()
                ))
            return menu

        def _relogin_menu(self, rumps, *, snap):
            """One row for each account that can be signed in again (``relogin_rows``).

            While one is being signed in, every row is off and a last row,
            after a divider of its own, ends the sign-in; it is off too once
            it was clicked. It is there with no account to show as well.
            """
            menu = rumps.MenuItem("Re-login account")
            running = self._relogin_background.running  # read once, for the rows and the last row alike
            state = {} if running is None else {"signing_in": running}
            rows = relogin_rows(snap, names_only=self.settings.show_names_only, now=time.time(), **state)
            if not rows:
                menu.add(rumps.MenuItem("No account to sign in", callback=None))
            failure = None
            try:
                from claude_swap import menubar_panel_view as pv

                titles = pv.relogin_titles(rows)
            except Exception as e:
                failure = _failure_name(e)  # its name alone, here and for one row: a message could quote the account
            if failure is not None:
                self.switcher._logger.debug("Re-login rows have no right column (%s); plain titles", failure)
                titles = [None] * len(rows)
            for row, title in zip(rows, titles):
                if row.divider_before:
                    menu.add(None)
                menu.add(self._relogin_item(rumps, row, title))
            if running is not None:
                menu.add(None)
                stopping = self._relogin_background.stopping  # clicked already: greyed until the end
                stop = None if stopping else self._make_stop_relogin(running)
                menu.add(rumps.MenuItem(RELOGIN_STOP, callback=stop))
            return menu

        def _relogin_item(self, rumps, row, title):
            """The menu item of one Re-login row; ``title`` None: its plain title.

            The old menu is gone by now, so what AppKit refuses here costs
            this row its columns or its spoken text and nothing else. A row
            that is off has no click, and the system greys such an item.
            """
            def plain():
                return rumps.MenuItem(
                    f"{row.account}  {row.time}".rstrip(),
                    callback=None if row.off else self._make_relogin(row),
                )

            def refused(step):
                """The name of the error ``step`` ended in; None when it went well."""
                try:
                    step()
                except Exception as e:
                    return _failure_name(e)
                return None

            logger = self.switcher._logger
            item = plain()
            if title is not None and (failure := refused(lambda: item._menuitem.setAttributedTitle_(title))):
                logger.debug("Re-login row %s has no right column (%s); plain title", row.num, failure)
                # AppKit holds on to a title it refused and fails on it again
                # as it lays the menu out; None brings the plain title back.
                if failure := refused(lambda: item._menuitem.setAttributedTitle_(None)):
                    logger.debug("Re-login row %s is made again (%s)", row.num, failure)
                    # Never in a menu, so no purge would find it there.
                    registry = getattr(rumps.rumps.NSApp, "_ns_to_py_and_callback", {})
                    registry.pop(item._menuitem, None)
                    item = plain()
            if failure := refused(lambda: item._menuitem.setAccessibilityTitle_(row.spoken)):
                logger.debug("Re-login row %s has no spoken text of its own (%s)", row.num, failure)
            return item

        def _make_codex_rename(self):
            def cb(_sender):
                # An accessory app is not frontmost; bring it forward or the
                # prompt can render blank (as with "From setup-token…").
                import AppKit
                AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
                prompt = rumps.Window(
                    title="Rename Codex",
                    message="Name for the Codex block. Leave empty to use Codex.",
                    default_text=self._codex_alias() or "",
                    ok="Rename", cancel="Cancel", dimensions=(320, 24),
                )
                plain_text_entry(prompt)
                response = prompt.run()
                if response.clicked != 1:
                    return
                self._rename_codex(response.text)
            return cb

        def _rename_codex(self, text):
            """Name the Codex block by the account alias rule; empty is "Codex" again."""
            name = clean_alias_text(text)
            if name:
                if any(ch.isspace() for ch in name):
                    rumps.alert(title="claude-swap", message=CODEX_RENAME_SPACES)
                    return
                try:
                    name = normalize_alias(name)
                except ValueError as e:
                    rumps.alert(title="claude-swap", message=str(e))
                    return
            self.settings.codex_alias = name
            self._save_and_rebuild()

        def _history_menu(self, rumps):
            menu = rumps.MenuItem("Switch history")
            try:
                text = log_path.read_text(encoding="utf-8")
            except OSError:
                text = ""
            entries = parse_switch_history(text)
            if entries:
                for line in entries:
                    menu.add(rumps.MenuItem(line, callback=None))
            else:
                menu.add(rumps.MenuItem("No switches logged yet", callback=None))
            menu.add(None)
            menu.add(rumps.MenuItem("Open full log…", callback=self.on_open_log))
            return menu

        def _settings_menu(self, rumps):
            menu = rumps.MenuItem("Settings")
            name_item = rumps.MenuItem("Show account name in menu bar", callback=self.on_toggle_name)
            name_item.state = 1 if self.settings.show_account_name else 0
            menu.add(name_item)

            title_pct = rumps.MenuItem("Title percentage")
            tp_labels = {"off": "None", "5h": "Session (5h)",
                         "7d": "Weekly (7d)", "both": "Both (5h · 7d)"}
            for mode in TITLE_PCT_CHOICES:
                ch = rumps.MenuItem(tp_labels[mode], callback=self._make_title_pct(mode))
                ch.state = 1 if self.settings.title_pct == mode else 0
                title_pct.add(ch)
            menu.add(title_pct)

            scoped_item = rumps.MenuItem(
                "Show model limits in title", callback=self.on_toggle_scoped
            )
            scoped_item.state = 1 if self.settings.title_scoped else 0
            menu.add(scoped_item)

            bars_item = rumps.MenuItem("Show usage bars", callback=self.on_toggle_usage_bars)
            bars_item.state = 1 if self.settings.show_usage_bars else 0
            menu.add(bars_item)

            names_item = rumps.MenuItem("Show names only", callback=self.on_toggle_names_only)
            names_item.state = 1 if self.settings.show_names_only else 0
            menu.add(names_item)

            codex_item = rumps.MenuItem("Show Codex", callback=self.on_toggle_codex)
            codex_item.state = 1 if self.settings.show_codex else 0
            menu.add(codex_item)

            codex_title_item = rumps.MenuItem("Codex in title", callback=self.on_toggle_title_codex)
            codex_title_item.state = 1 if self.settings.title_codex else 0
            menu.add(codex_title_item)

            interval = rumps.MenuItem("Refresh interval")
            labels = {30: "30 seconds", 60: "60 seconds", 300: "5 minutes"}
            for secs in REFRESH_CHOICES:
                choice = rumps.MenuItem(labels[secs], callback=self._make_interval(secs))
                choice.state = 1 if self.settings.refresh_interval == secs else 0
                interval.add(choice)
            menu.add(interval)

            if self._external_rotation:
                # The daemon does the switching; a toggle or a threshold here
                # would describe nothing that runs. A statement, not a control,
                # in their place; the rest of Settings stays.
                menu.add(rumps.MenuItem(
                    external_rotation_text(self.settings.external_rotation_summary), callback=None
                ))
            else:
                auto_item = rumps.MenuItem("Auto-switch accounts", callback=self.on_toggle_autoswitch)
                auto_item.state = 1 if self.settings.auto_switch_enabled else 0
                menu.add(auto_item)

                threshold_menu = rumps.MenuItem("Auto-switch threshold")
                current = self._threshold()
                for pct in AUTO_THRESHOLD_CHOICES:
                    ch = rumps.MenuItem(f"{pct}%", callback=self._make_threshold(pct))
                    ch.state = 1 if current == pct else 0
                    threshold_menu.add(ch)
                menu.add(threshold_menu)

            menu.add(None)
            # Checked = the plist sits in ~/Library/LaunchAgents, where launchd
            # scans at login. The state is read from disk on every rebuild so a
            # change made from the CLI shows up here too.
            login_item = rumps.MenuItem("Start at login", callback=self.on_toggle_login)
            login_item.state = 1 if launch_agent.start_at_login_enabled() else 0
            menu.add(login_item)

            return menu

        # ---- callbacks --------------------------------------------------------
        def _save_and_rebuild(self):
            self.settings.save(settings_path)
            self.rebuild_menu()

        def _guard(self, fn):
            """Run a switcher action, surfacing ClaudeSwitchError via an alert."""
            try:
                fn()
                return True
            except ClaudeSwitchError as e:
                rumps.alert(title="claude-swap", message=str(e))
                return False

        def _notify_switched(self):
            notify(
                "claude-swap",
                "Account switched",
                "Switch takes effect within ~30s — restart Claude Code to apply immediately.",
            )

        def _make_switch_to(self, num):
            def cb(_sender):
                if self._guard(lambda: self.switcher.switch_to(str(num))):
                    self._notify_switched()
                    self.refresh_async()
            return cb

        def _switch(self, strategy):
            def cb(_sender):
                if self._guard(lambda: self.switcher.switch(strategy=strategy)):
                    self._notify_switched()
                    self.refresh_async()
            return cb

        def _make_remove(self, num):
            def cb(_sender):
                desktop_note = self.switcher.desktop_removal_note(str(num))
                if rumps.alert(
                    title="Remove account",
                    message=f"Remove account {num}?"
                    + (f"\n\n{desktop_note}" if desktop_note else ""),
                    ok="Remove",
                    cancel="Cancel",
                ) == 1:  # 1 == OK
                    if self._guard(lambda: self.switcher.remove_account(str(num), assume_yes=True)):
                        self.refresh_async()
            return cb

        def _make_toggle_disabled(self, num, disabled):
            # `disabled` is this row's current state; selecting it flips it.
            target = not disabled
            def cb(_sender):
                self._set_disabled(num, target)
            return cb

        def _set_disabled(self, num, disabled):
            """Queue a pause (``disabled=True``) or resume of slot ``num``.

            The store call holds the account lock, which a switch, a rename
            or the rotate daemon may hold for seconds, so it runs on the
            rename worker, in order with any rename, and the menu stays free.
            The tick reports the outcome (``_drain_rename_outcomes``): a
            refresh on success, the store's message in an alert on failure.
            """
            self._queue_store_job("toggle", (str(num), disabled))

        def _queue_store_job(self, kind, job):
            """Queue a ``"rename"`` or ``"toggle"`` job for the store worker,
            starting the worker when none runs.

            When no thread can start (the process is out of threads), the job
            is taken back under the same lock, nothing is left counted as in
            flight or the worker as running (or later jobs would wait forever
            and Quit with them), and one failure outcome goes through the
            usual drain, so the user sees one alert.
            """
            with self._event_lock:
                self._rename_queue.append((kind, job))
                if kind == "toggle":
                    self._toggles_in_flight += 1
                else:
                    self._renames_in_flight += 1
                start = not self._rename_worker_running
                if start:
                    self._rename_worker_running = True
            if not start:
                return
            try:
                threading.Thread(target=self._rename_loop, daemon=True).start()
            except Exception as e:
                self.switcher._logger.warning("could not start the store worker", exc_info=True)
                reason = str(e) or type(e).__name__
                with self._event_lock:
                    # No worker ran since the queue was last empty, so this
                    # job is the only one queued.
                    self._rename_queue.remove((kind, job))
                    self._rename_worker_running = False
                    if kind == "toggle":
                        self._toggles_in_flight -= 1
                        failure = ("toggle_failed", f"Could not pause or resume the account: {reason}")
                    else:
                        self._renames_in_flight -= 1
                        failure = ("failed", reason)  # shown as "Could not rename: ..."
                    self._rename_outcomes.append(failure)

        def on_add_signin(self, _sender):
            import subprocess
            try:
                script = write_login_command(
                    self.switcher.backup_dir, launch_agent.resolve_program()
                )
                subprocess.run(["open", str(script)], check=True)
            except (OSError, subprocess.CalledProcessError) as e:
                rumps.alert(
                    title="claude-swap",
                    message=f"Couldn't open a terminal for the sign-in ({e}). "
                            "Run `cswap login` in a terminal instead.",
                )

        def on_add_login(self, _sender):
            if self._guard(self.switcher.add_account):
                self.refresh_async()

        def on_add_token(self, _sender):
            # A menu-bar (accessory) app isn't the active app, so a modal
            # rumps.Window can render black/blank until we bring the app
            # forward. Activate before showing the input dialogs.
            import AppKit
            AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
            email_win = rumps.Window(
                title="Add account from setup-token",
                message="Email for this token:",
                ok="Next", cancel="Cancel", dimensions=(320, 24),
            )
            email_resp = email_win.run()
            if email_resp.clicked != 1 or not email_resp.text.strip():
                return
            token_win = rumps.Window(
                title="Add account from setup-token",
                message="Setup token (sk-ant-oat01-…):",
                ok="Add", cancel="Cancel", dimensions=(320, 24),
            )
            token_resp = token_win.run()
            if token_resp.clicked != 1 or not token_resp.text.strip():
                return
            if self._guard(lambda: self.switcher.add_account_from_token(
                token=token_resp.text.strip(), email=email_resp.text.strip(), slot=None,
            )):
                self.refresh_async()

        def on_open_log(self, _sender):
            import subprocess
            # Reveal the log in Finder (-R); if it doesn't exist yet, open the dir.
            target = log_path if log_path.exists() else log_path.parent
            subprocess.run(["open", "-R", str(target)], check=False)

        def on_open_dashboard(self, _sender):
            # Opens on a worker thread; a failure surfaces via on_sync_tick.
            self._dashboard.start()

        def _make_relogin(self, row):
            def cb(_sender):
                # Runs on a worker thread; a failure surfaces via on_sync_tick.
                self._relogin.start(row)
            return cb

        def _make_stop_relogin(self, row):
            """The click that ends the background sign-in of ``row``, the run the menu
            was drawn for, and no later one; its worker ends it, and the tick tells the end."""
            def cb(_sender):
                self._relogin_background.stop(row)
                self._dirty = True  # greys the row on the next tick
            return cb

        def _open_relogin(self, row):
            """Start the re-login of the account ``row`` showed (the launcher's worker thread).

            The row is as old as the last rebuild, so the store is asked again
            who holds the slot: nothing starts for an account that left it. A
            rename follows its account to another slot; this does not, as the
            command names the slot and the person chose the row by its number.
            Which program runs is asked of the store as well, for the same
            reason: a login is blanked just when a sign-in ends. The login
            itself checks who signed in; this menu writes nothing.

            ``relogin_route`` says where it runs. One click is worked on at a
            time (the launcher's flag), and every run starts here, so none
            starts between the look at ``running`` and the start.
            """
            num = row.num
            moved = f"Account {num} was removed or moved since the menu was drawn. Nothing was started."
            if not self._relogin_held(row):
                return False, moved
            running = self._relogin_background.running is not None
            program, cmd = (None, []) if running else self._relogin_program(num)
            before = None

            def read_before():
                nonlocal before
                try:
                    found = self._relogin_look(row)
                    before = found.expires_at
                    return ReloginRead.DONE if found.held else ReloginRead.NOT_HELD
                except Exception as e:
                    failure = _failure_name(e)  # its name alone: a message could quote what was read
                self.switcher._logger.debug(
                    "When the sign-in of account %s ends could not be read: %s", num, failure
                )
                return ReloginRead.FAILED

            account = self._relogin_account(row)
            route = relogin_route(
                running=running, program=program, marked=account in self._relogin_marks, read_before=read_before
            )
            if route is ReloginRoute.DROPPED:
                return True, "a sign-in is running"
            if route is ReloginRoute.REFUSED:
                return False, moved
            if route is ReloginRoute.HELPER_IN_BACKGROUND:
                # A row of the run's own: ``stop`` goes by the object, and two
                # clicks made on one drawn row bring the same one.
                self._relogin_background.start(replace(row), cmd, before)
                self._dirty = True  # after the start: a rebuild before it would show no sign-in
                return True, "started in the background"
            ok, message = open_relogin_from_here(num, cmd, self.switcher.backup_dir)
            if ok and route is ReloginRoute.HELPER_IN_TERMINAL:
                self._relogin_marks.discard(account)
            return ok, message

        def _drain_relogin_end(self):
            """Take the end of a background sign-in, once: the mark, a new
            reading, the rows again, and one notice (the main thread).

            The mark comes before the run is given free. A click that was on
            its way asks for the run and then for the mark, on a thread of its
            own: it is dropped, or it finds the mark as it is to be.
            """
            done = self._relogin_background.ended
            if done is None:
                return
            row, end = done.row, done.end
            self._dirty = True  # the next tick draws rows that can be clicked
            if end.result is ReloginResult.DID_NOT_FINISH:
                self._relogin_marks.add(self._relogin_account(row))
            elif end.result is ReloginResult.SIGNED_IN_AGAIN:
                self._relogin_marks.discard(self._relogin_account(row))
            self._relogin_background.take()
            if end.result is ReloginResult.SIGNED_IN_AGAIN:
                # Another program wrote the login. The views' cache does not
                # know of it, and a refresh already in flight may have read
                # the old one: the bump drops its reading, as after a pause.
                self.switcher.drop_login_cache()
                with self._snapshot_lock:
                    self._snapshot_gen += 1
                self._request_refresh()
            notify("claude-swap", *relogin_notice(
                end, row, self.snapshot, names_only=self.settings.show_names_only, now=time.time()
            ))

        def _relogin_held(self, row):
            """Whether the account of ``row`` still holds its slot, as the store has it now."""
            roster = (self.switcher._get_sequence_data() or {}).get("accounts") or {}
            return self.switcher._holds_identity(roster.get(row.num) or {}, row.email, row.org)

        def _relogin_look(self, row):
            """The same and when its sign-in ends, from one look (``LoginExpiry``)."""
            return self.switcher.read_login_expires_at(row.num, row.email, row.org)

        @staticmethod
        def _relogin_account(row):
            """What a mark is kept by: the account, whichever slot it is in."""
            return row.email, row.org or ""

        def _relogin_program(self, num):
            """The program that renews account ``num`` and its command (``relogin_choice``)."""
            helper = self.settings.relogin_helper
            program, cmd, problem = relogin_choice(
                num, helper, live_signed_out=self._live_signed_out(num) if helper else None
            )
            if problem and (helper, problem) not in self._relogin_warned:
                self._relogin_warned.add((helper, problem))
                self.switcher._logger.warning(
                    "relogin_helper %r is not used (%s); running cswap login instead", helper, problem
                )
            return program, cmd

        def _live_signed_out(self, num):
            """Whether account ``num`` is the one in use and signed out, as the
            store has it now; None when that cannot be told."""
            try:
                return self.switcher.live_login_signed_out(num)
            except Exception as e:
                failure = _failure_name(e)  # its name alone: a message could quote what was read
            self.switcher._logger.debug("The live login of account %s could not be read: %s", num, failure)
            return None

        def on_refresh_creds(self, _sender):
            if self.switcher._get_current_account() is None:
                rumps.alert(title="claude-swap",
                            message="No active Claude Code login detected. Log in first.")
                return
            try:
                self.switcher.add_account(slot=None)
            except CredentialReadError:
                # The Keychain did not answer (locked, or `security` timed out).
                # A launchd agent reads the Keychain like any other process of
                # the user's session, so relaunching from a Terminal is not a
                # fix; an earlier version of this alert claimed it was.
                rumps.alert(
                    title="claude-swap",
                    message="Couldn't read the active credential: the Keychain didn't "
                            "answer (locked, or the security call timed out). Unlock it "
                            "or try again in a moment; `cswap add` in a Terminal shows "
                            "the full error.",
                )
                return
            except ClaudeSwitchError as e:
                rumps.alert(title="claude-swap", message=str(e))
                return
            self.refresh_async()

        def on_refresh_now(self, _sender):
            # The native item, shown only when the row view could not be made.
            self.on_refresh_pressed()

        def on_quit(self, _sender):
            # A rename still saving would be lost silently with the process.
            # So would a pause or resume.
            deadline = time.monotonic() + 3.0
            while (self._renames_in_flight or self._toggles_in_flight) and time.monotonic() < deadline:
                time.sleep(0.05)
            if self._renames_in_flight:
                # One still waiting for the account lock gives up now; one
                # already in the store finishes on the store's terms (its lock
                # wait is bounded). Either way the worker answers, so the
                # alert below says what happened, never what might.
                self._renames_abandoned = True
            # A pause or resume finishes on the store's terms too: its lock
            # wait is bounded, and a refusal is shown below.
            while self._renames_in_flight or self._toggles_in_flight:
                time.sleep(0.05)
            # Outcomes the sync tick has not shown yet (a rejected name) are
            # shown now; after quit nothing would.
            self._drain_rename_outcomes(quitting=True)
            # A Codex read in flight runs a child in its own session, which
            # would outlive the app: end it (bounded) before going. If the
            # monitor's worker did not stop in time, its child's group is
            # killed from here, so nothing is left running either way.
            try:
                if not self._codex.close(timeout=2.0):
                    self._codex.kill_child()
                    self.switcher._logger.debug("Codex monitor did not stop in time; its child was killed")
            except Exception:
                self.switcher._logger.debug("could not close the Codex monitor", exc_info=True)
            # A background sign-in is left alone, neither waited for nor
            # ended: its helper goes on in a session of its own, and the
            # store has the result. No notice tells it.
            self._stop_engine()
            rumps.quit_application()

        def on_toggle_name(self, _sender):
            self.settings.show_account_name = not self.settings.show_account_name
            self._save_and_rebuild()

        def _make_rename(self, num, email, alias, org=None):
            def cb(_sender):
                if self._renames_in_flight:
                    return  # a rename is still saving: one at a time
                # An accessory app is not frontmost; bring it forward or the
                # prompt can render blank (as with "From setup-token…").
                import AppKit
                AppKit.NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
                prompt = rumps.Window(
                    title="Rename account",
                    message=f"Name for account {num} ({email}). Leave empty to remove the name.",
                    default_text=alias or "",
                    ok="Rename", cancel="Cancel", dimensions=(320, 24),
                )
                plain_text_entry(prompt)
                response = prompt.run()
                if response.clicked != 1:
                    return
                self._rename_account(num, email, response.text, org)
            return cb

        def _rename_account(self, num, email, text, org=None):
            """Queue a rename of the account shown as ``(email, org)`` in slot ``num``.

            The store call runs on a worker thread: it waits on the account
            lock, which the rotate daemon or the auto-switch engine may hold
            for seconds, and the menu must not freeze meanwhile. Renames run
            one at a time in the order asked, so the last one asked is the
            one that sticks. The pin makes a swap in between rename that
            account, not whatever now sits in slot ``num``. Outcomes are
            handled on the sync tick (``_drain_rename_outcomes``).
            """
            self._dirty = True  # show the Rename submenu as saving
            self._queue_store_job("rename", (num, email, clean_alias_text(text), org))

        def _rename_loop(self):
            while True:
                with self._event_lock:
                    if not self._rename_queue:
                        self._rename_worker_running = False
                        return
                    kind, job = self._rename_queue.pop(0)
                # Every way out of a job (the lock wait, the store, anything
                # unexpected) publishes exactly one outcome and ends the job,
                # or the menu stays "saving" and Quit waits for it forever.
                failed = "toggle_failed" if kind == "toggle" else "failed"
                outcome = (failed, f"the {'change' if kind == 'toggle' else 'rename'} stopped unexpectedly")
                try:
                    outcome = self._run_toggle(*job) if kind == "toggle" else self._run_rename(*job)
                except BaseException as e:
                    self.switcher._logger.warning("%s failed", kind, exc_info=True)
                    outcome = (failed, str(e) or type(e).__name__)
                finally:
                    with self._event_lock:
                        self._rename_outcomes.append(outcome)
                        if kind == "toggle":
                            self._toggles_in_flight -= 1
                        else:
                            self._renames_in_flight -= 1

        def _run_toggle(self, num, disabled):
            """Pause or resume one slot; ``("toggled",)`` or ``("toggle_failed", message)``.

            The store waits on the account lock itself, bounded by the lock's
            own timeout; a refusal keeps its message (a held lock reads
            "Failed to acquire lock - another instance may be running").
            """
            try:
                self.switcher.set_account_disabled(num, disabled)
                return ("toggled",)
            except ClaudeSwitchError as e:
                return ("toggle_failed", str(e))
            except Exception as e:  # never lose the outcome
                self.switcher._logger.warning("pause or resume failed", exc_info=True)
                return ("toggle_failed", str(e) or type(e).__name__)

        def _wait_for_the_account_lock(self):
            """``"free"``, ``"abandoned"`` (Quit gave up on it) or ``"busy"``.

            The store call below takes the account lock and cannot be
            interrupted while it waits, so the wait happens here, where Quit
            can end it: renames abandoned by Quit never reach the store.
            """
            path = getattr(self.switcher, "lock_file", None)
            deadline = time.monotonic() + 10.0  # the store's own lock timeout
            while not self._renames_abandoned:
                if path is None:
                    return "free"
                probe = FileLock(path)
                if probe.acquire(timeout=0):
                    probe.release()
                    return "abandoned" if self._renames_abandoned else "free"
                if time.monotonic() > deadline:
                    return "busy"
                time.sleep(0.05)
            return "abandoned"

        def _run_rename(self, num, email, name, org):
            if any(ch.isspace() for ch in name):
                # The store would refuse it too, in CLI terms; say why here.
                return (
                    "rejected",
                    "Names cannot contain spaces (they are used on the command line); use - or _",
                )
            state = self._wait_for_the_account_lock()
            if state != "free":
                return (state,)
            try:
                if name:
                    slot, alias = self.switcher.set_alias(
                        str(num), name, expected_email=email, expected_org=org
                    )
                else:
                    slot = self.switcher.unset_alias(
                        str(num), expected_email=email, expected_org=org
                    )
                    alias = None
                return ("ok", str(slot), email, org, alias)
            except AccountNotFoundError:
                return ("gone",)
            except LockError:
                return ("busy",)
            except ClaudeSwitchError as e:
                return ("rejected", str(e))
            except Exception as e:  # never lose the outcome
                self.switcher._logger.warning("rename failed", exc_info=True)
                return ("rejected", str(e) or type(e).__name__)

        def _drain_rename_outcomes(self, quitting=False):
            with self._event_lock:
                outcomes, self._rename_outcomes = self._rename_outcomes, []
                idle = not self._renames_in_flight
            renamed = [o for o in outcomes if o[0] not in ("toggled", "toggle_failed")]
            if renamed and idle:
                self._dirty = True  # re-enable the Rename submenu
            not_saved = False
            toggled = renamed_ok = False
            for outcome in outcomes:
                kind = outcome[0]
                if kind == "toggled":
                    toggled = True
                elif kind == "toggle_failed":
                    rumps.alert(title="claude-swap", message=outcome[1])
                elif kind == "ok":
                    self._apply_rename(*outcome[1:])
                    renamed_ok = True
                elif kind == "gone":
                    rumps.alert(title="claude-swap", message="Account changed, rename cancelled")
                elif kind in ("busy", "abandoned"):
                    not_saved = True
                elif kind == "failed":
                    rumps.alert(title="claude-swap", message=f"Could not rename: {outcome[1]}")
                else:
                    rumps.alert(title="claude-swap", message=outcome[1])
            if not_saved and quitting:
                # An alert is seen before the process ends; a notification that
                # falls back to the library would not outlive it.
                rumps.alert(
                    title="claude-swap",
                    message="Rename not saved: another cswap process was busy",
                )
            elif not_saved:
                notify(
                    "claude-swap", "Could not rename", "Another cswap process is busy, try again"
                )
            if toggled:
                # A refresh already in flight read the roster before this
                # change: the bump drops its reading. (A rename bumps as it
                # is applied, in one step with the change it shows.)
                with self._snapshot_lock:
                    self._snapshot_gen += 1
            if (toggled or renamed_ok) and not quitting:
                # One read for the whole batch, after every change in it.
                self._request_refresh()

        def _apply_rename(self, slot, email, org, alias):
            # Show it now, on the row showing the renamed account: the next
            # tick rebuilds from this snapshot. The generation bump makes any
            # refresh already in flight discard its older reading; the drain
            # then asks for one refresh that reads the store back.
            with self._snapshot_lock:  # one step with the refresh's compare-and-publish
                snap = dict(self.snapshot)
                orgs = snap.get("orgs") or {}

                def renamed(entry):
                    # An account is its email and organization together: the
                    # same email can sit in two rows, and after a swap the
                    # store's slot need not be this snapshot's slot for it.
                    if entry[1] != email:
                        return False
                    if org is None:  # a caller that never saw the organization
                        return str(entry[0]) == slot
                    return (orgs.get(str(entry[0])) or "") == (org or "")

                snap["accounts"] = [
                    entry[:5] + (alias,) + entry[6:] if renamed(entry) else entry
                    for entry in snap["accounts"]
                ]
                if any(entry[2] and renamed(entry) for entry in snap["accounts"]):
                    snap["active_alias"] = alias
                self._snapshot_gen += 1
                self.snapshot = snap
            self._dirty = True

        def on_toggle_names_only(self, _sender):
            self.settings.show_names_only = not self.settings.show_names_only
            self._save_and_rebuild()

        def on_toggle_codex(self, _sender):
            self.settings.show_codex = not self.settings.show_codex
            # Off also drops a read already asked for and stops one running
            # short of its launch.
            self._codex.enabled = self.settings.show_codex
            if self.settings.show_codex:
                self._request_codex()  # off stopped every read; catch up now
            self._save_and_rebuild()

        def on_toggle_title_codex(self, _sender):
            self.settings.title_codex = not self.settings.title_codex
            self._save_and_rebuild()

        def on_toggle_scoped(self, _sender):
            self.settings.title_scoped = not self.settings.title_scoped
            self._save_and_rebuild()

        def on_toggle_usage_bars(self, _sender):
            self.settings.show_usage_bars = not self.settings.show_usage_bars
            if self.settings.show_usage_bars:
                self._bars_broken = False  # asked for again: try drawing them again
            self._save_and_rebuild()

        def _make_title_pct(self, mode):
            def cb(_sender):
                self.settings.title_pct = mode
                self._save_and_rebuild()
            return cb

        def _make_interval(self, secs):
            def cb(_sender):
                self.settings.refresh_interval = secs
                # rumps 0.4.0's Timer.interval setter is a no-op while running
                # unless a full interval has elapsed; stop/start forces the new
                # cadence to take effect immediately.
                self.refresh_timer.stop()
                self.refresh_timer.interval = secs
                self.refresh_timer.start()
                self._save_and_rebuild()
            return cb

        def on_toggle_login(self, _sender):
            # Moves the plist between its two homes; launchd is not touched, so
            # the app whose menu was just clicked keeps running either way.
            enabled = not launch_agent.start_at_login_enabled()
            try:
                launch_agent.set_start_at_login(
                    enabled, backup_dir=self.switcher.backup_dir
                )
            except (ClaudeSwitchError, OSError) as e:
                rumps.alert(
                    title="claude-swap", message=f"Couldn't change Start at login: {e}"
                )
                return
            self.rebuild_menu()

        def on_toggle_autoswitch(self, _sender):
            if self._follow_external_rotation():
                # An item left from before the daemon: stopped above, redrawn when it can.
                self.rebuild_menu()
                return
            self.settings.auto_switch_enabled = not self.settings.auto_switch_enabled
            self.settings.save(settings_path)
            if self.settings.auto_switch_enabled:
                self._start_engine()
            else:
                self._stop_engine()
            self.rebuild_menu()

        def on_restart_engine(self, _sender):
            # The health row's click while auto-switch is enabled but not running.
            # Under external rotation there is no row and nothing to restart: a
            # click on a row drawn before the daemon appeared changes nothing
            # (a flip of the mode marks the menu for its redraw).
            if self._follow_external_rotation():
                return
            self._engine_failure = None
            self._start_engine()
            self.rebuild_menu()

        def _make_threshold(self, pct):
            def cb(_sender):
                if self._follow_external_rotation():
                    # The daemon keeps its own threshold: stopped above, redrawn when it can.
                    self.rebuild_menu()
                    return
                try:
                    set_setting(self.switcher.backup_dir, "autoswitch.threshold", str(pct))
                except Exception as e:
                    rumps.alert(title="claude-swap", message=f"Couldn't set threshold: {e}")
                    return
                self._restart_engine()  # apply immediately if running
                self.rebuild_menu()
            return cb

    return MenuBarApp()
