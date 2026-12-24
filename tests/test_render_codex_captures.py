"""The capture script writes only into the Codex captures folder.

``render_codex_captures`` is a helper, not a test, so pytest does not
collect it; these tests import it and pin where it may write and what its
scenes show. Every write case runs against a stand-in captures folder under
``tmp_path``, and every refusal happens before anything is drawn. The scene
cases read what a scene builds and draw nothing.
"""

from __future__ import annotations

import builtins
import io
import os
import re
import threading

import pytest

from claude_swap import menubar
from tests import render_codex_captures as captures


@pytest.fixture
def root(tmp_path, monkeypatch):
    """A stand-in for ~/Code/cswap-captures/codex-block, made the script's folder."""
    folder = tmp_path / "cswap-captures" / "codex-block"
    folder.mkdir(parents=True)
    monkeypatch.setattr(captures, "CAPTURES", folder, raising=False)
    return folder


def _refused(argv):
    with pytest.raises(SystemExit) as exit_info:
        captures.main(argv)
    assert exit_info.value.code not in (0, None)  # a refusal, not a clean exit


def test_capture_rejects_output_outside_codex_block(root, tmp_path):
    codex_home = tmp_path / ".codex"  # the kind of folder a typo could name
    _refused(["render", str(codex_home)])
    assert not codex_home.exists()

    escape = root / ".." / "beside"  # a path that climbs out
    _refused(["render", str(escape)])
    assert not (root.parent / "beside").exists()

    # A symlink inside the folder that points out of it: refused, and
    # nothing is made at the other end, however deep the path goes.
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    _refused(["render", str(root / "link")])
    _refused(["render", str(root / "link" / "deeper")])
    assert list(outside.iterdir()) == []

    # A capture file that is a symlink out of the folder is refused too,
    # before a single picture is drawn.
    target = outside / "auth.json"
    target.write_text("keep")
    (root / "dropdown-dark.png").symlink_to(target)
    _refused(["render"])
    assert target.read_text() == "keep"


def test_capture_never_creates_the_captures_folder_or_above_it(tmp_path, monkeypatch):
    missing = tmp_path / "nowhere" / "codex-block"
    monkeypatch.setattr(captures, "CAPTURES", missing, raising=False)
    _refused(["render"])
    _refused(["render", str(missing / "sub")])
    assert not (tmp_path / "nowhere").exists()


def test_capture_folder_accepts_itself_and_folders_inside_it(root):
    assert captures.output_dir(None, root) == root.resolve()
    assert captures.output_dir(str(root), root) == root.resolve()
    inside = root / "pill" / "r2"
    assert captures.output_dir(str(inside), root) == inside.resolve()
    assert not inside.exists()  # deciding where to write creates nothing


def test_claude_resets_scenes_show_each_pill_state():
    # The dropdown as the owner has it: the active account holds a grant, one
    # account has used its reset (no pill, like the account with none), one
    # holds one, one has none; then Codex.
    dropdown, highlighted = captures.SCENES["claude-resets"]
    assert highlighted is False
    got = [(p.kind, p.num, p.badge_text, p.badge_state, p.is_active) for p in dropdown()]
    assert got == [
        ("account", "1", "UR 1", "ok", True),
        ("account", "2", None, "ok", False),
        ("account", "3", "UR 1", "ok", False),
        ("account", "4", None, "ok", False),
        ("codex", "codex", "UR 2", "ok", False),
    ]
    states, _hl = captures.SCENES["claude-resets-states"]
    assert [(p.name_text, p.badge_text, p.badge_state) for p in states()] == [
        ("ok", "UR 1", "ok"), ("used", None, "ok"), ("later", "UR 1", "unknown"),
        ("paused", "UR 1", "unknown"), ("many", "UR 12", "ok"),
    ]
    panels, highlighted = captures.SCENES["claude-resets-highlighted"]
    assert highlighted is True and [p.badge_text for p in panels()] == ["UR 1"]


def test_codex_states_scene_shows_nothing_left_as_no_pill():
    states, _hl = captures.SCENES["codex-states"]
    badges = [(p.badge_text, p.badge_state) for p in states()]
    assert badges[:3] == [("UR 2", "ok"), (None, "ok"), ("UR ?", "unknown")]
    assert all(state != "over" for _text, state in badges)  # no red pill in any scene


# --- the four account states ---------------------------------------------------------


REFUSED = (
    (builtins, "open"), (io, "open"), (os, "open"), (os, "stat"),
    (os, "lstat"), (os, "scandir"), (os, "listdir"), (os, "readlink"),
)


@pytest.fixture
def scene(monkeypatch):
    """Builds a registered scene's panels with these calls refused:
    ``builtins.open``, ``io.open``, ``os.open``, ``os.stat``, ``os.lstat``,
    ``os.scandir``, ``os.listdir`` and ``os.readlink``.

    A scene is made of typed values. One that goes to a file shows whatever
    the machine it runs on holds: it fails here, at the call and before
    anything is read. This is a tripwire for the calls by which Python code
    opens or looks at a file, not a proof against every system call.
    """
    here = threading.get_ident()

    def refusing(name, real):
        def call(*args, **kwargs):
            if threading.get_ident() != here:  # a thread some other test left running
                return real(*args, **kwargs)
            # For the message alone: open names it file, the os calls path.
            path = args[0] if args else kwargs.get("file", kwargs.get("path"))
            pytest.fail(f"the scene went to the file system: {name}({str(path)!r})")

        return call

    def build(name):
        assert name in captures.SCENES, f"{name} is not registered"
        panels, highlighted = captures.SCENES[name]
        assert highlighted is False
        with monkeypatch.context() as patched:
            for module, function in REFUSED:
                patched.setattr(
                    module, function, refusing(f"{module.__name__}.{function}", getattr(module, function))
                )
            return panels()

    return build


def _rows(panel):
    return [(row.label, row.pct_text, row.note, row.urgent) for row in panel.rows]


# A scene for each refused call, making that call and no other. Typed here, not
# taken from REFUSED: a call that leaves the list fails its control. Each looks
# its function up when it runs, so it meets the refusal and not the real one.
CONTROLS = {
    "builtins.open": lambda at: open(at["file"], "rb"),
    "io.open": lambda at: io.open(at["file"], "rb"),
    "os.open": lambda at: os.open(at["file"], os.O_RDONLY),
    "os.stat": lambda at: os.stat(at["file"]),
    "os.lstat": lambda at: os.lstat(at["file"]),
    "os.scandir": lambda at: os.scandir(at["folder"]),
    "os.listdir": lambda at: os.listdir(at["folder"]),
    "os.readlink": lambda at: os.readlink(at["link"]),
}


@pytest.mark.parametrize("call", CONTROLS)
def test_a_scene_that_makes_a_refused_call_fails(scene, monkeypatch, tmp_path, call):
    # The control for the four tests below. What the call asks for is there,
    # so without the refusal it would answer and the scene would build.
    at = {"folder": tmp_path, "file": tmp_path / "file", "link": tmp_path / "link"}
    at["file"].write_text("typed")
    at["link"].symlink_to(at["file"])
    monkeypatch.setitem(captures.SCENES, "control", (lambda: CONTROLS[call](at), False))
    with pytest.raises(pytest.fail.Exception, match=re.escape(f"went to the file system: {call}(")):
        scene("control")


def test_every_refused_call_has_a_control():
    assert {f"{module.__name__}.{function}" for module, function in REFUSED} == set(CONTROLS)


def test_a_scene_that_reads_the_hold_marker_fails(scene, monkeypatch, tmp_path):
    # The marker read the four tests below must not make is refused, whether
    # the marker is there or not.
    marker = tmp_path / "marker"
    monkeypatch.setitem(captures.SCENES, "reads", (lambda: menubar.read_hold_marker(marker), False))
    for present in (False, True):
        if present:
            marker.write_text("2:second@example.com")
        with pytest.raises(pytest.fail.Exception, match="went to the file system"):
            scene("reads")


def test_a_scene_that_names_its_file_by_keyword_fails_too(scene, monkeypatch, tmp_path):
    monkeypatch.setitem(captures.SCENES, "opens", (lambda: open(file=tmp_path / "typed"), False))
    monkeypatch.setitem(captures.SCENES, "stats", (lambda: os.stat(path=tmp_path / "typed"), False))
    for name in ("opens", "stats"):
        with pytest.raises(pytest.fail.Exception, match="went to the file system: .*typed"):
            scene(name)


def test_another_threads_file_call_reaches_the_real_function_while_a_scene_builds(
    scene, monkeypatch, tmp_path
):
    # The replacements are seen by the whole process. A thread that is not
    # building the scene gets the real function, its arguments untouched:
    # open's own keyword for the file included.
    there = tmp_path / "there"
    there.write_bytes(b"typed")
    got = []

    def reads():
        for opener in (open, io.open):  # looked up here, while they are replaced
            try:
                with opener(file=there, mode="rb") as file:
                    got.append(file.read())
            except BaseException as error:
                got.append(error)

    def builds():
        other = threading.Thread(target=reads, daemon=True)
        other.start()
        other.join(10)
        return []

    monkeypatch.setitem(captures.SCENES, "beside", (builds, False))
    assert scene("beside") == []
    assert got == [b"typed", b"typed"]


def test_held_and_paused_scene_shows_the_guards_hold_beside_the_owners_pause(scene):
    held, paused = scene("claude-held-paused")
    assert (held.num, held.disabled, held.state_words) == ("2", True, ("held · 28m",))
    (spoken,) = held.spoken_states
    assert spoken.startswith("held by the rotation guard until ")  # then a clock time, in local time
    assert (paused.num, paused.disabled, paused.state_words) == ("3", True, ("paused",))
    assert paused.spoken_states == ("paused",)


def test_rejected_scene_leads_with_the_red_rejection(scene):
    (panel,) = scene("claude-rejected")
    assert (panel.num, panel.state_words) == ("1", ("active",))
    assert _rows(panel) == [
        ("", "", "rejected (!) (1h 5m)", True), ("5h", "5%", "", False), ("7d", "10%", "", False),
    ]


def test_login_due_scene_ends_with_the_time_left(scene):
    (panel,) = scene("claude-login-due")
    assert (panel.num, panel.state_words) == ("4", ())
    assert _rows(panel) == [
        ("5h", "20%", "", False), ("7d", "35%", "", False), ("", "", "re-login in 5d 12h", False),
    ]


def test_login_dead_scene_is_the_red_note_alone(scene):
    (panel,) = scene("claude-login-dead")
    assert (panel.num, panel.state_words) == ("5", ())
    assert _rows(panel) == [("", "", "re-login needed", True)]


# --- the Re-login submenu --------------------------------------------------------------


def test_relogin_scene_shows_each_kind_of_row(scene):
    # Built by the menu's own row builder from a typed roster: a dead login
    # and a due one, the divider, three others, then one with no time known.
    rows = scene("relogin-submenu")
    assert all(isinstance(row, menubar.ReloginRow) for row in rows)
    assert [(row.account, row.time, row.due, row.divider_before) for row in rows] == [
        ("5  fifth", "needed", True, False),
        ("1  work", "6d 14h", True, False),
        ("2  spare", "20d 15h", False, True),
        ("4  fourth", "22d 10h", False, False),
        ("3  third", "25d 4h", False, False),
        ("6  sixth", "", False, False),
    ]


def test_relogin_scene_while_the_dead_login_is_being_signed_in(scene):
    # The idle scene's rows in the idle scene's places, by the same builder.
    idle, rows = scene("relogin-submenu"), scene("relogin-submenu-running")
    assert [(row.account, row.time, row.due, row.divider_before) for row in rows] == [
        ("5  fifth", "signing in\u2026", True, False),
        *[(row.account, row.time, row.due, row.divider_before) for row in idle[1:]],
    ]
    assert [row.off for row in idle] == [False] * 6 and [row.off for row in rows] == [True] * 6


@pytest.mark.parametrize("appearance", ["darkAqua", "aqua"])
def test_the_running_capture_holds_every_text_and_the_row_that_stops_it(tmp_path, monkeypatch, appearance):
    pytest.importorskip("AppKit")
    from AppKit import NSColor, NSForegroundColorAttributeName

    from claude_swap import menubar_panel_view as pv

    build, _highlighted = captures.SCENES["relogin-submenu-running"]
    command = captures.SUBMENUS["relogin-submenu-running"]
    assert command == menubar.RELOGIN_STOP and captures.SUBMENUS["relogin-submenu"] is None
    rows = build()
    real, path = pv.relogin_titles, tmp_path / "submenu.png"

    def picture(row=None, unseen=None, command=command):
        titles = [title.mutableCopy() for title in real(rows)]
        if row is not None:
            start, end, _step = unseen.indices(titles[row].length())
            titles[row].addAttribute_value_range_(
                NSForegroundColorAttributeName, NSColor.clearColor(), (start, end - start)
            )
        monkeypatch.setattr(pv, "relogin_titles", lambda _rows: titles)
        captures.draw_submenu(rows, str(path), appearance, command=command)
        return path.read_bytes()

    whole = picture()
    assert picture() == whole
    for i, row in enumerate(rows):
        columns = len(row.account)
        assert picture(i, slice(columns)) != whole, f"the account of {row.account}"
        if row.time:
            assert picture(i, slice(columns, None)) != whole, f"the right column of {row.account}"
    assert picture(command=" ") != whole  # the same panel with an empty last row: its text is drawn


def test_capture_refuses_a_scene_it_does_not_have(root):
    _refused(["render", str(root / "new"), "relogin-submenu", "no-such-scene"])
    assert not (root / "new").exists()


def test_capture_draws_the_named_scene_alone_in_light_and_dark(root):
    pytest.importorskip("AppKit")
    out = root / "new"
    assert captures.main(["render", str(out), "relogin-submenu"]) == 0
    pictures = sorted(out.iterdir())
    assert [p.name for p in pictures] == ["relogin-submenu-dark.png", "relogin-submenu-light.png"]
    assert all(p.read_bytes().startswith(b"\x89PNG") for p in pictures)
    assert pictures[0].read_bytes() != pictures[1].read_bytes()


@pytest.mark.parametrize("name", ["relogin-submenu", "codex-highlighted"])  # one of each of the two drawings
def test_a_capture_that_cannot_be_written_ends_the_run_with_an_error(root, capsys, name):
    pytest.importorskip("AppKit")
    in_the_way = root / "new" / f"{name}-dark.png"
    in_the_way.mkdir(parents=True)
    _refused(["render", str(root / "new"), name])
    assert in_the_way.is_dir()
    assert capsys.readouterr().out == ""  # no path is named as a picture that was made


@pytest.mark.parametrize("appearance", ["darkAqua", "aqua"])
def test_the_relogin_capture_holds_the_account_and_the_time_of_every_row(tmp_path, monkeypatch, appearance):
    pytest.importorskip("AppKit")
    from AppKit import NSColor, NSForegroundColorAttributeName

    from claude_swap import menubar_panel_view as pv

    rows = captures.relogin_submenu()
    real, path = pv.relogin_titles, tmp_path / "submenu.png"

    def picture(row=None, unseen=None):
        """The submenu with this part of one row's text drawn in no colour: the same panel, without it."""
        titles = [title.mutableCopy() for title in real(rows)]
        if row is not None:
            start, end, _step = unseen.indices(titles[row].length())
            titles[row].addAttribute_value_range_(
                NSForegroundColorAttributeName, NSColor.clearColor(), (start, end - start)
            )
        monkeypatch.setattr(pv, "relogin_titles", lambda _rows: titles)
        captures.draw_submenu(rows, str(path), appearance)
        return path.read_bytes()

    whole = picture()
    assert picture() == whole  # one drawing gives one picture, so a difference is the text's
    assert [bool(row.time) for row in rows] == [True] * 5 + [False]
    for i, row in enumerate(rows):
        columns = len(row.account)  # where the left one ends
        assert picture(i, slice(columns)) != whole, f"the account of {row.account}"
        if row.time:
            assert picture(i, slice(columns, None)) != whole, f"the time of {row.account}"
