"""Render the menu bar captures for a check by eye. Not a test.

    .venv/bin/python tests/render_codex_captures.py [OUT_DIR [SCENE ...]]

Writes the dropdown (four accounts, then the Codex block), the Codex
header states, the accounts' limit-resets (UR) pills, four account
states (a guard hold beside a pause, a confirmed quota rejection, a login
due within a week, a dead login) and the Re-login submenu, as it is and while
an account is being signed in, each in light and dark, to OUT_DIR; with
scenes named (``SCENES``), those alone.
OUT_DIR is
~/Code/cswap-captures/codex-block or a folder inside it, and nothing else:
any other folder, or one that leads out of it through a symlink, is
refused before anything is drawn. A picture that cannot be written ends the
run with an error. A fixed clock and example accounts, so two runs of one
drawing give the same pictures.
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


def relogin_submenu(signing_in=None):
    """The Re-login submenu's rows, by the menu's own row builder: a login
    due within a week, three others, a dead one and one with no time known.
    ``signing_in`` is the row of the account that is being signed in."""
    days_left = {
        "1": ("work", 6 * DAY + 14 * HOUR), "2": ("spare", 20 * DAY + 15 * HOUR),
        "3": ("third", 25 * DAY + 4 * HOUR), "4": ("fourth", 22 * DAY + 10 * HOUR),
        "5": ("fifth", None), "6": ("sixth", None),
    }
    raw = AccountsSnapshot(
        active_number="1",
        accounts=tuple(
            AccountSnapshot(
                number=num, email=f"{alias}@example.com", org_name="", org_uuid="", is_active=num == "1",
                kind="oauth", switchable=True, alias=alias,
                usage=UsageEntry(sentinel=USAGE_RELOGIN_REQUIRED if num == "5" else None),
                login_expires_at=None if left is None else NOW + left,
            )
            for num, (alias, left) in days_left.items()
        ),
        taken_at=NOW,
    )
    return menubar.relogin_rows(
        menubar._adapt_snapshot(raw, marker_path=_NoHolds()), names_only=True, now=NOW, signing_in=signing_in
    )


def relogin_submenu_running():
    """The same rows while the account of the dead login, the first, is being signed in."""
    return relogin_submenu(signing_in=relogin_submenu()[0])


def draw_submenu(rows, path: str, appearance: str, *, command: str | None = None) -> None:
    """Draw Re-login rows as a menu lays them out into a PNG, two pixels to a point.

    The titles are the ones the menu's items carry (``pv.relogin_titles``),
    and AppKit is asked for the size of a menu that holds them, of a row and
    of a separator. ``command`` is the title of a plain item that can be
    clicked, drawn last after a divider. The rest is a stand-in: a real
    menu's material, highlight and shadow cannot be drawn without the running
    app, so this is a look at layout and wording.
    """
    from AppKit import (
        NSAppearance, NSAppearanceNameAqua, NSAppearanceNameDarkAqua, NSAttributedString, NSBezierPath,
        NSBitmapImageRep, NSCalibratedRGBColorSpace, NSColor, NSFont, NSFontAttributeName,
        NSForegroundColorAttributeName, NSGraphicsContext, NSMenu, NSMenuItem,
    )
    from Foundation import NSMakeRect

    from claude_swap import menubar_panel_view as pv

    titles = pv.relogin_titles(rows)
    dividers_before = [row.divider_before for row in rows]
    if command is not None:  # a plain title is drawn in the menu's font
        titles = titles + [NSAttributedString.alloc().initWithString_attributes_(
            command, {NSFontAttributeName: NSFont.menuFontOfSize_(0.0)}
        )]
        dividers_before.append(True)

    def menu_size(items):
        menu = NSMenu.alloc().init()
        for item in items:
            menu.addItem_(item)
        return menu.size()

    def item(title):
        made = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_("", None, "")
        made.setAttributedTitle_(title)
        return made

    row_h = pv.native_item_height()
    one = menu_size([item(titles[0])]).height
    divider_h = menu_size([item(titles[0]), NSMenuItem.separatorItem(), item(titles[0])]).height - one - row_h
    width = menu_size([item(title) for title in titles]).width
    height = one + (len(titles) - 1) * row_h + sum(dividers_before) * divider_h
    side = (width - max(title.size().width for title in titles)) / 2  # the menu's own margin
    around, scale = 20.0, 2

    rep = NSBitmapImageRep.alloc().initWithBitmapDataPlanes_pixelsWide_pixelsHigh_bitsPerSample_samplesPerPixel_hasAlpha_isPlanar_colorSpaceName_bytesPerRow_bitsPerPixel_(
        None, int((width + 2 * around) * scale), int((height + 2 * around) * scale),
        8, 4, True, False, NSCalibratedRGBColorSpace, 0, 0,
    )
    rep.setSize_((width + 2 * around, height + 2 * around))
    previous = NSAppearance.currentDrawingAppearance()
    look = NSAppearanceNameDarkAqua if appearance == "darkAqua" else NSAppearanceNameAqua
    NSAppearance.setCurrentAppearance_(NSAppearance.appearanceNamed_(look))
    NSGraphicsContext.saveGraphicsState()
    try:
        NSGraphicsContext.setCurrentContext_(NSGraphicsContext.graphicsContextWithBitmapImageRep_(rep))
        NSColor.underPageBackgroundColor().setFill()  # the desktop behind the menu
        NSBezierPath.fillRect_(NSMakeRect(0, 0, width + 2 * around, height + 2 * around))
        panel = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            NSMakeRect(around, around, width, height), 10.0, 10.0
        )
        NSColor.windowBackgroundColor().setFill()
        panel.fill()
        NSColor.separatorColor().setStroke()
        panel.stroke()
        top = around + height - (one - row_h) / 2  # below the menu's own top margin
        for divider_before, title in zip(dividers_before, titles):
            if divider_before:
                NSColor.separatorColor().setFill()
                NSBezierPath.fillRect_(NSMakeRect(around + side, top - (divider_h + 1.0) / 2, width - 2 * side, 1.0))
                top -= divider_h
            text, at = title.mutableCopy(), 0
            while at < text.length():  # text without a colour takes the menu's
                colour, run = text.attribute_atIndex_effectiveRange_(NSForegroundColorAttributeName, at, None)
                if colour is None:
                    text.addAttribute_value_range_(NSForegroundColorAttributeName, NSColor.labelColor(), run)
                at = run.location + run.length
            text.drawAtPoint_((around + side, top - row_h + (row_h - text.size().height) / 2))
            top -= row_h
    finally:
        NSGraphicsContext.restoreGraphicsState()
        NSAppearance.setCurrentAppearance_(previous)
    pv.write_png(rep, path)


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
    "relogin-submenu": (relogin_submenu, False),
    "relogin-submenu-running": (relogin_submenu_running, False),
}
# Drawn by ``draw_submenu``: menu rows, not panels. Each with its last row's command, if it has one.
SUBMENUS = {"relogin-submenu": None, "relogin-submenu-running": menubar.RELOGIN_STOP}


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
    names = argv[2:] or list(SCENES)
    unknown = [name for name in names if name not in SCENES]
    if unknown:
        raise SystemExit(f"no such scene: {', '.join(unknown)}")
    jobs = [
        (out / f"{name}-{suffix}.png", name, appearance) for name in names for appearance, suffix in APPEARANCES
    ]
    for path, *_rest in jobs:  # a capture file that is a symlink out of the folder
        if not _inside(path.resolve(), home):
            raise SystemExit(f"refusing to write outside {CAPTURES}: {path} leads to {path.resolve()}")
    out.mkdir(parents=True, exist_ok=True)  # resolved inside the folder: only folders below it

    import AppKit

    from claude_swap import menubar_panel_view as pv

    AppKit.NSApplication.sharedApplication()
    for path, name, appearance in jobs:
        build, highlighted = SCENES[name]
        try:
            if name in SUBMENUS:
                draw_submenu(build(), str(path), appearance, command=SUBMENUS[name])
            else:
                pv.render_png(build(), str(path), appearance, highlighted=highlighted)
        except OSError as exc:
            raise SystemExit(str(exc)) from exc
        print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
