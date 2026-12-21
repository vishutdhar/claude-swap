"""Render the Codex block captures for a check by eye. Not a test.

    .venv/bin/python tests/render_codex_captures.py [OUT_DIR]

Writes the dropdown (four accounts, then the Codex block), the Codex
header states, the accounts' limit-resets (UR) pills and four account
states (a guard hold beside a pause, a confirmed quota rejection, a login
due within a week, a dead login), each in light and dark, to OUT_DIR.
OUT_DIR is
~/Code/cswap-captures/codex-block or a folder inside it, and nothing else:
any other folder, or one that leads out of it through a symlink, is
refused before anything is drawn. A fixed clock and example accounts, so
two runs of one drawing give the same pictures.
"""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

from claude_swap import codex_usage as cu
from claude_swap import menubar
from claude_swap import menubar_panel as mp
from claude_swap.json_output import USAGE_RELOGIN_REQUIRED
from claude_swap.models import AccountSnapshot, AccountsSnapshot
from claude_swap.usage_store import UsageEntry

CAPTURES = Path.home() / "Code" / "cswap-captures" / "codex-block"
NOW = 1_000_000.0
HOUR, DAY = 3600.0, 86400.0
WEEK_MIN = 7 * 24 * 60


def _at(seconds_from_now: float) -> str:
    return dt.datetime.fromtimestamp(NOW + seconds_from_now, dt.timezone.utc).isoformat()


def _window(pct: float, resets_in: float) -> dict:
    return {"pct": pct, "resets_at": _at(resets_in)}


def _account(num, email, alias, usage, active=False, disabled=False, holds=None, login_expires_at=None):
    entry = (num, email, active, usage, usage, alias, disabled, NOW - 120, login_expires_at, False)
    return mp.build_account_panel(entry, NOW, holds=holds)


def accounts():
    return [
        _account("1", "first@example.com", "work",
                 {"five_hour": _window(17.0, 3 * HOUR), "seven_day": _window(42.0, 4 * DAY)}, active=True),
        _account("2", "second@example.com", "spare",
                 {"five_hour": {"pct": 0.0}, "seven_day": _window(100.0, 2 * DAY)}),
        _account("3", "third@example.com", "third",
                 {"five_hour": _window(64.0, 1.5 * HOUR), "seven_day": _window(71.0, 6 * DAY)}),
        _account("4", "fourth@example.com", "fourth", {"five_hour": {"pct": 5.0}}, disabled=True),
    ]


def _grant(left: int, usable: bool = True, paused: bool = False) -> dict:
    """An account's limit-resets entry holding one grant, as the usage store keeps it."""
    return {
        "grants": [{
            "id": "g", "label": "Free limit reset", "left": left, "total": max(left, 1),
            "ends_at": dt.datetime.fromtimestamp(NOW + 28 * DAY, dt.timezone.utc).isoformat(),
            "usable_now": usable, "paused": paused,
        }],
        "eligible": True, "fetched_at": NOW - 600,
    }


def resets_accounts():
    """The dropdown with grants: the active account holds one, account 2
    has used its reset (no pill, as for no grant), account 3 holds one,
    account 4 has none."""
    return [
        _account("1", "first@example.com", "work",
                 {"five_hour": _window(17.0, 3 * HOUR), "seven_day": _window(42.0, 4 * DAY),
                  "limit_resets": _grant(1)}, active=True),
        _account("2", "second@example.com", "spare",
                 {"five_hour": {"pct": 0.0}, "seven_day": _window(100.0, 2 * DAY),
                  "limit_resets": _grant(0, usable=False)}),
        _account("3", "third@example.com", "third",
                 {"five_hour": _window(64.0, 1.5 * HOUR), "seven_day": _window(71.0, 6 * DAY),
                  "limit_resets": _grant(1)}),
        _account("4", "fourth@example.com", "fourth", {"five_hour": {"pct": 5.0}}, disabled=True),
    ]


def resets_states():
    """The pill's states on account headers: ok, used (no pill: nothing
    left is no tag at all), not usable now, a paused grant on a paused
    account, and two digits on the active one."""
    seven = {"seven_day": _window(30.0, 3 * DAY)}
    return [
        _account("1", "one@example.com", "ok", {**seven, "limit_resets": _grant(1)}),
        _account("2", "two@example.com", "used", {**seven, "limit_resets": _grant(0, usable=False)}),
        _account("3", "three@example.com", "later", {**seven, "limit_resets": _grant(1, usable=False)}),
        _account("4", "four@example.com", "paused", {**seven, "limit_resets": _grant(1, usable=False, paused=True)},
                 disabled=True),
        _account("5", "five@example.com", "many", {**seven, "limit_resets": _grant(12)}, active=True),
    ]


def held_and_paused():
    """A slot the rotation guard holds, its release countdown in the header,
    beside a slot its owner paused. Both panels get the same holds, as the
    snapshot passes the marker's read to every row: the entry names slot 2
    and its account, so slot 3 reads "paused"."""
    holds = {"2": ("second@example.com", NOW + 28 * 60, None)}
    return [
        _account("2", "second@example.com", "spare",
                 {"five_hour": _window(100.0, 28 * 60), "seven_day": _window(63.0, 3 * DAY)},
                 disabled=True, holds=holds),
        _account("3", "third@example.com", "third",
                 {"five_hour": _window(12.0, 2 * HOUR), "seven_day": _window(40.0, 5 * DAY)},
                 disabled=True, holds=holds),
    ]


def rejected():
    """A confirmed quota rejection on the account in use: the red
    "rejected (!)" note leads the bars, however low they read."""
    return [
        _account("1", "first@example.com", "work",
                 {"five_hour": _window(5.0, 2 * HOUR), "seven_day": _window(10.0, DAY),
                  "rejected": {"resets_at": _at(HOUR + 5 * 60), "retry_after_s": 3900.0}},
                 active=True),
    ]


def login_due():
    """A login due within a week: the "re-login in 5d 12h" note ends the panel."""
    return [
        _account("4", "fourth@example.com", "fourth",
                 {"five_hour": _window(20.0, 4 * HOUR), "seven_day": _window(35.0, 2 * DAY)},
                 login_expires_at=NOW + 5 * DAY + 12 * HOUR),
    ]


class _NoHolds:
    """The rotation guard's marker with no hold in it, held in memory.

    The adapter's marker read (``menubar.read_hold_marker``) asks the path it
    is given for its bytes and for nothing else. Given this in a path's
    place, it reads an empty marker and no file.
    """

    def read_bytes(self) -> bytes:
        return b""


def login_dead():
    """A dead login, built as the menu builds it: through the snapshot
    adapter, so the note names the slot and ``dead_logins`` is the set the
    adapter derives from the sentinel. The red "re-login needed" row is
    the result. The holds are typed like the rest (none), so the scene
    reads no marker file."""
    raw = AccountsSnapshot(
        active_number=None,
        accounts=(AccountSnapshot(
            number="5", email="fifth@example.com", org_name="", org_uuid="", is_active=False,
            kind="oauth", switchable=True, usage=UsageEntry(sentinel=USAGE_RELOGIN_REQUIRED),
            alias="fifth",
        ),),
        taken_at=NOW,
    )
    snap = menubar._adapt_snapshot(raw, marker_path=_NoHolds())
    return [
        mp.build_account_panel(entry, NOW, holds=snap["holds"], dead_logins=snap["dead_logins"])
        for entry in snap["accounts"]
    ]


def codex(credits=2, alias=None, names_only=False, windows=None, reading=True):
    windows = windows or (cu.CodexWindow("7d", 56.0, WEEK_MIN, NOW + 2 * DAY + 3 * HOUR),)
    read = cu.CodexReading(tuple(windows), "pro", NOW - 9, "rollout") if reading else None
    state = cu.CodexState(True, read, credits, None if credits is None else NOW - 60, None)
    return mp.build_codex_panel(state, NOW, alias=alias, names_only=names_only)


def codex_states():
    """The Codex header: a count, none left (no pill), unknown, then the rest."""
    return [
        codex(2),
        codex(0),
        codex(None),
        codex(1, alias="a-twelve-chr"),
        codex(3, windows=(cu.CodexWindow("7d", 56.0, WEEK_MIN, NOW - 60),)),  # reset passed
        codex(2, reading=False),
        codex(2, windows=(
            cu.CodexWindow("5h", 12.0, 300, NOW + HOUR + 6 * 60),
            cu.CodexWindow("7d", 56.0, WEEK_MIN, NOW + DAY),
        )),
    ]


SCENES = {
    "dropdown": (lambda: accounts() + [codex()], False),
    "codex-states": (codex_states, False),
    "codex-highlighted": (lambda: [codex()], True),
    "codex-alias-names-only": (lambda: accounts()[:1] + [codex(alias="a-twelve-chr", names_only=True)], False),
    "claude-resets": (lambda: resets_accounts() + [codex()], False),
    "claude-resets-states": (resets_states, False),
    "claude-resets-highlighted": (lambda: resets_accounts()[:1], True),
    "claude-held-paused": (held_and_paused, False),
    "claude-rejected": (rejected, False),
    "claude-login-due": (login_due, False),
    "claude-login-dead": (login_dead, False),
}


APPEARANCES = (("darkAqua", "dark"), ("aqua", "light"))


def _inside(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def output_dir(arg: str | None, root: Path) -> Path:
    """The folder to write into, every symlink followed: ``root`` or one inside it.

    Anything else ends the run (SystemExit) before a file is touched.
    ``root`` must already exist, so nothing above it is ever created.
    """
    if not root.is_dir():
        raise SystemExit(f"refusing to write: {root} does not exist")
    home = root.resolve()
    out = (Path(arg).expanduser() if arg else root).resolve()
    if not _inside(out, home):
        raise SystemExit(f"refusing to write outside {root}: {out}")
    return out


def main(argv: list[str]) -> int:
    out = output_dir(argv[1] if len(argv) > 1 else None, CAPTURES)
    home = CAPTURES.resolve()
    jobs = [
        (out / f"{name}-{suffix}.png", panels, highlighted, appearance)
        for name, (panels, highlighted) in SCENES.items()
        for appearance, suffix in APPEARANCES
    ]
    for path, *_rest in jobs:  # a capture file that is a symlink out of the folder
        if not _inside(path.resolve(), home):
            raise SystemExit(f"refusing to write outside {CAPTURES}: {path} leads to {path.resolve()}")
    out.mkdir(parents=True, exist_ok=True)  # resolved inside the folder: only folders below it

    import AppKit

    from claude_swap import menubar_panel_view as pv

    AppKit.NSApplication.sharedApplication()
    for path, panels, highlighted, appearance in jobs:
        pv.render_png(panels(), str(path), appearance, highlighted=highlighted)
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
