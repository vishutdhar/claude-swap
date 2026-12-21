"""The conftest safety nets are on in every test, so a test cannot reach the
real limit-resets read, the real ``claude`` binary or the real ``codex`` CLI.

``block_real_limit_resets_read`` and ``_no_real_codex`` are autouse fixtures
in ``tests/conftest.py``. Nothing else fails when one of them is dropped (a
merge that keeps only one side of conftest, say): every test that drives a
usage fetch or builds the menu bar app still passes, and then quietly opens a
connection with Claude Code's User-Agent, runs ``claude --version`` or finds
and starts ``codex app-server`` on the developer's machine. These tests fail
instead.

Each one first replaces the layer underneath (``urllib.request.urlopen``,
``subprocess.run``, the app-server read) with a recorder, so even with a net
missing nothing real is reached: the recorder only proves the call was made.
"""

from __future__ import annotations

import logging
import os
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from claude_swap import codex_usage, oauth


def _recording_urlopen(calls: list):
    def urlopen(req, *args, **kwargs):
        calls.append(req)
        raise urllib.error.URLError("network blocked under test")

    return urlopen


def _recording_run(runs: list):
    def run(argv, *args, **kwargs):
        runs.append(argv)
        raise OSError("blocked under test")

    return run


def _plant_executable(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


# --- the limit-resets read --------------------------------------------------------


def test_a_test_without_the_marker_never_sends_the_resets_request(monkeypatch):
    calls: list = []
    monkeypatch.setattr(urllib.request, "urlopen", _recording_urlopen(calls))
    assert oauth.request_limit_resets("synthetic-access-token") is None
    assert calls == []


def test_a_test_without_the_marker_never_runs_claude_for_the_version(monkeypatch):
    # A claude where the version lookup's fallback looks, so the lookup finds
    # one on any machine, with or without a claude on the PATH.
    _plant_executable(Path.home() / ".local" / "bin" / "claude", "#!/bin/sh\necho 9.9.9\n")
    runs: list = []
    monkeypatch.setattr(subprocess, "run", _recording_run(runs))
    assert oauth._run_claude_version() is None
    assert oauth.claude_code_version() == oauth.CLAUDE_CODE_VERSION_FALLBACK
    assert runs == []


@pytest.mark.no_limit_resets_fake
def test_the_marker_lets_a_test_reach_the_real_read(monkeypatch):
    # The opt-out the read's own tests rely on: with the marker the real
    # request is built and sent (here into a recorder), and claude is still
    # never run for the version.
    calls: list = []
    runs: list = []
    monkeypatch.setattr(urllib.request, "urlopen", _recording_urlopen(calls))
    monkeypatch.setattr(subprocess, "run", _recording_run(runs))
    assert oauth.request_limit_resets("synthetic-access-token") is None
    assert [req.full_url for req in calls] == [oauth.LIMIT_RESETS_URL]
    assert oauth._run_claude_version() is None
    assert runs == []


def test_the_opt_out_marker_is_registered(request):
    registered = [line.split(":", 1)[0].strip() for line in request.config.getini("markers")]
    assert "no_limit_resets_fake" in registered


# --- the codex CLI ----------------------------------------------------------------


def test_a_test_finds_no_codex_even_where_one_is_installed():
    # ~/.local/bin is one of the real search places; HOME is a throwaway folder
    # here, so a codex planted there is found on any machine unless the net
    # empties the search.
    _plant_executable(Path.home() / ".local" / "bin" / "codex", "#!/bin/sh\nexit 1\n")
    assert codex_usage.default_codex_dirs() == []
    assert codex_usage.find_codex_binary() is None


def test_the_menu_bar_codex_monitor_starts_nothing_in_a_test(tmp_path):
    from claude_swap import menubar

    _plant_executable(Path.home() / ".local" / "bin" / "codex", "#!/bin/sh\nexit 1\n")
    monitor = menubar.default_codex_monitor(tmp_path, logging.getLogger("claude-swap"))
    launches: list = []

    def read_app_server(*args, **kwargs):  # stands in for the child: nothing starts
        launches.append(args)
        return codex_usage.AppServerReply(None, None, "stand-in")

    monitor._read_app_server = read_app_server
    monitor.tick(manual=True)  # a read at start, by hand: the one a binary would launch
    assert launches == []
    assert monitor.binary is None


def test_a_test_never_sees_a_codex_home_from_outside():
    assert "CODEX_HOME" not in os.environ
    assert codex_usage.codex_home() == Path.home() / ".codex"
