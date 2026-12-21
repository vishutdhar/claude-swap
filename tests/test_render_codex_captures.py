"""The capture script writes only into the Codex captures folder.

``render_codex_captures`` is a helper, not a test, so pytest does not
collect it; these tests import it and pin where it may write and what its
scenes show. Every write case runs against a stand-in captures folder under
``tmp_path``, and every refusal happens before anything is drawn. The scene
cases read the panels a scene builds and draw nothing.
"""

from __future__ import annotations

import builtins
import io
import os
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


@pytest.fixture
def scene(monkeypatch):
    """Builds a registered scene's panels with every way to a file refused.

    A scene is made of typed values. One that opens a file, or stats one,
    shows whatever the machine it runs on holds: it fails here, at the call
    and before anything is read.
    """
    here = threading.get_ident()

    def refusing(name, real):
        def call(path, *args, **kwargs):
            if threading.get_ident() != here:  # a thread some other test left running
                return real(path, *args, **kwargs)
            pytest.fail(f"the scene went to the file system: {name}({str(path)!r})")

        return call

    def build(name):
        assert name in captures.SCENES, f"{name} is not registered"
        panels, highlighted = captures.SCENES[name]
        assert highlighted is False
        with monkeypatch.context() as patched:
            for module, function in ((builtins, "open"), (io, "open"), (os, "open"), (os, "stat")):
                patched.setattr(
                    module, function, refusing(f"{module.__name__}.{function}", getattr(module, function))
                )
            return panels()

    return build


def _rows(panel):
    return [(row.label, row.pct_text, row.note, row.urgent) for row in panel.rows]


def test_a_scene_that_reads_a_file_fails(scene, monkeypatch, tmp_path):
    # The control for the four tests below: the marker read they must not
    # make is refused, whether the marker is there or not.
    marker = tmp_path / "marker"
    monkeypatch.setitem(captures.SCENES, "reads", (lambda: menubar.read_hold_marker(marker), False))
    monkeypatch.setitem(captures.SCENES, "stats", (marker.stat, False))
    for present in (False, True):
        if present:
            marker.write_text("2:second@example.com")
        for name in ("reads", "stats"):
            with pytest.raises(pytest.fail.Exception, match="went to the file system"):
                scene(name)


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
