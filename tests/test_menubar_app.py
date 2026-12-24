"""The menu bar app's own glue, driven without its event loop (macOS + rumps).

``menubar.create_app`` builds the real ``MenuBarApp``; a fake switcher and a
fake snapshot source stand in for accounts and the network, so these tests
exercise ``rebuild_menu``, the sync tick and the switch path exactly as the
running app does, and nothing here can switch a real account.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

pytest.importorskip("AppKit")
rumps = pytest.importorskip("rumps")

import AppKit  # noqa: E402
import objc  # noqa: E402

from claude_swap import menubar  # noqa: E402
from claude_swap import menubar_panel_view as pv  # noqa: E402
from claude_swap.credentials import ActiveCredentials  # noqa: E402
from claude_swap.switcher import ClaudeAccountSwitcher, LoginExpiry  # noqa: E402
from tests.test_menubar import _full_log, _named_after, _nameless, _secret, _told_of, _until  # noqa: E402

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="AppKit menu bar")


class _FakeSwitcher:
    def __init__(self, backup_dir):
        self.backup_dir = backup_dir
        self._logger = logging.getLogger("claude-swap")
        self.switched: list[str] = []

    def _get_claude_config_path(self):
        return self.backup_dir / "no-such-config.json"

    def _get_current_account(self):
        return None

    roster: dict = {}  # slot number -> address, as the store has them now
    roster_orgs: dict = {}  # slot number -> organization; a slot left out has no such key

    def _get_sequence_data(self):
        accounts = {num: {"email": email} for num, email in self.roster.items()}
        for num, org in self.roster_orgs.items():
            accounts[num]["organizationUuid"] = org
        return {"accounts": accounts}

    _holds_identity = staticmethod(ClaudeAccountSwitcher._holds_identity)  # the store's own rule

    def live_login_signed_out(self, num):
        return False

    sign_ins: dict = {}  # slot number -> when its sign-in ends, as the store has it now; an error: it cannot be read
    login_cache_drops = 0

    def read_login_expires_at(self, num, email, org):
        if not self._holds_identity(self._get_sequence_data()["accounts"].get(num) or {}, email, org):
            return LoginExpiry(held=False)
        ends_at = self.sign_ins.get(num)
        if isinstance(ends_at, Exception):
            raise ends_at
        return LoginExpiry(held=True, expires_at=ends_at)

    def drop_login_cache(self):
        self.login_cache_drops += 1

    def switch_to(self, num):
        self.switched.append(num)

    # The real store raises ValidationError / ConfigError (ClaudeSwitchError
    # subclasses) with the CLI's own messages; tests queue one to replay it.
    rename_error = None
    rename_delay = 0.0  # seconds a store call blocks, as under lock contention
    rename_lands_in = None  # the slot the store reports it changed (a swap moved it)

    def set_alias(self, num, name, expected_email=None, expected_org=None):
        self.renames = getattr(self, "renames", []) + [("set", num, name, expected_email, expected_org)]
        time.sleep(self.rename_delay)
        if self.rename_error is not None:
            raise self.rename_error
        return self.rename_lands_in or num, name.strip()  # the store keeps the typed case

    def unset_alias(self, num, expected_email=None, expected_org=None):
        self.renames = getattr(self, "renames", []) + [("unset", num, expected_email, expected_org)]
        time.sleep(self.rename_delay)
        if self.rename_error is not None:
            raise self.rename_error
        return self.rename_lands_in or num


class _NoFetch:
    def __init__(self, _switcher):
        pass

    def take(self, **_kw):
        # The app's startup refresh lands here. It takes a moment, as a real
        # read does under load, so a test that starts before it finished
        # fails every time instead of now and then.
        time.sleep(0.05)
        raise RuntimeError("tests never fetch")


@pytest.fixture(autouse=True)
def no_notice_runner(monkeypatch):
    """No test here posts a real notice.

    With no runner named, ``notify`` starts no program and hands each notice
    to the library, where the tests have their stand-in.
    """
    monkeypatch.setattr(menubar, "NOTICE_RUNNER", None)


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(rumps.rumps, "application_support", lambda _name: str(tmp_path))
    monkeypatch.setattr("claude_swap.snapshot_source.SnapshotSource", _NoFetch)
    monkeypatch.setattr(rumps, "notification", lambda *a, **k: None)
    monkeypatch.setattr(rumps, "alert", lambda *a, **k: 1)
    built = menubar.create_app(_FakeSwitcher(tmp_path))
    # The app starts a refresh as it opens. Tests that drive their own
    # refresh start from an idle worker: one still running would swallow it.
    deadline = time.monotonic() + 5
    while built._refreshing and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not built._refreshing
    yield built
    built.refresh_timer.stop()
    built.sync_timer.stop()


@pytest.fixture
def queued(monkeypatch):
    calls = []
    monkeypatch.setattr(pv.AppHelper, "callAfter", lambda fn, *a, **k: calls.append((fn, a)))
    return calls


def _entry(num, email, active=False, pct=10.0):
    usage = {"five_hour": {"pct": pct}}
    return (num, email, active, usage, usage, None, False, None)


def _snap(*entries):
    active = next((e for e in entries if e[2]), None)
    return {
        "accounts": list(entries),
        "active_email": active[1] if active else None,
        "active_usage": active[3] if active else None,
        "active_alias": None,
    }


def _account_items(app):
    """The account block: the rows up to the next separator, after the
    auto-switch health row and its separator when that row is drawn."""
    items = list(app.menu._menu.itemArray())
    health = app._health_item
    if health is not None and items and items[0] is health._menuitem:
        items = items[2:]
    out = []
    for item in items:
        if item.isSeparatorItem():
            break
        out.append(item)
    return out


def _title_num(item):
    return item.title().split("  ", 1)[0]


# --- 1. one snapshot per rebuild, panels paired by account number ------------------

def test_rebuild_reads_the_snapshot_once_and_pairs_by_number(app, monkeypatch):
    reads = []

    def read(_self):
        # Every read sees a different account set, as if a worker refresh
        # replaced the snapshot between reads.
        k = len(reads)
        reads.append(k)
        return _snap(_entry(str(k + 1), f"a{k}@x.com", active=True), _entry(str(k + 2), f"b{k}@x.com"))

    monkeypatch.setattr(type(app), "snapshot", property(read, lambda _self, _v: None), raising=False)
    app.rebuild_menu()
    assert len(reads) == 1
    items = _account_items(app)
    assert [_title_num(i) for i in items] == ["1", "2"]
    for item in items:
        assert item.view() is not None
        assert item.view().panel.num == _title_num(item)


# --- 2a. activation: only from the open menu, and it survives a rebuild ---------------

@pytest.fixture
def on_screen(monkeypatch):
    # Panels have a window only while AppKit shows the menu; the live pass
    # checks that part. The rest of the attachment check runs for real.
    monkeypatch.setattr(pv, "_on_screen", lambda view: True)


def _open(app):
    app.menu._menu.delegate().menuWillOpen_(app.menu._menu)


def _close(app):
    app.menu._menu.delegate().menuDidClose_(app.menu._menu)


def _click(view):
    view.force_highlight = True
    b = view.bounds()
    event = AppKit.NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
        AppKit.NSEventTypeLeftMouseUp, (b.size.width / 2, b.size.height / 2), 0, 0, 0, None, 0, 1, 0.0
    )
    view.mouseUp_(event)


def test_panel_click_survives_a_rebuild_before_dispatch(app, queued, on_screen):
    app.snapshot = _snap(_entry("1", "a@x.com", active=True), _entry("2", "b@x.com"))
    app.rebuild_menu()
    _open(app)
    _click(_account_items(app)[1].view())  # queued, not yet dispatched
    _close(app)
    app.snapshot = _snap(_entry("3", "c@x.com"), _entry("2", "b@x.com"), _entry("1", "a@x.com", active=True))
    app.rebuild_menu()  # purges every rumps entry the clicked item had
    fn, args = queued.pop()
    fn(*args)
    assert app.switcher.switched == ["2"]


def test_activation_of_an_account_that_is_gone_does_not_switch(app, queued, on_screen, caplog):
    app.snapshot = _snap(_entry("1", "a@x.com", active=True), _entry("2", "b@x.com"))
    app.rebuild_menu()
    _open(app)
    _click(_account_items(app)[1].view())
    _close(app)
    app.snapshot = _snap(_entry("1", "a@x.com", active=True))
    app.rebuild_menu()
    fn, args = queued.pop()
    with caplog.at_level(logging.INFO, logger="claude-swap"):
        fn(*args)
    assert app.switcher.switched == []
    assert any("2" in r.getMessage() for r in caplog.records)


def test_accessibility_press_in_the_open_menu_switches(app, queued, on_screen):
    app.snapshot = _snap(_entry("1", "a@x.com", active=True), _entry("2", "b@x.com"))
    app.rebuild_menu()
    _open(app)
    assert _account_items(app)[0].view().accessibilityPerformPress()
    fn, args = queued.pop()
    fn(*args)
    assert app.switcher.switched == ["1"]


def test_accessibility_press_after_the_menu_closed_does_nothing(app, queued, on_screen):
    app.snapshot = _snap(_entry("1", "a@x.com", active=True), _entry("2", "b@x.com"))
    app.rebuild_menu()
    view = _account_items(app)[1].view()
    _open(app)
    _close(app)
    assert not view.accessibilityPerformPress()
    assert queued == []
    assert app.switcher.switched == []


def test_press_from_an_earlier_rebuilds_panel_while_open_again_does_nothing(app, queued, on_screen):
    app.snapshot = _snap(_entry("1", "a@x.com", active=True), _entry("2", "b@x.com"))
    app.rebuild_menu()
    stale = _account_items(app)[1].view()
    app.rebuild_menu()  # a refresh while closed: new rows, the old view is detached
    _open(app)
    assert not stale.accessibilityPerformPress()
    assert queued == []
    assert _account_items(app)[1].view().accessibilityPerformPress()  # the live one works
    fn, args = queued.pop()
    fn(*args)
    assert app.switcher.switched == ["2"]


# --- 2b. no rebuild while the menu is open ---------------------------------------------

def test_rebuild_waits_until_the_menu_closes(app):
    app.snapshot = _snap(_entry("1", "a@x.com", active=True), _entry("2", "b@x.com"))
    app.rebuild_menu()
    root = app.menu._menu
    before = list(root.itemArray())
    root.delegate().menuWillOpen_(root)
    app.snapshot = _snap(_entry("1", "a@x.com", active=True), _entry("3", "c@x.com"))
    app.rebuild_menu()
    app.on_sync_tick(None)
    assert list(root.itemArray()) == before  # nothing swapped out under the user
    root.delegate().menuDidClose_(root)
    app.on_sync_tick(None)
    assert [_title_num(i) for i in _account_items(app)] == ["1", "3"]


def test_text_rows_also_wait_while_the_menu_is_open(app):
    app.settings.show_usage_bars = False
    app.snapshot = _snap(_entry("1", "a@x.com", active=True))
    app.rebuild_menu()
    root = app.menu._menu
    before = list(root.itemArray())
    root.delegate().menuWillOpen_(root)
    app.snapshot = _snap(_entry("2", "b@x.com", active=True))
    app.rebuild_menu()
    assert list(root.itemArray()) == before


# --- 3. any failure leaves every account as a text row -----------------------------------

def _assert_all_text(app):
    items = _account_items(app)
    assert items
    for item in items:
        assert item.view() is None
    snap = app.snapshot
    expected = [
        menubar.format_account_label(num, email, display, alias=alias, disabled=disabled, fetched_at=f)
        for num, email, _a, display, _lg, alias, disabled, f in snap["accounts"]
    ]
    # Same text as the text rows (the countdown part can tick; compare the prefix).
    for item, text in zip(items, expected):
        assert item.title().split("  5h")[0] == text.split("  5h")[0]
    assert [i.state() for i in items] == [1 if e[2] else 0 for e in snap["accounts"]]


def test_failure_attaching_the_second_panel_leaves_all_text(app, monkeypatch):
    real = pv._set_item_view
    calls = []

    def flaky(nsitem, view):
        calls.append(nsitem)
        if len(calls) == 2:
            raise RuntimeError("setView failed")
        real(nsitem, view)

    monkeypatch.setattr(pv, "_set_item_view", flaky)
    app.snapshot = _snap(_entry("1", "a@x.com", active=True), _entry("2", "b@x.com"), _entry("3", "c@x.com"))
    app.rebuild_menu()
    _assert_all_text(app)


def test_failure_installing_the_delegate_leaves_all_text(app, monkeypatch):
    def fails(*_a, **_k):
        raise RuntimeError("delegate install failed")

    monkeypatch.setattr(pv, "install_menu_delegate", fails)
    app.snapshot = _snap(_entry("1", "a@x.com", active=True), _entry("2", "b@x.com"))
    app.rebuild_menu()
    _assert_all_text(app)


def test_draw_failure_switches_the_next_rebuild_to_text(app, monkeypatch, caplog):
    app.snapshot = _snap(_entry("1", "a@x.com", active=True), _entry("2", "b@x.com"))
    app.rebuild_menu()
    views = [i.view() for i in _account_items(app)]
    assert all(v is not None for v in views)
    monkeypatch.setattr(pv, "_draw_panel", lambda *_a: (_ for _ in ()).throw(RuntimeError("draw failed")))
    with caplog.at_level(logging.WARNING, logger="claude-swap"):
        for view in views:
            rep = view.bitmapImageRepForCachingDisplayInRect_(view.bounds())
            view.cacheDisplayInRect_toBitmapImageRep_(view.bounds(), rep)
    assert sum("usage bars" in r.getMessage() for r in caplog.records) == 1  # logged once
    app.on_sync_tick(None)  # the menu is closed: the pending rebuild runs now
    _assert_all_text(app)
    app.rebuild_menu()  # and stays text for the rest of the session
    _assert_all_text(app)


# --- the setting ------------------------------------------------------------------------

def test_setting_off_gives_the_text_rows(app):
    app.settings.show_usage_bars = False
    app.snapshot = _snap(_entry("1", "a@x.com", active=True), _entry("2", "b@x.com"))
    app.rebuild_menu()
    _assert_all_text(app)


def test_setting_on_gives_panels_without_checkmarks(app):
    app.snapshot = _snap(_entry("1", "a@x.com", active=True), _entry("2", "b@x.com"))
    app.rebuild_menu()
    items = _account_items(app)
    assert all(i.view() is not None for i in items)
    assert all(i.state() == 0 for i in items)
    assert AppKit.NSApplication.sharedApplication() is not None


def test_turning_bars_back_on_retries_after_a_draw_failure(app, monkeypatch, tmp_path):
    app._bars_broken = True
    app.settings.show_usage_bars = False
    monkeypatch.setattr(app.settings, "save", lambda _path: None)  # never touch a real file
    app.snapshot = _snap(_entry("1", "a@x.com", active=True))
    app.on_toggle_usage_bars(None)
    assert app.settings.show_usage_bars is True
    assert app._bars_broken is False
    assert _account_items(app)[0].view() is not None


@pytest.mark.parametrize("bars", [True, False])
def test_wider_rows_still_build_the_menu(app, bars):
    # Rows may grow (another change adds login expiry and quarantine as
    # fields 9 and 10): every row reader takes the fields it knows.
    app.settings.show_usage_bars = bars
    app.snapshot = _snap(
        _entry("1", "a@x.com", active=True) + (1_900_000_000.0, False),
        _entry("2", "b@x.com") + (None, True),
    )
    app.rebuild_menu()
    assert [_title_num(i) for i in _account_items(app)] == ["1", "2"]
    app._log_usage(app.snapshot)


# --- rename -------------------------------------------------------------------------

def _entry_alias(num, email, alias, active=False):
    usage = {"five_hour": {"pct": 10.0}}
    return (num, email, active, usage, usage, alias, False, None)


class _Window:
    """Stands in for rumps.Window: records how it was built, returns a canned answer."""

    made = []
    answer = (1, "")

    def __init__(self, message="", title="", default_text="", ok=None, cancel=None, dimensions=None, **_):
        _Window.made.append({"message": message, "title": title, "default_text": default_text})

    def run(self):
        clicked, text = _Window.answer
        return type("Response", (), {"clicked": clicked, "text": text})()


@pytest.fixture
def window(monkeypatch):
    _Window.made = []
    monkeypatch.setattr(rumps, "Window", _Window)
    return _Window


def _submenu(app, title):
    for item in app.menu._menu.itemArray():
        if item.title() == title:
            return item.submenu()
    return None


def _root_titles(app):
    return [i.title() for i in app.menu._menu.itemArray()]


def test_rename_submenu_follows_disable_and_lists_every_account(app):
    app.snapshot = _snap(_entry_alias("1", "a@x.com", "work", active=True), _entry_alias("2", "b@x.com", None))
    app.rebuild_menu()
    titles = _root_titles(app)
    assert titles.index("Rename account") == titles.index("Pause / resume account") + 1
    assert [i.title() for i in _submenu(app, "Rename account").itemArray()] == [
        "1  work  (a@x.com)", "2  b@x.com",
    ]


# --- held or paused ---------------------------------------------------------------

def _disabled_entry(num, email, active=False, pct=10.0):
    usage = {"five_hour": {"pct": pct}}
    return (num, email, active, usage, usage, None, True, None)


def _held_snap(until_s=28 * 60 + 30, holds=None):
    snap = _snap(_entry("1", "a@x.com", active=True), _disabled_entry("2", "b@x.com"))
    snap["holds"] = holds if holds is not None else {"2": ("b@x.com", time.time() + until_s, None)}
    return snap


def test_the_toggle_submenu_says_pause_and_resume(app):
    app.snapshot = _held_snap()
    app.rebuild_menu()
    titles = _root_titles(app)
    assert "Pause / resume account" in titles
    assert not any("isable" in t or "nable" in t for t in titles)
    items = _submenu(app, "Pause / resume account").itemArray()
    assert [(i.title(), i.state()) for i in items] == [("1  a@x.com", 0), ("2  b@x.com", 1)]


def test_the_pause_item_still_flips_the_disabled_flag(app):
    calls = []
    app.switcher.set_account_disabled = lambda num, disabled: calls.append((num, disabled))
    app.snapshot = _held_snap()
    app.rebuild_menu()
    for item in _submenu(app, "Pause / resume account").itemArray():
        item.target().callback_(item)
    _settle(app)  # the store calls run on the worker, in the order clicked
    assert calls == [("1", True), ("2", False)]


def _click_pause_on_the_first_row(app):
    app.snapshot = _held_snap()
    app.rebuild_menu()
    item = _submenu(app, "Pause / resume account").itemArray()[0]
    started = time.monotonic()
    item.target().callback_(item)
    return time.monotonic() - started


def test_pause_waits_for_the_store_off_the_main_thread(app, monkeypatch):
    # The setter holds the account lock, which a switch, a rename or the
    # rotate daemon may hold for seconds: the menu must not wait with it.
    gate, entered = threading.Event(), threading.Event()
    on_main, refreshes = [], []

    def blocked_setter(num, disabled):
        on_main.append(threading.current_thread() is threading.main_thread())
        entered.set()
        assert gate.wait(5)

    app.switcher.set_account_disabled = blocked_setter
    monkeypatch.setattr(
        app, "refresh_async",
        lambda *a, **k: refreshes.append(threading.current_thread() is threading.main_thread()),
    )
    assert _click_pause_on_the_first_row(app) < 0.5  # the callback returned at once
    assert entered.wait(5) and on_main == [False]  # the store call runs on a worker
    app.on_sync_tick(None)
    assert refreshes == []  # nothing lands while the store is still busy
    gate.set()
    _settle(app)
    assert refreshes == [True]  # then the refresh, once, from the UI thread


@pytest.mark.parametrize("error", ["lock", "unexpected"])
def test_a_pause_the_store_refuses_alerts_on_the_ui_thread(app, monkeypatch, error):
    from claude_swap.exceptions import LockError

    alerts, refreshes = [], []
    monkeypatch.setattr(
        rumps, "alert",
        lambda **kw: alerts.append((kw, threading.current_thread() is threading.main_thread())) or 1,
    )
    monkeypatch.setattr(app, "refresh_async", lambda *a, **k: refreshes.append(1))
    raised = (
        LockError("Failed to acquire lock - another instance may be running")
        if error == "lock" else RuntimeError("store exploded")
    )

    def refusing_setter(num, disabled):
        time.sleep(0.3)  # the lock wait, cut short
        raise raised

    app.switcher.set_account_disabled = refusing_setter
    assert _click_pause_on_the_first_row(app) < 0.2
    assert alerts == []
    _settle(app)
    assert alerts == [({"title": "claude-swap", "message": str(raised)}, True)]
    assert refreshes == []  # as before: a refused change refreshes nothing


def test_a_refresh_started_before_a_pause_cannot_undo_it(app, monkeypatch):
    # Real refresh worker: a reading taken before the pause must not be what
    # the menu ends on, and exactly one refresh reads the store back after it.
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    gate, calls = threading.Event(), []
    before = _snap(_entry("1", "a@x.com", active=True), _entry("2", "b@x.com"))
    after = _snap(_entry("1", "a@x.com", active=True), _disabled_entry("2", "b@x.com"))

    class Source:
        def take(self, **_kw):
            calls.append(1)
            if len(calls) == 1:
                gate.wait(5)  # an in-flight refresh, still reading the old roster
                return before
            return after

    app._snapshot_source = Source()
    app.snapshot = dict(before)  # an equal copy: `before` itself is the stale reading
    app.rebuild_menu()
    app.switcher.set_account_disabled = lambda num, disabled: None  # the store commits at once
    app.refresh_async()  # 1. a refresh starts
    app._set_disabled("2", True)  # 2. the pause commits and its outcome drains
    _settle(app)
    gate.set()  # 3. the old refresh completes, with the old state
    deadline = time.monotonic() + 5
    while app._refreshing and time.monotonic() < deadline:
        time.sleep(0.02)
    assert app.snapshot is not before  # its reading was dropped, never shown
    for _ in range(150):  # the follow-up refresh runs, from the tick
        app.on_sync_tick(None)
        if len(calls) >= 2 and not app._refreshing:
            break
        time.sleep(0.02)
    for _ in range(5):
        app.on_sync_tick(None)
        time.sleep(0.02)
    assert len(calls) == 2  # exactly one read back after the pause
    assert app.snapshot["accounts"][1][6] is True  # the menu holds what the store says
    states = [i.state() for i in _submenu(app, "Pause / resume account").itemArray()]
    assert states == [0, 1]


class _CountingSource:
    """A snapshot source that notes each read's arguments and answers ``snap``."""

    def __init__(self, snap):
        self.snap, self.reads = snap, []

    def take(self, **kw):
        self.reads.append(kw)
        return self.snap


def _tick_until_idle(app):
    for _ in range(100):
        app.on_sync_tick(None)
        if not app._refreshing and not app._refresh_again:
            break
        time.sleep(0.02)
    for _ in range(5):  # a few more ticks: nothing else may start
        app.on_sync_tick(None)
        time.sleep(0.02)


def _wait_for_store_jobs(app):
    deadline = time.monotonic() + 5
    while (app._renames_in_flight or app._toggles_in_flight) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not app._renames_in_flight and not app._toggles_in_flight


def test_a_rename_and_a_pause_draining_together_read_the_store_once(app, monkeypatch):
    # Both are committed before the tick: one read covers the batch.
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    stored = _snap(_entry_alias("1", "a@x.com", "home", active=True), _disabled_entry("2", "b@x.com"))
    source = _CountingSource(stored)
    app._snapshot_source = source
    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True), _entry("2", "b@x.com"))
    app.rebuild_menu()
    app.switcher.set_account_disabled = lambda num, disabled: None
    app._rename_account("1", "a@x.com", "home")
    app._set_disabled("2", True)
    _wait_for_store_jobs(app)  # both outcomes wait for the tick
    _tick_until_idle(app)
    assert len(source.reads) == 1
    assert app.snapshot is stored  # and that one read is what the menu shows


@pytest.mark.parametrize("owed", ["ordinary", "refresh-now"])
def test_a_pause_draining_with_a_read_owed_reads_once(app, monkeypatch, owed):
    # A read is owed (a dropped reading, or a Refresh now pressed while one
    # ran) and nothing runs when the pause drains: one read pays both, and
    # an owed re-measure stays a re-measure.
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    source = _CountingSource(_snap(_entry("1", "a@x.com", active=True), _disabled_entry("2", "b@x.com")))
    app._snapshot_source = source
    app.snapshot = _snap(_entry("1", "a@x.com", active=True), _entry("2", "b@x.com"))
    app.switcher.set_account_disabled = lambda num, disabled: None
    app._set_disabled("2", True)
    _wait_for_store_jobs(app)
    app._refresh_again = True
    app._fresh_again = owed == "refresh-now"
    _tick_until_idle(app)
    assert len(source.reads) == 1
    assert source.reads[0].get("fresh") is (owed == "refresh-now")
    assert not app._refresh_again and not app._fresh_again


def _refuse_thread_starts(monkeypatch, target_name, times=1):
    """Make ``times`` starts of threads running ``target_name`` raise, as when
    the process can start no more threads; every other thread starts."""
    real = threading.Thread
    left = {"n": times}

    class Refusing(real):
        def start(self):
            target = getattr(self, "_target", None)
            if getattr(target, "__name__", "") == target_name and left["n"] > 0:
                left["n"] -= 1
                raise RuntimeError("can't start new thread")
            return super().start()

    monkeypatch.setattr(threading, "Thread", Refusing)


def test_a_pause_whose_worker_cannot_start_alerts_once_and_unwinds(app, monkeypatch):
    alerts, calls = [], []
    monkeypatch.setattr(rumps, "alert", lambda **kw: alerts.append(kw["message"]) or 1)
    app.switcher.set_account_disabled = lambda num, disabled: calls.append((num, disabled))
    _refuse_thread_starts(monkeypatch, "_rename_loop")
    app._set_disabled("2", True)  # nothing escapes the click
    assert (app._toggles_in_flight, app._rename_worker_running, app._rename_queue) == (0, False, [])
    _settle(app)
    assert alerts == ["Could not pause or resume the account: can't start new thread"]
    assert calls == []
    app._set_disabled("2", True)  # a later pause works
    _settle(app)
    assert calls == [("2", True)] and alerts == alerts[:1]
    quits, quit_alerts, took = _quit(app, monkeypatch)
    assert quits == [1] and quit_alerts == [] and took < 1.0  # nothing left to wait for


def test_a_rename_whose_worker_cannot_start_alerts_once_and_unwinds(app, monkeypatch):
    alerts = []
    monkeypatch.setattr(rumps, "alert", lambda **kw: alerts.append(kw["message"]) or 1)
    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    app.rebuild_menu()
    _refuse_thread_starts(monkeypatch, "_rename_loop")
    app._rename_account("1", "a@x.com", "home")
    assert (app._renames_in_flight, app._rename_worker_running, app._rename_queue) == (0, False, [])
    _settle(app)
    assert alerts == ["Could not rename: can't start new thread"]
    assert getattr(app.switcher, "renames", []) == []
    items = _submenu(app, "Rename account").itemArray()
    assert all(not i.title().endswith("(saving…)") for i in items)  # usable again
    app._rename_account("1", "a@x.com", "home")  # a later rename works
    _settle(app)
    assert app.switcher.renames == [("set", "1", "home", "a@x.com", None)]
    quits, quit_alerts, took = _quit(app, monkeypatch)
    assert quits == [1] and quit_alerts == [] and took < 1.0


def test_a_read_back_that_cannot_start_stays_owed(app, monkeypatch):
    # The read owed after a change (here with a Refresh now's re-measure
    # already owed) finds no thread: nothing is stuck and nothing is lost;
    # the tick starts it once a thread can start.
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    source = _CountingSource(_snap(_entry("1", "a@x.com", active=True)))
    app._snapshot_source = source
    _refuse_thread_starts(monkeypatch, "_worker")
    app._refresh_again, app._fresh_again = True, True
    app._request_refresh()  # nothing escapes
    assert not app._refreshing  # no reading is in flight, so none blocks the next
    assert app._refresh_again and app._fresh_again  # the owed re-measure is still owed
    _tick_until_idle(app)
    assert [r.get("fresh") for r in source.reads] == [True]
    assert not app._refresh_again and not app._fresh_again


def test_an_owed_read_the_tick_cannot_start_stays_owed_across_ticks(app, monkeypatch):
    # The tick itself starts the owed read and finds no thread, tick after
    # tick: it never raises, nothing is in flight, the owed re-measure stays
    # owed, and once a thread can start exactly one fresh read runs.
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    source = _CountingSource(_snap(_entry("1", "a@x.com", active=True)))
    app._snapshot_source = source
    _refuse_thread_starts(monkeypatch, "_worker", times=3)
    app._refresh_again, app._fresh_again = True, True
    for _ in range(3):
        app.on_sync_tick(None)  # raises nothing
        assert not app._refreshing
        assert app._refresh_again and app._fresh_again
    assert source.reads == []
    _tick_until_idle(app)  # the fourth start succeeds
    assert [r.get("fresh") for r in source.reads] == [True]
    assert not app._refresh_again and not app._fresh_again


def test_quit_waits_for_a_pending_pause(app, monkeypatch):
    calls = []

    def slow_setter(num, disabled):
        time.sleep(1.0)
        calls.append((num, disabled))

    app.switcher.set_account_disabled = slow_setter
    _click_pause_on_the_first_row(app)
    quits, alerts, took = _quit(app, monkeypatch)
    assert calls == [("1", True)] and quits == [1] and alerts == []
    assert 0.5 < took < 3.5


def test_text_rows_say_held_with_the_countdown(app):
    app.settings.show_usage_bars = False
    app.snapshot = _held_snap()
    app.rebuild_menu()
    second = _account_items(app)[1]
    assert second.title().startswith("2  b@x.com  (held · 28m)  5h 10%")
    assert second.accessibilityTitle().startswith("2  b@x.com  (held · 28m)")


def test_text_rows_say_paused_without_a_hold(app):
    app.settings.show_usage_bars = False
    app.snapshot = _held_snap(holds={})
    app.rebuild_menu()
    assert _account_items(app)[1].title().startswith("2  b@x.com  (paused)  5h 10%")


def test_panels_say_held_from_the_snapshots_marker_read(app):
    app.snapshot = _held_snap()
    app.rebuild_menu()
    panels = [i.view().panel for i in _account_items(app)]
    assert [p.state_words for p in panels] == [("active",), ("held · 28m",)]


def test_the_in_place_redraw_takes_the_new_hold(app, on_screen):
    app.snapshot = _held_snap(holds={})
    app.rebuild_menu()
    _open(app)
    assert _account_items(app)[1].view().panel.state_words == ("paused",)
    assert app.apply_snapshot_in_place(_held_snap())
    assert _account_items(app)[1].view().panel.state_words == ("held · 28m",)
    _close(app)


def _sentinel_entry(num, email, note):
    """A row whose display usage is a sentinel's full note, as ``_adapt_snapshot`` builds it."""
    return (num, email, False, note, None, None, False, None)


@pytest.mark.parametrize("bars", [True, False])
def test_the_in_place_redraw_carries_the_rows_remedy_as_its_tooltip(app, on_screen, bars):
    # The row shows a sentinel's state; its remedy is the native item's
    # tooltip. Refresh now redraws the open menu in place, so the tooltip
    # must follow the new reading: the new remedy, or none once it recovers.
    from claude_swap.switcher import USAGE_RELOGIN_REQUIRED, USAGE_TOKEN_EXPIRED, sentinel_note

    expired = sentinel_note(USAGE_TOKEN_EXPIRED, "2")
    relogin = sentinel_note(USAGE_RELOGIN_REQUIRED, "2")
    assert "cswap login 2" in relogin and "cswap login" not in expired  # premise: two remedies
    app.settings.show_usage_bars = bars
    app.snapshot = _snap(_entry("1", "a@x.com", active=True), _sentinel_entry("2", "b@x.com", expired))
    app.rebuild_menu()
    _open(app)
    first, second = _account_items(app)
    assert (second.view() is not None) is bars
    assert second.toolTip() == expired  # premise: the rebuild attaches the remedy
    assert first.toolTip() is None
    assert app.apply_snapshot_in_place(
        _snap(_entry("1", "a@x.com", active=True), _sentinel_entry("2", "b@x.com", relogin))
    )
    assert _account_items(app) == [first, second]  # the same items, redrawn in place
    assert second.toolTip() == relogin
    assert app.apply_snapshot_in_place(_snap(_entry("1", "a@x.com", active=True), _entry("2", "b@x.com")))
    assert _account_items(app) == [first, second]
    assert second.toolTip() is None  # recovered: no remedy left to hover
    assert first.toolTip() is None
    _close(app)


def test_a_refresh_reads_the_guards_marker_into_the_snapshot(app, monkeypatch):
    # The real adaptation path, under this test's own home (conftest).
    from pathlib import Path

    marker = Path.home() / "Library" / "Logs" / "cswap-rotate.hold5h"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("2:b@x.com:2099-01-01T00:00:00+00:00\n", encoding="utf-8")

    class _Usage:
        last_good = {"five_hour": {"pct": 10.0}}
        sentinel = None
        fetched_at = None

    class _Acct:
        def __init__(self, number, email, is_active, disabled):
            self.number, self.email, self.is_active, self.disabled = number, email, is_active, disabled
            self.alias, self.org_uuid, self.usage = None, "", _Usage()
            self.login_expires_at = None

    class _Raw:
        accounts = [_Acct("1", "a@x.com", True, False), _Acct("2", "b@x.com", False, True)]

    class _Source:
        def take(self, **_kw):
            return _Raw()

    app._snapshot_source = _Source()
    app.refresh_async()
    _wait_idle(app)
    assert app.snapshot["holds"] == {"2": ("b@x.com", 4070908800.0, None)}
    app.settings.show_usage_bars = False
    app.rebuild_menu()
    assert "(held · " in _account_items(app)[1].title()


def _choose_rename(app, index):
    item = _submenu(app, "Rename account").itemArray()[index]
    item.target().callback_(item)


def _settle(app, timeout=5.0):
    """Tick until every rename worker has reported back (as the sync timer would)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.on_sync_tick(None)
        if not app._renames_in_flight and not getattr(app, "_toggles_in_flight", 0):
            app.on_sync_tick(None)
            return
        time.sleep(0.02)
    raise AssertionError("a store job never reported back")


def test_rename_prompt_is_prefilled_and_ok_stores_the_alias(app, window):
    app.snapshot = _snap(_entry_alias("1", "a@x.com", "work", active=True), _entry_alias("2", "b@x.com", None))
    app.rebuild_menu()
    window.answer = (1, "Home")
    _choose_rename(app, 0)
    assert window.made[0]["default_text"] == "work"
    _settle(app)  # the change shows on the next tick
    assert app.switcher.renames == [("set", "1", "Home", "a@x.com", None)]
    assert _account_items(app)[0].title().startswith("1  Home  (a@x.com)")  # as typed


def test_rename_prompt_for_an_account_without_alias_starts_empty(app, window):
    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    app.rebuild_menu()
    window.answer = (0, "ignored")
    _choose_rename(app, 0)
    assert window.made[0]["default_text"] == ""


def test_empty_name_clears_the_alias(app, window):
    app.snapshot = _snap(_entry_alias("1", "a@x.com", "work", active=True))
    app.rebuild_menu()
    window.answer = (1, "   ")
    _choose_rename(app, 0)
    _settle(app)
    assert app.switcher.renames == [("unset", "1", "a@x.com", None)]
    assert _account_items(app)[0].title().startswith("1  a@x.com  ")


def test_cancel_changes_nothing(app, window):
    app.snapshot = _snap(_entry_alias("1", "a@x.com", "work", active=True))
    app.rebuild_menu()
    window.answer = (0, "other")
    _choose_rename(app, 0)
    assert getattr(app.switcher, "renames", []) == []


def test_rejected_name_shows_the_stores_own_message(app, window, monkeypatch):
    from claude_swap.exceptions import ConfigError

    alerts = []
    monkeypatch.setattr(rumps, "alert", lambda **kw: alerts.append(kw) or 1)
    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True), _entry_alias("2", "b@x.com", "work"))
    app.rebuild_menu()
    app.switcher.rename_error = ConfigError("Alias 'work' is already used by account 2")
    window.answer = (1, "work")
    _choose_rename(app, 0)
    _settle(app)
    assert [a["message"] for a in alerts] == ["Alias 'work' is already used by account 2"]
    assert _account_items(app)[0].title().startswith("1  a@x.com  ")  # unchanged


# --- names only ---------------------------------------------------------------------

def test_names_only_shows_aliases_alone_in_rows_and_panels(app, monkeypatch):
    monkeypatch.setattr(app.settings, "save", lambda _p: None)
    app.snapshot = _snap(_entry_alias("1", "a@x.com", "work", active=True), _entry_alias("2", "b@x.com", None))
    app.on_toggle_names_only(None)
    assert app.settings.show_names_only is True
    items = _account_items(app)
    assert items[0].title().startswith("1  work  5h")
    assert items[1].title().startswith("2  b@x.com  5h")
    assert items[0].view().panel.title == "work"
    assert "a@x.com" in items[0].view().accessibilityLabel()
    app.settings.show_usage_bars = False
    app.rebuild_menu()
    assert _account_items(app)[0].title().startswith("1  work  5h")


def test_names_only_is_in_the_settings_menu(app):
    app.rebuild_menu()
    titles = [i.title() for i in _submenu(app, "Settings").itemArray()]
    assert "Show names only" in titles


def test_names_only_text_rows_still_name_the_email_to_assistive_tech(app, monkeypatch):
    # AXTitle (what assistive technology reads for a menu item) must carry the
    # email even when the visible row shows only the alias.
    monkeypatch.setattr(app.settings, "save", lambda _p: None)
    app.settings.show_usage_bars = False
    app.snapshot = _snap(_entry_alias("1", "a@x.com", "work", active=True), _entry_alias("2", "b@x.com", None))
    app.on_toggle_names_only(None)
    first, second = _account_items(app)
    assert first.title().startswith("1  work  5h")
    assert first.accessibilityTitle().startswith("1  work  (a@x.com)  5h")
    assert second.accessibilityTitle().startswith("2  b@x.com  5h")  # nothing hidden, nothing added
    app.on_toggle_names_only(None)  # off again: the plain title is the accessible name
    assert _account_items(app)[0].accessibilityTitle() == _account_items(app)[0].title()


def test_names_only_rows_keep_the_email_for_assistive_tech_after_a_text_fallback(app, monkeypatch):
    real = pv._set_item_view
    calls = []

    def flaky(nsitem, view):
        calls.append(nsitem)
        if len(calls) == 2:
            raise RuntimeError("setView failed")
        real(nsitem, view)

    monkeypatch.setattr(pv, "_set_item_view", flaky)
    app.settings.show_names_only = True
    app.snapshot = _snap(_entry_alias("1", "a@x.com", "work", active=True), _entry_alias("2", "b@x.com", "dev"))
    app.rebuild_menu()
    items = _account_items(app)
    assert all(i.view() is None for i in items)  # fell back to text rows
    assert items[1].accessibilityTitle().startswith("2  dev  (b@x.com)")


# --- rename: the account, off the main thread, not undone by a stale refresh --------

def test_rename_follows_the_account_after_a_swap(app, window):
    # The prompt showed slot 1 = a@x.com; before submit a swap moved it to slot 2.
    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True), _entry_alias("2", "b@x.com", None))
    app.rebuild_menu()
    app.switcher.rename_lands_in = "2"
    window.answer = (1, "home")
    _choose_rename(app, 0)
    app.snapshot = _snap(_entry_alias("1", "b@x.com", None), _entry_alias("2", "a@x.com", None, active=True))
    _settle(app)
    assert app.switcher.renames == [("set", "1", "home", "a@x.com", None)]  # pinned by email
    titles = [i.title() for i in _account_items(app)]
    assert titles[0].startswith("1  b@x.com  ")
    assert titles[1].startswith("2  home  (a@x.com)")


def test_rename_of_an_account_that_is_gone_is_cancelled(app, window, monkeypatch):
    from claude_swap.exceptions import AccountNotFoundError

    alerts = []
    monkeypatch.setattr(rumps, "alert", lambda **kw: alerts.append(kw) or 1)
    app.snapshot = _snap(_entry_alias("1", "a@x.com", "keep", active=True))
    app.rebuild_menu()
    app.switcher.rename_error = AccountNotFoundError("Account a@x.com is no longer in slot 1")
    window.answer = (1, "home")
    _choose_rename(app, 0)
    _settle(app)
    assert [a["message"] for a in alerts] == ["Account changed, rename cancelled"]
    assert _account_items(app)[0].title().startswith("1  keep  (a@x.com)")


def test_rename_never_blocks_the_main_thread(app, window, monkeypatch):
    from claude_swap.exceptions import LockError

    notes = []
    monkeypatch.setattr(rumps, "notification", lambda *a, **k: notes.append(a))
    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    app.rebuild_menu()
    app.switcher.rename_delay = 2.0
    app.switcher.rename_error = LockError("Failed to acquire lock - another instance may be running")
    window.answer = (1, "home")
    started = time.monotonic()
    _choose_rename(app, 0)
    assert time.monotonic() - started < 0.5  # the prompt closed and the menu is free
    assert notes == []  # nothing yet: the store is still busy
    _settle(app)
    assert notes == [("claude-swap", "Could not rename", "Another cswap process is busy, try again")]


def test_a_refresh_started_before_a_rename_cannot_undo_it(app, window, monkeypatch):
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    gate, calls = threading.Event(), []
    old = _snap(_entry_alias("1", "a@x.com", "old", active=True))
    fresh = _snap(_entry_alias("1", "a@x.com", "home", active=True))

    class Source:
        def take(self, **_kw):
            calls.append(1)
            if len(calls) == 1:
                gate.wait(5)  # an in-flight refresh, still reading the old roster
                return old
            return fresh

    app._snapshot_source = Source()
    app.snapshot = old
    app.rebuild_menu()
    app.refresh_async()  # 1. refresh starts
    window.answer = (1, "home")
    _choose_rename(app, 0)
    _settle(app)  # 2. the rename commits and shows
    assert app.snapshot["accounts"][0][5] == "home"
    gate.set()  # 3. the old refresh completes
    deadline = time.monotonic() + 5
    while app._refreshing and time.monotonic() < deadline:
        time.sleep(0.02)
    assert app.snapshot["accounts"][0][5] == "home"  # its stale result was discarded
    for _ in range(100):  # the follow-up refresh runs once, from the tick
        app.on_sync_tick(None)
        if len(calls) >= 2 and not app._refreshing:
            break
        time.sleep(0.02)
    app.on_sync_tick(None)
    assert len(calls) == 2
    assert _account_items(app)[0].title().startswith("1  home  (a@x.com)")


def test_follow_up_refresh_runs_even_if_the_in_flight_one_fails(app, window, monkeypatch):
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    gate, calls = threading.Event(), []
    fresh = _snap(_entry_alias("1", "a@x.com", "home", active=True))

    class Source:
        def take(self, **_kw):
            calls.append(1)
            if len(calls) == 1:
                gate.wait(5)
                raise RuntimeError("network down")  # the in-flight refresh fails
            return fresh

    app._snapshot_source = Source()
    app.snapshot = _snap(_entry_alias("1", "a@x.com", "old", active=True))
    app.rebuild_menu()
    app.refresh_async()
    window.answer = (1, "home")
    _choose_rename(app, 0)
    _settle(app)
    gate.set()
    for _ in range(150):
        app.on_sync_tick(None)
        if len(calls) >= 2 and not app._refreshing:
            break
        time.sleep(0.02)
    assert len(calls) == 2  # the store is still read back after the rename


def test_rename_pins_the_rows_organization_too(app, window):
    snap = _snap(_entry_alias("1", "a@x.com", None, active=True), _entry_alias("2", "a@x.com", None))
    snap["orgs"] = {"1": "org-a", "2": "org-b"}
    app.snapshot = snap
    app.rebuild_menu()
    window.answer = (1, "home")
    _choose_rename(app, 1)
    _settle(app)
    assert app.switcher.renames == [("set", "2", "home", "a@x.com", "org-b")]


# --- P2-3: compare-generation-and-publish is one step ----------------------------

def test_refresh_cannot_publish_between_its_check_and_a_rename(app, window, monkeypatch):
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    old = _snap(_entry_alias("1", "a@x.com", "old", active=True))

    class Source:
        def take(self, **_kw):
            return old

    gate, entered = threading.Event(), threading.Event()
    real_log = app._log_usage

    def gated_log(snap):
        # The worker has read the old roster and passed any early check.
        if threading.current_thread() is not threading.main_thread() and not entered.is_set():
            entered.set()
            gate.wait(5)
        real_log(snap)

    app._log_usage = gated_log
    app._snapshot_source = Source()
    app.snapshot = old
    app.rebuild_menu()
    app.refresh_async()
    assert entered.wait(5)
    window.answer = (1, "home")
    _choose_rename(app, 0)
    _settle(app)  # the rename commits while the refresh sits in _log_usage
    gate.set()
    deadline = time.monotonic() + 5
    while app._refreshing and time.monotonic() < deadline:
        time.sleep(0.02)
    assert app.snapshot["accounts"][0][5] == "home"


# --- P2-4: one rename at a time, in order -----------------------------------------

def test_renames_run_one_at_a_time_in_order(app):
    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    app.rebuild_menu()
    order = []
    real_set = app.switcher.set_alias

    def slow_set(num, name, **kw):
        order.append(("start", name))
        time.sleep(0.3 if name == "first" else 0.0)
        order.append(("end", name))
        return real_set(num, name, **kw)

    app.switcher.set_alias = slow_set
    app._rename_account("1", "a@x.com", "first")
    app._rename_account("1", "a@x.com", "second")
    _settle(app)
    assert order == [("start", "first"), ("end", "first"), ("start", "second"), ("end", "second")]
    assert app.snapshot["accounts"][0][5] == "second"


def test_rename_submenu_is_disabled_while_a_rename_is_saving(app, window):
    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True), _entry_alias("2", "b@x.com", None))
    app.rebuild_menu()
    app.switcher.rename_delay = 1.0
    window.answer = (1, "first")
    _choose_rename(app, 0)
    app.on_sync_tick(None)  # rebuilds with the rename pending
    items = _submenu(app, "Rename account").itemArray()
    assert all(not i.isEnabled() or i.action() is None for i in items)
    assert all(i.title().endswith(" (saving…)") for i in items)
    made_before = len(window.made)
    item = items[1]
    item.target().callback_(item) if item.action() else None  # a stale click
    app._make_rename("2", "b@x.com", None)(None)  # or a direct call: no prompt either
    assert len(window.made) == made_before
    _settle(app)
    items = _submenu(app, "Rename account").itemArray()
    assert all(i.action() is not None and not i.title().endswith("(saving…)") for i in items)


# --- P2-5: quitting with a rename pending ------------------------------------------

def _quit(app, monkeypatch):
    quits, alerts = [], []
    monkeypatch.setattr(rumps, "quit_application", lambda: quits.append(1))
    monkeypatch.setattr(rumps, "alert", lambda **kw: alerts.append(kw) or 1)
    started = time.monotonic()
    app.on_quit(None)
    return quits, alerts, time.monotonic() - started


def test_quit_waits_for_a_pending_rename_that_finishes(app, monkeypatch):
    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    app.switcher.rename_delay = 1.0
    app._rename_account("1", "a@x.com", "home")
    quits, alerts, took = _quit(app, monkeypatch)
    assert quits == [1] and alerts == []
    assert 0.5 < took < 3.5
    assert app.switcher.renames[-1][:3] == ("set", "1", "home")


def test_quit_warns_when_a_pending_rename_cannot_finish(app, monkeypatch):
    from claude_swap.locking import FileLock

    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    app.switcher.lock_file = app.switcher.backup_dir / ".lock"
    holder = FileLock(app.switcher.lock_file)  # another cswap process, busy past the quit
    assert holder.acquire()
    try:
        app._rename_account("1", "a@x.com", "home")
        quits, alerts, took = _quit(app, monkeypatch)
    finally:
        holder.release()
    assert quits == [1]
    assert [a["message"] for a in alerts] == ["Rename not saved: another cswap process was busy"]
    assert 2.5 < took < 4.5
    assert getattr(app.switcher, "renames", []) == []  # abandoned before the store was called


@pytest.fixture
def real_app(temp_home, tmp_path, monkeypatch):
    """The app over a real switcher and roster, so "saved" means on disk."""
    import json

    from claude_swap.switcher import ClaudeAccountSwitcher

    monkeypatch.setattr(rumps.rumps, "application_support", lambda _name: str(tmp_path))
    monkeypatch.setattr("claude_swap.snapshot_source.SnapshotSource", _NoFetch)
    monkeypatch.setattr(rumps, "notification", lambda *a, **k: None)
    switcher = ClaudeAccountSwitcher()
    switcher._setup_directories()
    switcher.sequence_file.write_text(json.dumps({
        "activeAccountNumber": 1, "lastUpdated": "t", "sequence": [1],
        "accounts": {"1": {"email": "a@x.com", "uuid": "u", "organizationUuid": "",
                           "organizationName": "", "added": "t"}},
    }))
    built = menubar.create_app(switcher)
    deadline = time.monotonic() + 5
    while built._refreshing and time.monotonic() < deadline:
        time.sleep(0.01)
    yield built, switcher
    built.refresh_timer.stop()
    built.sync_timer.stop()


def _alias_on_disk(switcher):
    import json

    return json.loads(switcher.sequence_file.read_text())["accounts"]["1"].get("alias")


def _lock_held_for(switcher, seconds):
    from claude_swap.locking import FileLock

    holder = FileLock(switcher.lock_file)
    assert holder.acquire()
    releaser = threading.Timer(seconds, holder.release)
    releaser.start()
    return releaser


def test_quit_abandons_a_rename_the_lock_holds_past_the_wait(real_app, monkeypatch):
    app, switcher = real_app
    releaser = _lock_held_for(switcher, 4.0)
    app._rename_account("1", "a@x.com", "home")
    _quits, alerts, _took = _quit(app, monkeypatch)
    releaser.join()
    time.sleep(0.5)  # past the release: a rename still alive would write now
    assert [a["message"] for a in alerts] == ["Rename not saved: another cswap process was busy"]
    assert _alias_on_disk(switcher) is None
    assert not app._renames_in_flight


def test_quit_keeps_a_rename_the_lock_lets_through_in_time(real_app, monkeypatch):
    app, switcher = real_app
    releaser = _lock_held_for(switcher, 1.0)
    app._rename_account("1", "a@x.com", "home")
    _quits, alerts, _took = _quit(app, monkeypatch)
    releaser.join()
    assert alerts == []
    assert _alias_on_disk(switcher) == "home"


def test_rename_after_a_swap_tags_the_row_with_the_same_organization(app, window):
    # Same email in two orgs. The prompt showed slot 1 = a@x.com in org-a; a
    # swap then put org-a's account in slot 2. The store renames org-a's
    # account and reports slot 2, but the menu still shows the old snapshot,
    # where slot 2 is org-b's account: the alias belongs on the org-a row.
    snap = _snap(_entry_alias("1", "a@x.com", None, active=True), _entry_alias("2", "a@x.com", None))
    snap["orgs"] = {"1": "org-a", "2": "org-b"}
    app.snapshot = snap
    app.rebuild_menu()
    app.switcher.rename_lands_in = "2"
    window.answer = (1, "home")
    _choose_rename(app, 0)
    _settle(app)
    assert app.switcher.renames == [("set", "1", "home", "a@x.com", "org-a")]
    titles = [i.title() for i in _account_items(app)]
    assert titles[0].startswith("1  home  (a@x.com)")
    assert titles[1].startswith("2  a@x.com  ")


def test_quit_right_after_a_rejected_rename_shows_the_rejection(app, monkeypatch):
    from claude_swap.exceptions import ValidationError

    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    app.switcher.rename_delay = 0.3  # still saving when Quit is chosen
    app.switcher.rename_error = ValidationError("Alias 'work' is already used by account 2")
    app._rename_account("1", "a@x.com", "work")
    quits, alerts, _took = _quit(app, monkeypatch)
    assert quits == [1]
    assert [a["message"] for a in alerts] == ["Alias 'work' is already used by account 2"]


def test_quit_before_the_tick_drained_a_finished_rejection_shows_it(app, monkeypatch):
    from claude_swap.exceptions import ValidationError

    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    app.switcher.rename_error = ValidationError("Alias 'work' is already used by account 2")
    app._rename_account("1", "a@x.com", "work")
    deadline = time.monotonic() + 5
    while app._renames_in_flight and time.monotonic() < deadline:
        time.sleep(0.02)  # finished, but no sync tick has run
    quits, alerts, _took = _quit(app, monkeypatch)
    assert quits == [1]
    assert [a["message"] for a in alerts] == ["Alias 'work' is already used by account 2"]


def test_rename_landing_between_the_refresh_check_and_publish_waits_for_it(app, monkeypatch):
    # The refresh worker's generation check and its publish are one step
    # under the snapshot lock: a rename cannot land in between.
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    old = _snap(_entry_alias("1", "a@x.com", "old", active=True))
    stored = _snap(_entry_alias("1", "a@x.com", "home", active=True))
    reads = []

    class Source:
        def take(self, **_kw):
            # First read predates the rename; later reads see it stored.
            reads.append(1)
            return old if len(reads) == 1 else stored

    holder = {"value": 0, "fired": False}

    def get_gen(self):
        value = holder["value"]
        if threading.current_thread() is not threading.main_thread() and not holder["fired"] \
                and threading.current_thread().name != "rename-helper":
            holder["fired"] = True
            helper = threading.Thread(
                target=app._apply_rename, args=("1", "a@x.com", None, "home"), name="rename-helper"
            )
            helper.start()
            helper.join(0.5)  # a rename tries to land right after the check read
        return value

    def set_gen(self, v):
        holder["value"] = v

    monkeypatch.setattr(type(app), "_snapshot_gen", property(get_gen, set_gen), raising=False)
    app._snapshot_source = Source()
    app.snapshot = old
    app.refresh_async()
    deadline = time.monotonic() + 5
    while (app._refreshing or app.snapshot["accounts"][0][5] != "home") and time.monotonic() < deadline:
        time.sleep(0.02)
    assert holder["fired"]
    assert app.snapshot["accounts"][0][5] == "home"


def test_rename_submenu_is_usable_again_after_a_failed_rename(app, window, monkeypatch):
    from claude_swap.exceptions import ValidationError

    monkeypatch.setattr(rumps, "alert", lambda **kw: 1)
    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    app.rebuild_menu()
    app.switcher.rename_error = ValidationError("alias 'x@y' may only contain letters")
    app.switcher.rename_delay = 0.3
    window.answer = (1, "x@y")
    _choose_rename(app, 0)
    app.on_sync_tick(None)  # rebuilt while saving
    assert all(i.title().endswith("(saving…)") for i in _submenu(app, "Rename account").itemArray())
    _settle(app)  # the failure comes back: nothing else would rebuild the menu
    items = _submenu(app, "Rename account").itemArray()
    assert all(i.action() is not None and not i.title().endswith("(saving…)") for i in items)


def test_a_quit_during_the_lock_check_still_abandons(app, monkeypatch):
    # Quit gives up on the rename in the moment the lock is found free:
    # the rename must not go on to the store.
    from claude_swap.locking import FileLock

    app.switcher.lock_file = app.switcher.backup_dir / ".lock"
    real_acquire = FileLock.acquire

    def acquire(self, timeout=None):
        got = real_acquire(self, timeout)
        app._renames_abandoned = True
        return got

    monkeypatch.setattr(FileLock, "acquire", acquire)
    outcome = app._run_rename("1", "a@x.com", "home", None)
    assert outcome == ("abandoned",)
    assert getattr(app.switcher, "renames", []) == []


def test_an_unwritable_lock_file_fails_the_rename_and_frees_the_menu(app, window, monkeypatch):
    import os

    alerts = []
    monkeypatch.setattr(rumps, "alert", lambda **kw: alerts.append(kw) or 1)
    lock = app.switcher.backup_dir / ".lock"
    lock.write_text("")
    os.chmod(lock, 0o444)  # opening it for writing raises PermissionError
    app.switcher.lock_file = lock
    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    app.rebuild_menu()
    window.answer = (1, "home")
    _choose_rename(app, 0)
    _settle(app)
    assert [a["message"] for a in alerts] == [
        f"Could not rename: [Errno 13] Permission denied: '{lock}'"
    ]
    items = _submenu(app, "Rename account").itemArray()
    assert all(i.action() is not None and not i.title().endswith("(saving…)") for i in items)
    quits, quit_alerts, took = _quit(app, monkeypatch)
    assert quits == [1] and quit_alerts == [] and took < 1.0


def test_a_probe_that_fails_once_fails_only_that_rename(app, monkeypatch):
    from claude_swap.locking import FileLock

    alerts = []
    monkeypatch.setattr(rumps, "alert", lambda **kw: alerts.append(kw) or 1)
    app.switcher.lock_file = app.switcher.backup_dir / ".lock"
    real_acquire = FileLock.acquire
    calls = []

    def acquire(self, timeout=None):
        calls.append(1)
        if len(calls) == 1:
            raise OSError(5, "Input/output error")
        return real_acquire(self, timeout)

    monkeypatch.setattr(FileLock, "acquire", acquire)
    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    app._rename_account("1", "a@x.com", "home")
    app._rename_account("1", "a@x.com", "work")
    _settle(app)
    assert [a["message"] for a in alerts] == ["Could not rename: [Errno 5] Input/output error"]
    assert [r[:3] for r in app.switcher.renames] == [("set", "1", "work")]
    assert not app._renames_in_flight


def test_the_prompt_keeps_a_capitalised_name(real_app):
    # Owner report: "I cannot capitalise the first letter of the name".
    app, switcher = real_app
    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    app._rename_account("1", "a@x.com", "Personal")
    _settle(app)
    assert _alias_on_disk(switcher) == "Personal"
    assert _account_items(app)[0].title().startswith("1  Personal  (a@x.com)")


def test_a_name_with_a_space_is_refused_with_the_reason(app, window, monkeypatch):
    alerts = []
    monkeypatch.setattr(rumps, "alert", lambda **kw: alerts.append(kw) or 1)
    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    app.rebuild_menu()
    window.answer = (1, "My Work")
    _choose_rename(app, 0)
    _settle(app)
    assert [a["message"] for a in alerts] == [
        "Names cannot contain spaces (they are used on the command line); use - or _"
    ]
    assert getattr(app.switcher, "renames", []) == []



def test_the_prompt_drops_invisible_characters(app, window):
    # Owner report: "Personal" was refused; the text carried a zero width space.
    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    app.rebuild_menu()
    window.answer = (1, "Personal\u200b")
    _choose_rename(app, 0)
    _settle(app)
    assert app.switcher.renames == [("set", "1", "Personal", "a@x.com", None)]


def test_the_prompt_turns_off_text_substitutions():
    # Replacement, correction, completion and inline prediction can all put
    # text into the field that the user did not type.
    AppKit.NSApplication.sharedApplication()
    prompt = rumps.Window(title="t", message="m", default_text="", ok="OK", dimensions=(320, 24))
    menubar.plain_text_entry(prompt)
    field, win = prompt._textfield, prompt._alert.window()
    win.makeFirstResponder_(field)
    editor = win.fieldEditor_forObject_(False, field)
    assert not editor.isAutomaticTextReplacementEnabled()
    assert not editor.isAutomaticSpellingCorrectionEnabled()
    assert not editor.isAutomaticTextCompletionEnabled()
    assert not editor.isAutomaticQuoteSubstitutionEnabled()
    assert not editor.isAutomaticDashSubstitutionEnabled()
    if editor.respondsToSelector_("inlinePredictionType"):  # macOS 14 and later
        assert editor.inlinePredictionType() == AppKit.NSTextInputTraitTypeNo



def test_the_rename_prompt_is_a_plain_text_entry(app, monkeypatch):
    AppKit.NSApplication.sharedApplication()
    shown = []

    def run(self):
        shown.append(self)
        return rumps.rumps.Response(0, "")  # cancelled

    monkeypatch.setattr(rumps.rumps.Window, "run", run)
    app.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    app.rebuild_menu()
    _choose_rename(app, 0)
    (prompt,) = shown
    field, win = prompt._textfield, prompt._alert.window()
    win.makeFirstResponder_(field)
    editor = win.fieldEditor_forObject_(False, field)
    assert not editor.isAutomaticTextReplacementEnabled()
    if editor.respondsToSelector_("inlinePredictionType"):  # macOS 14 and later
        assert editor.inlinePredictionType() == AppKit.NSTextInputTraitTypeNo


@pytest.mark.parametrize("missing", ["editor", "window"])
def test_a_prompt_without_a_field_editor_still_opens(missing):
    # A nil editor (or window) leaves the field as it is: the prompt must open.
    class Window:
        def fieldEditor_forObject_(self, create, field):
            return None

    class Alert:
        def window(self):
            return None if missing == "window" else Window()

    class Prompt:
        _textfield = object()
        _alert = Alert()

    menubar.plain_text_entry(Prompt())  # returns without raising


# --- Refresh now: re-measure and redraw while the menu stays open --------------------
#
# An open menu runs the main run loop in the event-tracking mode, where the
# rumps timers (the sync tick included) never fire. _pump runs it in that mode
# only, so anything that lands here landed while a menu would be open.

def _pump(until, timeout=5.0):
    # The running app always has its NSApplication (``menubar.run`` makes it
    # before the app), and that is what makes event tracking one of the
    # common modes. rumps only makes it in App.run, which tests never call.
    AppKit.NSApplication.sharedApplication()
    deadline = time.monotonic() + timeout
    while not until() and time.monotonic() < deadline:
        AppKit.NSRunLoop.currentRunLoop().runMode_beforeDate_(
            AppKit.NSEventTrackingRunLoopMode, AppKit.NSDate.dateWithTimeIntervalSinceNow_(0.02)
        )
    return until()


def _refresh_item(app):
    (item,) = [i for i in app.menu._menu.itemArray() if i.title() == "Refresh now"]
    return item


def _row(app):
    return _refresh_item(app).view()


def _pcts(app):
    return [i.view().panel.rows[0].pct_text for i in _account_items(app)]


class _Source:
    """Records every take's arguments; answers with ``answers`` in turn (the last repeats)."""

    def __init__(self, *answers, gate=None):
        self.answers = list(answers)
        self.takes = []
        self.plan_refreshes = 0
        self.gate = gate  # held by the first take, as a slow read would be

    def take(self, **kw):
        self.takes.append(kw)
        if self.gate is not None and len(self.takes) == 1:
            self.gate.wait(5)
        answer = self.answers[min(len(self.takes), len(self.answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def refresh_plans(self):
        # The worker calls it after a store-only read, as SnapshotSource has it.
        self.plan_refreshes += 1


def _wait_idle(app, timeout=5.0):
    deadline = time.monotonic() + timeout
    while app._refreshing and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not app._refreshing


_BEFORE = _snap(_entry("1", "a@x.com", active=True, pct=10.0), _entry("2", "b@x.com", pct=20.0))
_AFTER = _snap(_entry("1", "a@x.com", active=True, pct=55.0), _entry("2", "b@x.com", pct=66.0))


@pytest.fixture
def shown(app, monkeypatch):
    """The app showing _BEFORE in an open menu; returns a function that installs a source."""
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    app.snapshot = _BEFORE
    app.rebuild_menu()

    def use(source):
        app._snapshot_source = source
        _open(app)
        return source

    return use


def test_refresh_now_is_a_row_view_that_remembers_a_refresh_in_flight(app):
    app.rebuild_menu()
    row = _row(app)
    assert isinstance(row, pv.CswapRefreshRowView) and not row.busy
    app._press_pending = True  # a press still waiting for its reading
    app.rebuild_menu()
    assert _row(app).busy


def test_refresh_now_re_measures_and_redraws_the_open_menu_in_place(app, shown, on_screen, monkeypatch):
    cancelled = []
    monkeypatch.setattr(pv, "_cancel_tracking", lambda menu: cancelled.append(menu))
    source = shown(_Source(_AFTER))
    items = list(app.menu._menu.itemArray())
    views = [i.view() for i in _account_items(app)]
    assert _row(app).accessibilityPerformPress()
    assert cancelled == []  # the menu stays open
    assert _row(app).busy  # "Refreshing…"
    assert _pump(lambda: not _row(app).busy)
    assert source.takes == [{"full": True, "store_only": False, "fresh": True}]
    assert list(app.menu._menu.itemArray()) == items  # nothing swapped under the pointer
    assert [i.view() for i in _account_items(app)] == views  # the same views, redrawn
    assert _pcts(app) == ["55%", "66%"]
    assert app.title == menubar.format_title("a@x.com", _AFTER["active_usage"], app.settings)
    # The full rebuild still runs once the menu closes, from the same snapshot.
    _close(app)
    app.on_sync_tick(None)
    assert _pcts(app) == ["55%", "66%"]
    assert app.snapshot is _AFTER


def test_refresh_now_by_mouse_keeps_tracking(app, shown, on_screen, monkeypatch):
    cancelled = []
    monkeypatch.setattr(pv, "_cancel_tracking", lambda menu: cancelled.append(menu))
    shown(_Source(_AFTER))
    row = _row(app)
    row.force_highlight = True
    b = row.bounds()
    event = AppKit.NSEvent.mouseEventWithType_location_modifierFlags_timestamp_windowNumber_context_eventNumber_clickCount_pressure_(
        AppKit.NSEventTypeLeftMouseUp, (b.size.width / 2, b.size.height / 2), 0, 0, 0, None, 0, 1, 0.0
    )
    row.mouseUp_(event)
    assert _pump(lambda: _pcts(app) == ["55%", "66%"])
    assert cancelled == []
    assert app._menu_open


def test_refresh_now_waits_for_the_close_when_an_account_was_added(app, shown, on_screen):
    grown = _snap(
        _entry("1", "a@x.com", active=True, pct=55.0), _entry("2", "b@x.com", pct=66.0), _entry("3", "c@x.com"),
    )
    shown(_Source(grown))
    items = list(app.menu._menu.itemArray())
    old_title = app.title
    assert _row(app).accessibilityPerformPress()
    assert _pump(lambda: not _row(app).busy)  # the row comes back either way
    assert list(app.menu._menu.itemArray()) == items
    assert _pcts(app) == ["10%", "20%"]  # left alone: a rebuild would move rows under the pointer
    assert app.title == old_title
    _close(app)
    app.on_sync_tick(None)
    assert [_title_num(i) for i in _account_items(app)] == ["1", "2", "3"]


def test_refresh_now_waits_for_the_close_when_a_panel_changed_height(app, shown, on_screen):
    taller = {"five_hour": {"pct": 66.0}, "seven_day": {"pct": 70.0}}  # a second bar row
    grown = _snap(
        _entry("1", "a@x.com", active=True, pct=55.0),
        ("2", "b@x.com", False, taller, taller, None, False, None),
    )
    shown(_Source(grown))
    assert _row(app).accessibilityPerformPress()
    assert _pump(lambda: not _row(app).busy)
    assert _pcts(app) == ["10%", "20%"]
    assert app._rebuild_pending
    _close(app)
    app.on_sync_tick(None)
    assert [len(i.view().panel.rows) for i in _account_items(app)] == [1, 2]


def test_a_failed_refresh_gives_the_row_back(app, shown, on_screen):
    source = shown(_Source(RuntimeError("network down")))
    assert _row(app).accessibilityPerformPress()
    assert _pump(lambda: not _row(app).busy)
    assert len(source.takes) == 1
    assert _pcts(app) == ["10%", "20%"]  # the last good reading stays
    assert not app._press_pending
    assert _row(app).accessibilityPerformPress()  # and it can be pressed again


def test_refresh_now_during_a_timer_refresh_re_measures_right_after_it(app, shown, on_screen):
    gate = threading.Event()
    middle = _snap(_entry("1", "a@x.com", active=True, pct=30.0), _entry("2", "b@x.com", pct=40.0))
    source = shown(_Source(middle, _AFTER, gate=gate))
    app.on_refresh_tick(None)  # a timer read is in flight
    assert app._refreshing
    assert _row(app).accessibilityPerformPress()
    gate.set()
    assert _pump(lambda: not _row(app).busy)
    assert [t["fresh"] for t in source.takes] == [False, True]
    assert _pcts(app) == ["55%", "66%"]


def test_refresh_now_during_a_refresh_with_the_menu_closed_still_re_measures(app, monkeypatch):
    # Closed menu: no hop needed, the sync tick runs the owed fresh read.
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    gate = threading.Event()
    source = _Source(_BEFORE, _AFTER, gate=gate)
    app._snapshot_source = source
    app.refresh_async()
    app.on_refresh_pressed()
    gate.set()
    deadline = time.monotonic() + 5
    while (len(source.takes) < 2 or app._refreshing or app._press_pending) and time.monotonic() < deadline:
        app.on_sync_tick(None)
        time.sleep(0.02)
    assert [t["fresh"] for t in source.takes] == [False, True]
    assert not app._press_pending
    assert not _row(app).busy


def test_refresh_now_finishing_after_the_menu_closed_rebuilds_as_before(app, shown, on_screen):
    gate = threading.Event()
    shown(_Source(_AFTER, gate=gate))
    views = [i.view() for i in _account_items(app)]
    assert _row(app).accessibilityPerformPress()
    _close(app)
    gate.set()
    assert _pump(lambda: not app._press_pending)
    assert [v.panel.rows[0].pct_text for v in views] == ["10%", "20%"]  # nothing in place
    app.on_sync_tick(None)  # the tick rebuilds, as it always has
    assert _pcts(app) == ["55%", "66%"]
    assert not _row(app).busy


def test_text_rows_update_in_place_when_the_bars_are_off(app, shown, on_screen):
    app.settings.show_usage_bars = False
    app.rebuild_menu()
    shown(_Source(_AFTER))
    items = list(app.menu._menu.itemArray())
    assert _row(app).accessibilityPerformPress()
    assert _pump(lambda: not _row(app).busy)
    assert list(app.menu._menu.itemArray()) == items
    titles = [i.title() for i in _account_items(app)]
    assert titles[0].startswith("1  a@x.com  5h 55%") and titles[1].startswith("2  b@x.com  5h 66%")
    assert [i.state() for i in _account_items(app)] == [1, 0]


def test_the_timer_refresh_is_not_fresh(app, monkeypatch):
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    source = _Source(_BEFORE)
    app._snapshot_source = source
    app.on_refresh_tick(None)
    _wait_idle(app)
    assert source.takes == [{"full": False, "store_only": False, "fresh": False}]


@pytest.mark.parametrize(
    ("method", "upstream_positional", "fork_keyword_only"),
    [
        ("_worker", ["full"], {"generation", "fresh"}),
        ("refresh_async", ["full"], {"fresh"}),
        ("_health", [], {"snap"}),
        ("_disable_menu", ["rumps"], {"snap"}),
        ("_remove_menu", ["rumps"], {"snap"}),
    ],
)
def test_the_workers_fork_parameters_are_keyword_only_after_upstreams(
    app, method, upstream_positional, fork_keyword_only
):
    # The rule test_switcher.py pins for the fork's other added parameters, for
    # the worker and the app's other widened methods: each takes upstream's own
    # by position, and a parameter upstream adds later cannot slide into a fork
    # slot.
    import inspect

    params = inspect.signature(getattr(app, method)).parameters.values()
    assert [p.name for p in params if p.kind is p.POSITIONAL_OR_KEYWORD] == upstream_positional
    assert {p.name for p in params if p.kind is p.KEYWORD_ONLY} == fork_keyword_only


def test_refresh_now_re_measures_even_with_the_engine_on(app, monkeypatch):
    # The hosted engine paces its own reads, so the display reads the store
    # alone; an explicit Refresh now still re-measures.
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    source = _Source(_BEFORE)
    app._snapshot_source = source
    monkeypatch.setattr(app, "_engine", object())
    app.on_refresh_tick(None)
    _wait_idle(app)
    assert source.plan_refreshes == 1  # the store-only read refreshed them
    app.on_refresh_pressed()
    _wait_idle(app)
    assert source.takes == [
        {"full": False, "store_only": True, "fresh": False},
        {"full": True, "store_only": False, "fresh": True},
    ]
    assert source.plan_refreshes == 1  # and the fresh read did not


def test_a_second_press_while_refreshing_reads_once(app, monkeypatch):
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    gate = threading.Event()
    source = _Source(_BEFORE, gate=gate)
    app._snapshot_source = source
    app.on_refresh_pressed()
    app.on_refresh_pressed()
    gate.set()
    _wait_idle(app)
    assert len(source.takes) == 1


def test_the_text_fallback_row_also_re_measures(app, monkeypatch):
    # Without the row view (it failed to build), Refresh now is the native
    # item again: it closes the menu as before, and still re-measures.
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)

    def fails(**_kw):
        raise RuntimeError("no view")

    monkeypatch.setattr(pv, "make_refresh_row_view", fails)
    app.rebuild_menu()
    item = _refresh_item(app)
    assert item.view() is None
    source = _Source(_BEFORE)
    app._snapshot_source = source
    item.target().callback_(item)
    _wait_idle(app)
    assert source.takes == [{"full": True, "store_only": False, "fresh": True}]


def test_the_reading_reports_back_through_the_common_modes_hop(app, shown, on_screen, monkeypatch):
    # The sync tick cannot run while the menu is open: the worker's end must
    # come back through the hop queued in the common modes.
    hops = []
    real = pv.call_on_main

    def spy(fn):
        hops.append(threading.current_thread() is threading.main_thread())
        real(fn)

    monkeypatch.setattr(pv, "call_on_main", spy)
    shown(_Source(_AFTER))
    assert _row(app).accessibilityPerformPress()
    assert _pump(lambda: not _row(app).busy)
    assert hops == [False]  # once, from the worker thread


# --- a repaint that fails must not strand the reading the press is owed --------------

def _repaint_fails_first(app, monkeypatch):
    """The first in-place repaint raises; later ones run for real."""
    real, calls = app.apply_snapshot_in_place, []

    def flaky(snap):
        calls.append(snap)
        if len(calls) == 1:
            raise RuntimeError("repaint failed")
        return real(snap)

    monkeypatch.setattr(app, "apply_snapshot_in_place", flaky)
    return calls


def test_a_failed_repaint_still_runs_the_fresh_read_the_press_is_owed(app, shown, on_screen, monkeypatch):
    # Pressed while a timer read ran: that read's repaint raises. The fresh
    # read is still started now, while the menu tracks (no timer would ever
    # start it), and the row says Refreshing… until it answers.
    timer_read, fresh_read = threading.Event(), threading.Event()
    middle = _snap(_entry("1", "a@x.com", active=True, pct=30.0), _entry("2", "b@x.com", pct=40.0))
    takes = []

    class Source:
        def take(self, **kw):
            takes.append(kw)
            if len(takes) == 1:
                timer_read.wait(5)
                return middle
            fresh_read.wait(5)
            return _AFTER

    shown(Source())
    repaints = _repaint_fails_first(app, monkeypatch)
    app.on_refresh_tick(None)  # a timer read is in flight
    assert _row(app).accessibilityPerformPress()
    timer_read.set()
    assert _pump(lambda: len(takes) == 2)  # the owed read started despite the failure
    assert [t["fresh"] for t in takes] == [False, True]
    assert len(repaints) == 1  # the timer read's repaint, which raised
    _pump(lambda: False, timeout=0.3)  # meanwhile the menu goes on tracking
    assert _row(app).busy and app._press_pending  # still Refreshing…
    fresh_read.set()
    assert _pump(lambda: not _row(app).busy)
    assert len(repaints) == 2
    assert _pcts(app) == ["55%", "66%"]  # the final reading is drawn
    assert not app._refreshing and not app._press_pending


def test_a_failed_repaint_with_no_read_owed_gives_the_row_back(app, shown, on_screen, monkeypatch, caplog):
    source = shown(_Source(_AFTER))

    def fails(_snap):
        raise RuntimeError("repaint failed")

    monkeypatch.setattr(app, "apply_snapshot_in_place", fails)
    with caplog.at_level(logging.DEBUG, logger="claude-swap"):
        assert _row(app).accessibilityPerformPress()
        assert _pump(lambda: not _row(app).busy)
    assert len(source.takes) == 1  # nothing else was started
    assert not app._refreshing and not app._press_pending
    assert any(r.exc_info and "repaint failed" in str(r.exc_info[1]) for r in caplog.records)
    assert app._rebuild_pending  # today's way: rebuilt once the menu closes
    _close(app)
    app.on_sync_tick(None)
    assert _pcts(app) == ["55%", "66%"]


def test_an_owed_read_that_cannot_start_gives_the_row_back(app, shown, on_screen, monkeypatch):
    # The fresh read owed to a press fails to start (no thread): the row
    # comes back, and the in-flight flag does not stay set and block the
    # next reading.
    gate = threading.Event()
    source = shown(_Source(_BEFORE, _AFTER, gate=gate))
    app.on_refresh_tick(None)  # a timer read is in flight
    assert _row(app).accessibilityPerformPress()
    real, starts = app.refresh_async, []

    def cannot_start(full=False, *, fresh=False):
        starts.append(fresh)
        if len(starts) == 1:
            app._refreshing = True  # refresh_async sets it before starting its thread
            raise RuntimeError("can't start new thread")
        return real(full=full, fresh=fresh)

    monkeypatch.setattr(app, "refresh_async", cannot_start)
    gate.set()
    assert _pump(lambda: not _row(app).busy)
    assert starts == [True]
    assert not app._refreshing and not app._press_pending
    assert _row(app).accessibilityPerformPress()  # a later press reads again
    assert _pump(lambda: not _row(app).busy)
    assert starts == [True, True]
    assert [t["fresh"] for t in source.takes] == [False, True]
    assert _pcts(app) == ["55%", "66%"]


def test_an_owed_read_that_finishes_at_once_is_still_drawn(app, shown, on_screen, monkeypatch):
    # The owed fresh read can finish before the code that started it looks
    # again. Its answer must still be drawn and only then the row come back.
    gate = threading.Event()
    middle = _snap(_entry("1", "a@x.com", active=True, pct=30.0), _entry("2", "b@x.com", pct=40.0))
    shown(_Source(middle, _AFTER, gate=gate))
    app.on_refresh_tick(None)  # a timer read is in flight
    assert _row(app).accessibilityPerformPress()
    real = app.refresh_async

    def and_let_it_finish(full=False, *, fresh=False):
        real(full=full, fresh=fresh)
        deadline = time.monotonic() + 5
        while fresh and app._refreshing and time.monotonic() < deadline:
            time.sleep(0.01)  # the owed read is done before its starter goes on

    monkeypatch.setattr(app, "refresh_async", and_let_it_finish)
    gate.set()
    assert _pump(lambda: not _row(app).busy)
    _pump(lambda: False, timeout=0.3)  # let any late report land
    assert _pcts(app) == ["55%", "66%"]
    assert not app._press_pending


# --- the snapshot worker's log lines ---------------------------------------------
#
# A failed or stalled read keeps the previous snapshot on screen; the log is
# the only place that says so. WARNING, rate-limited, and nothing from the
# exception's message: its class, where it was raised, an integer status.


class _Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def _warnings(caplog):
    return [
        r.getMessage() for r in caplog.records
        if r.name == "claude-swap" and r.levelno == logging.WARNING
    ]


def test_a_failed_read_reaches_the_log_once_without_its_message(app, caplog):
    import uuid

    secret = "s3cr3t-" + uuid.uuid4().hex  # built at run time
    caplog.set_level(logging.DEBUG, logger="claude-swap")
    # A fresh log: the app's own startup read (which fails here, as tests
    # never fetch) already opened a window.
    app._snapshot_log = menubar.SnapshotLog(app.switcher._logger, clock=_Clock())

    class _Failing:
        def take(self, **_kw):
            raise RuntimeError(f"usage fetch failed with refreshToken={secret}")

    app._snapshot_source = _Failing()
    for _ in range(3):  # three reads inside one window are one line
        app.refresh_async()
        _wait_idle(app)
    (line,) = _warnings(caplog)
    # The innermost frame inside the package: this fake source lives outside
    # it, so that is the worker's snapshot step (``_take_worker_snapshot``,
    # which makes the call); the frames go all the way down.
    assert line.startswith("menubar snapshot failed: RuntimeError at menubar.py:")
    assert line.endswith(" in _take_worker_snapshot")
    (frames,) = [
        r.getMessage() for r in caplog.records
        if r.name == "claude-swap" and r.levelno == logging.DEBUG
        and r.getMessage().startswith("menubar snapshot failure frames")
    ]
    assert frames.endswith(" in take")
    assert secret not in caplog.text and "usage fetch failed" not in caplog.text


def test_a_slow_read_logs_its_duration(app, caplog, monkeypatch):
    caplog.set_level(logging.WARNING, logger="claude-swap")
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    clock = _Clock()
    app._snapshot_log = menubar.SnapshotLog(app.switcher._logger, clock=clock)

    class _Slow:
        def take(self, **_kw):
            clock.now += 452.0  # a read that waited on a lock for minutes
            return _snap(_entry("1", "a@x.com", active=True))

    app._snapshot_source = _Slow()
    app.refresh_async()
    _wait_idle(app)
    assert _warnings(caplog) == ["menubar snapshot took 452s (over 60s)"]


def test_a_slow_failed_read_logs_both_its_duration_and_its_failure(app, caplog):
    caplog.set_level(logging.WARNING, logger="claude-swap")
    clock = _Clock()
    app._snapshot_log = menubar.SnapshotLog(app.switcher._logger, clock=clock)

    class _SlowFailing:
        def take(self, **_kw):
            clock.now += 75.0
            raise TimeoutError("lock stayed busy")

    app._snapshot_source = _SlowFailing()
    app.refresh_async()
    _wait_idle(app)
    lines = _warnings(caplog)
    assert len(lines) == 2
    assert "menubar snapshot took 75s (over 60s)" in lines
    assert any(m.startswith("menubar snapshot failed: TimeoutError at ") for m in lines)
    assert "lock stayed busy" not in " ".join(lines)


# --- the Codex block -----------------------------------------------------------------

from claude_swap import codex_usage as cu  # noqa: E402
from claude_swap import menubar_panel as mp  # noqa: E402


def _codex_state(pct=56.0, credits=2, windows=None, reading=True):
    now = time.time()
    if not reading:
        return cu.CodexState(True, None, credits, None if credits is None else now - 60, None)
    windows = windows or (cu.CodexWindow("7d", pct, 10080, now + 2 * 86400),)
    found = cu.CodexReading(tuple(windows), "pro", now - 9, "rollout")
    return cu.CodexState(True, found, credits, None if credits is None else now - 60, None)


class _FakeCodex:
    """Stands in for CodexMonitor: records requests; ``finish`` plays the worker's end."""

    def __init__(self, state):
        self.state = state
        self.requests = []
        self.on_done = None

    def request(self, manual=False, on_done=None):
        self.requests.append(manual)
        if on_done is not None:
            self.on_done = on_done

    def finish(self, state):
        self.state = state  # published before the callback, as the monitor does
        self.on_done(state)

    closed: list = []

    def close(self, timeout=2.0):
        self.closed = self.closed + [timeout]
        return True

    def kill_child(self):
        return False


@pytest.fixture
def codex():
    return _FakeCodex(_codex_state())


@pytest.fixture
def capp(tmp_path, monkeypatch, codex):
    """The app with a Codex monitor stand-in that has a reading."""
    monkeypatch.setattr(rumps.rumps, "application_support", lambda _name: str(tmp_path))
    monkeypatch.setattr("claude_swap.snapshot_source.SnapshotSource", _NoFetch)
    monkeypatch.setattr(rumps, "notification", lambda *a, **k: None)
    monkeypatch.setattr(rumps, "alert", lambda *a, **k: 1)
    built = menubar.create_app(_FakeSwitcher(tmp_path), codex_monitor=codex)
    deadline = time.monotonic() + 5
    while built._refreshing and time.monotonic() < deadline:
        time.sleep(0.01)
    yield built
    built.refresh_timer.stop()
    built.sync_timer.stop()


@pytest.fixture
def cshown(capp, monkeypatch):
    """``shown`` for the app with a Codex block: _BEFORE in an open menu."""
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    capp.snapshot = _BEFORE
    capp.rebuild_menu()

    def use(source):
        capp._snapshot_source = source
        _open(capp)
        return source

    return use


def test_bottom_order_refresh_settings_quit(app):
    app.rebuild_menu()
    assert _root_titles(app)[-3:] == ["Refresh now", "Settings", "Quit"]


def test_the_default_app_finds_no_codex_in_tests(app, tmp_path):
    # conftest empties the binary search and HOME is a throwaway folder: the
    # app built without a stand-in sees no Codex at all and launches nothing.
    from pathlib import Path

    assert app._codex.binary is None
    assert app._codex.state.present is False
    assert app._codex.sessions_dir == Path.home() / ".codex" / "sessions"
    assert app._codex.budget.path == tmp_path / "menubar_codex_launches.json"
    app.snapshot = _snap(_entry("1", "a@x.com", active=True))
    app.rebuild_menu()
    assert [_title_num(i) for i in _account_items(app)] == ["1"]


def test_codex_row_after_accounts_when_present(capp, codex):
    assert codex.requests == [False]  # the first read, right after the first refresh
    capp.snapshot = _snap(_entry("1", "a@x.com", active=True), _entry("2", "b@x.com"))
    capp.rebuild_menu()
    items = _account_items(capp)
    assert [i.view().panel.num for i in items] == ["1", "2", "codex"]
    last = items[-1]
    assert last.title().startswith("Codex · 7d 56% · UR 2")
    assert last.action() is None and last.state() == 0  # not a switch
    assert last.view().panel.kind == "codex" and last.view().is_last
    assert not items[1].view().is_last  # the last account now has its rule
    assert capp.title.endswith(" · Codex 56%")  # the row keeps its UR; the title does not


def test_codex_row_is_also_a_text_row(capp):
    capp.settings.show_usage_bars = False
    capp.snapshot = _snap(_entry("1", "a@x.com", active=True))
    capp.rebuild_menu()
    first, last = _account_items(capp)
    assert last.view() is None
    assert last.title().startswith("Codex · 7d 56% · UR 2 · ")
    assert last.action() is None and last.state() == 0
    assert last.accessibilityTitle().startswith("Codex, pro, ")


def test_codex_row_without_accounts(capp):
    capp.snapshot = _snap()
    capp.rebuild_menu()
    titles = [i.title() for i in _account_items(capp)]
    assert titles[0] == "No managed accounts" and titles[1].startswith("Codex")


def test_codex_row_hidden_when_absent_or_setting_off(capp, codex, monkeypatch):
    monkeypatch.setattr(capp.settings, "save", lambda _p: None)
    capp.snapshot = _snap(_entry("1", "a@x.com", active=True))
    codex.state = cu.ABSENT
    capp.rebuild_menu()
    assert [_title_num(i) for i in _account_items(capp)] == ["1"]
    assert "Codex" not in capp.title
    codex.state = _codex_state()
    capp.on_toggle_codex(None)  # off
    assert capp.settings.show_codex is False
    assert [_title_num(i) for i in _account_items(capp)] == ["1"]
    assert "Codex" not in capp.title
    assert "Codex" not in [i.title() for i in _submenu(capp, "Rename account").itemArray()]
    before = list(codex.requests)
    capp.on_refresh_tick(None)
    capp.on_refresh_pressed()
    assert codex.requests == before  # off stops every Codex read
    capp.on_toggle_codex(None)  # on again: a read at once
    assert codex.requests == before + [False]
    assert _account_items(capp)[-1].view().panel.kind == "codex"


def test_settings_menu_has_the_codex_toggles(capp, monkeypatch):
    monkeypatch.setattr(capp.settings, "save", lambda _p: None)
    capp.snapshot = _snap(_entry("1", "a@x.com", active=True))
    capp.rebuild_menu()
    items = {i.title(): i for i in _submenu(capp, "Settings").itemArray()}
    assert items["Show Codex"].state() == 1 and items["Codex in title"].state() == 1
    items["Codex in title"].target().callback_(items["Codex in title"])
    assert capp.settings.title_codex is False
    assert "Codex" not in capp.title
    assert _account_items(capp)[-1].view().panel.kind == "codex"  # the block stays


def test_refresh_tick_requests_a_codex_read(capp, codex):
    capp.on_refresh_tick(None)
    assert codex.requests == [False, False]


def test_refresh_now_requests_a_manual_codex_read(capp, codex):
    capp.on_refresh_pressed()
    assert codex.requests == [False, True]
    _wait_idle(capp)


def test_codex_done_marks_dirty_and_rebuilds(capp, codex):
    capp.snapshot = _snap(_entry("1", "a@x.com", active=True))
    capp.rebuild_menu()
    capp._dirty = False
    codex.finish(codex.state)  # nothing changed: no rebuild owed
    assert capp._dirty is False
    codex.finish(_codex_state(credits=0))  # on the worker thread in the app
    assert capp._dirty is True
    capp.on_sync_tick(None)
    panel = _account_items(capp)[-1].view().panel
    assert (panel.badge_text, panel.badge_state) == (None, "ok")  # nothing left: no pill
    assert capp.title.endswith(" · Codex 56%")  # the count is in the dropdown only
    assert "UR" not in capp.title


def test_codex_done_logs_usage_once_per_change(capp, codex, caplog):
    with caplog.at_level(logging.INFO, logger="claude-swap"):
        codex.finish(_codex_state(pct=56.0))
        codex.finish(_codex_state(pct=56.0))  # same numbers, a newer reading: not again
        codex.finish(_codex_state(pct=57.0))
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("usage codex:")]
    assert len(lines) == 2
    assert lines[0].startswith("usage codex: 7d 56% (resets ") and lines[0].endswith(" · UR 2")
    assert lines[1].startswith("usage codex: 7d 57% ")


def test_codex_spent_count_is_logged_while_the_dropdown_hides_it(capp, codex, caplog):
    capp.snapshot = _snap(_entry("1", "a@x.com", active=True))
    capp.rebuild_menu()
    with caplog.at_level(logging.INFO, logger="claude-swap"):
        codex.finish(_codex_state(credits=1))
        codex.finish(_codex_state(credits=0))  # the reset was used: a line of its own
        codex.finish(_codex_state(credits=0))  # the same zero, a newer reading: not again
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("usage codex:")]
    assert len(lines) == 2
    assert [line.rsplit(" · ", 1)[-1] for line in lines] == ["UR 1", "UR 0"]
    capp.on_sync_tick(None)
    assert _account_items(capp)[-1].view().panel.badge_text is None


def test_rename_menu_has_codex_entry_and_sets_alias(capp, window, tmp_path):
    import json

    capp.snapshot = _snap(_entry_alias("1", "a@x.com", "work", active=True))
    capp.rebuild_menu()
    entries = _submenu(capp, "Rename account").itemArray()
    assert [i.title() for i in entries] == ["1  work  (a@x.com)", "Codex"]
    window.answer = (1, "Review")
    _choose_rename(capp, 1)
    made = window.made[-1]
    assert (made["title"], made["default_text"]) == ("Rename Codex", "")
    assert made["message"] == "Name for the Codex block. Leave empty to use Codex."
    assert capp.settings.codex_alias == "Review"
    assert json.loads((tmp_path / "menubar_settings.json").read_text())["codex_alias"] == "Review"
    assert _account_items(capp)[-1].title().startswith("Review · 7d 56%")
    assert _account_items(capp)[-1].view().panel.name_text == "Review"
    assert capp.title.endswith(" · Review 56%")
    assert [i.title() for i in _submenu(capp, "Rename account").itemArray()][-1] == "Review  (Codex)"
    assert getattr(capp.switcher, "renames", []) == []  # the account store is never touched
    window.answer = (1, "  ")  # empty: back to "Codex"
    _choose_rename(capp, 1)
    assert window.made[-1]["default_text"] == "Review"
    assert capp.settings.codex_alias == ""
    assert _account_items(capp)[-1].view().panel.name_text == "Codex"


@pytest.mark.parametrize("typed, message", [
    ("my review", "Names cannot contain spaces; use - or _"),
    ("x@y", "alias 'x@y' contains an unsupported character U+0040 (commercial at)"),
    ("42", "alias '42' cannot be purely numeric (reserved for slot numbers)"),
])
def test_codex_rename_refuses_what_an_account_alias_refuses(capp, window, monkeypatch, typed, message):
    alerts = []
    monkeypatch.setattr(rumps, "alert", lambda **kw: alerts.append(kw) or 1)
    capp.settings.codex_alias = "keep"
    capp.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    capp.rebuild_menu()
    window.answer = (1, typed)
    _choose_rename(capp, 1)
    assert [a["message"] for a in alerts] == [message]
    assert capp.settings.codex_alias == "keep"


def test_codex_rename_cancel_changes_nothing(capp, window):
    capp.settings.codex_alias = "keep"
    capp.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    capp.rebuild_menu()
    window.answer = (0, "other")
    _choose_rename(capp, 1)
    assert capp.settings.codex_alias == "keep"


def test_codex_rename_drops_invisible_characters(capp, window, monkeypatch):
    monkeypatch.setattr(capp.settings, "save", lambda _p: None)
    capp.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    capp.rebuild_menu()
    window.answer = (1, "Review\u200b")
    _choose_rename(capp, 1)
    assert capp.settings.codex_alias == "Review"


def test_names_only_hides_the_codex_plan_behind_an_alias(capp, monkeypatch):
    monkeypatch.setattr(capp.settings, "save", lambda _p: None)
    capp.settings.codex_alias = "Review"
    capp.snapshot = _snap(_entry_alias("1", "a@x.com", None, active=True))
    capp.on_toggle_names_only(None)
    panel = _account_items(capp)[-1].view().panel
    assert (panel.name_text, panel.show_email) == ("Review", False)


def test_a_hand_edited_codex_alias_the_rule_refuses_shows_codex(capp):
    capp.settings.codex_alias = "has space"
    capp.snapshot = _snap(_entry("1", "a@x.com", active=True))
    capp.rebuild_menu()
    assert _account_items(capp)[-1].view().panel.name_text == "Codex"
    assert capp.title.endswith(" · Codex 56%")


def test_the_codex_panel_switches_nothing(capp, queued, on_screen):
    capp.snapshot = _snap(_entry("1", "a@x.com", active=True))
    capp.rebuild_menu()
    _open(capp)
    view = _account_items(capp)[-1].view()
    assert not view.accessibilityPerformPress()
    _click(view)
    _close(capp)
    assert queued == [] and capp.switcher.switched == []


def test_in_place_repaint_includes_codex_row(capp, codex, cshown, on_screen):
    source = cshown(_Source(_AFTER))
    items = list(capp.menu._menu.itemArray())
    views = [i.view() for i in _account_items(capp)]
    assert views[-1].panel.badge_text == "UR 2"
    codex.state = _codex_state(credits=3)  # the Codex read finished first
    assert _row(capp).accessibilityPerformPress()
    assert codex.requests[-1] is True
    assert _pump(lambda: not _row(capp).busy)
    assert source.takes == [{"full": True, "store_only": False, "fresh": True}]
    assert list(capp.menu._menu.itemArray()) == items  # nothing swapped under the pointer
    assert [i.view() for i in _account_items(capp)] == views  # the same views, redrawn
    assert _pcts(capp)[:2] == ["55%", "66%"]
    assert views[-1].panel.badge_text == "UR 3"
    assert capp.title.endswith(" · Codex 56%") and "UR" not in capp.title


def test_in_place_repaint_waits_when_the_codex_block_changed_height(capp, codex, cshown, on_screen):
    cshown(_Source(_AFTER))
    two = (cu.CodexWindow("5h", 10.0, 300, time.time() + 3600), cu.CodexWindow("7d", 56.0, 10080, time.time() + 86400))
    codex.state = _codex_state(windows=two)
    assert _row(capp).accessibilityPerformPress()
    assert _pump(lambda: not _row(capp).busy)
    assert capp._rebuild_pending
    assert len(_account_items(capp)[-1].view().panel.rows) == 1  # left alone until the close
    _close(capp)
    capp.on_sync_tick(None)
    assert [r.label for r in _account_items(capp)[-1].view().panel.rows] == ["5h", "7d"]


def test_in_place_text_rows_include_codex(capp, codex, cshown, on_screen):
    capp.settings.show_usage_bars = False
    capp.rebuild_menu()
    cshown(_Source(_AFTER))
    codex.state = _codex_state(credits=0)
    assert _row(capp).accessibilityPerformPress()
    assert _pump(lambda: not _row(capp).busy)
    row = _account_items(capp)[-1].title()
    assert row.startswith("Codex · 7d 56% · ") and "UR" not in row  # nothing left: no "UR 0"


def test_quit_closes_the_codex_monitor_first(capp, codex, monkeypatch):
    seen = []
    monkeypatch.setattr(rumps, "quit_application", lambda: seen.append(list(codex.closed)))
    capp.on_quit(None)
    assert seen == [[2.0]]  # closed, bounded, before the app quits


def test_quit_with_the_real_monitor_returns_promptly(app, monkeypatch):
    quits, _alerts, took = _quit(app, monkeypatch)
    assert quits == [1] and took < 1.0
    assert app._codex._closed


def test_codex_height_change_preserves_the_account_in_place_refresh(capp, codex, cshown, on_screen):
    cshown(_Source(_AFTER))
    items = list(capp.menu._menu.itemArray())
    views = [i.view() for i in _account_items(capp)]
    two = (cu.CodexWindow("5h", 10.0, 300, time.time() + 3600), cu.CodexWindow("7d", 56.0, 10080, time.time() + 86400))
    codex.state = _codex_state(windows=two)  # the Codex block now needs a second row
    assert _row(capp).accessibilityPerformPress()
    assert _pump(lambda: not _row(capp).busy)
    assert list(capp.menu._menu.itemArray()) == items
    assert [i.view() for i in _account_items(capp)] == views
    assert _pcts(capp)[:2] == ["55%", "66%"]  # the accounts took their new reading in place
    assert len(views[-1].panel.rows) == 1  # Codex keeps its drawing until the close
    assert capp._rebuild_pending
    assert len({id(v.layout) for v in views}) == 1  # one layout: the columns still line up
    assert capp.title == menubar.format_title(
        "a@x.com", _AFTER["active_usage"], capp.settings, codex=codex.state
    )
    _close(capp)
    capp.on_sync_tick(None)
    assert [r.label for r in _account_items(capp)[-1].view().panel.rows] == ["5h", "7d"]


def test_codex_row_leaving_preserves_the_in_place_text_refresh(capp, codex, cshown, on_screen):
    capp.settings.show_usage_bars = False
    capp.rebuild_menu()
    cshown(_Source(_AFTER))
    codex.state = cu.ABSENT  # Codex went away while the menu was open
    assert _row(capp).accessibilityPerformPress()
    assert _pump(lambda: not _row(capp).busy)
    titles = [i.title() for i in _account_items(capp)]
    assert titles[0].startswith("1  a@x.com  5h 55%") and titles[1].startswith("2  b@x.com  5h 66%")
    assert titles[2].startswith("Codex")  # its row stays until the rebuild
    assert capp._rebuild_pending


@pytest.mark.parametrize("bars", [True, False])
def test_a_short_note_redrawn_in_place_drops_the_rows_remedy(capp, on_screen, bars):
    # "API key (no quota)" is shown whole and names no remedy: a row redrawn
    # to it from a state that had one is left with no tooltip. The Codex row
    # never carries an account's remedy.
    from claude_swap.switcher import USAGE_API_KEY, USAGE_RELOGIN_REQUIRED, sentinel_note

    relogin, short = sentinel_note(USAGE_RELOGIN_REQUIRED, "2"), sentinel_note(USAGE_API_KEY, "2")
    assert menubar.menu_note(relogin) != relogin and menubar.menu_note(short) == short  # premise
    capp.settings.show_usage_bars = bars
    capp.snapshot = _snap(_entry("1", "a@x.com", active=True), _sentinel_entry("2", "b@x.com", relogin))
    capp.rebuild_menu()
    _open(capp)
    items = _account_items(capp)
    assert [item.view() is not None for item in items] == [bars, bars, bars]
    assert [item.toolTip() for item in items] == [None, relogin, None]
    assert capp.apply_snapshot_in_place(
        _snap(_entry("1", "a@x.com", active=True), _sentinel_entry("2", "b@x.com", short))
    )
    assert _account_items(capp) == items  # the same items, redrawn in place
    assert [item.toolTip() for item in items] == [None, None, None]
    _close(capp)


@pytest.mark.parametrize("bars", [True, False])
def test_a_new_remedy_reaches_its_row_while_the_codex_block_waits(capp, codex, on_screen, bars):
    # Only the accounts fit in place: the Codex panel needs a second row, or
    # its text row (which has no height to change) is gone. The account still
    # gets its new remedy, and the waiting Codex row gets none.
    from claude_swap.switcher import USAGE_RELOGIN_REQUIRED, USAGE_TOKEN_EXPIRED, sentinel_note

    expired, relogin = sentinel_note(USAGE_TOKEN_EXPIRED, "2"), sentinel_note(USAGE_RELOGIN_REQUIRED, "2")
    capp.settings.show_usage_bars = bars
    capp.snapshot = _snap(_entry("1", "a@x.com", active=True), _sentinel_entry("2", "b@x.com", expired))
    capp.rebuild_menu()
    _open(capp)
    items = _account_items(capp)
    assert [item.view() is not None for item in items] == [bars, bars, bars]
    assert [item.toolTip() for item in items] == [None, expired, None]
    two = (cu.CodexWindow("5h", 10.0, 300, time.time() + 3600), cu.CodexWindow("7d", 56.0, 10080, time.time() + 86400))
    codex.state = _codex_state(windows=two) if bars else cu.ABSENT
    assert not capp.apply_snapshot_in_place(  # the Codex part owes a rebuild
        _snap(_entry("1", "a@x.com", active=True), _sentinel_entry("2", "b@x.com", relogin))
    )
    assert _account_items(capp) == items
    assert [item.toolTip() for item in items] == [None, relogin, None]
    _close(capp)


@pytest.mark.parametrize("bars", [True, False])
def test_a_new_remedy_stays_on_its_row_when_the_codex_block_is_redrawn_too(capp, codex, on_screen, bars):
    # Both blocks fit in place, so both take the new reading. The account goes
    # from one remedy to another, and the Codex row redrawn beside it still
    # carries none.
    from claude_swap.switcher import USAGE_RELOGIN_REQUIRED, USAGE_TOKEN_EXPIRED, sentinel_note

    expired, relogin = sentinel_note(USAGE_TOKEN_EXPIRED, "2"), sentinel_note(USAGE_RELOGIN_REQUIRED, "2")
    capp.settings.show_usage_bars = bars
    capp.snapshot = _snap(_entry("1", "a@x.com", active=True), _sentinel_entry("2", "b@x.com", expired))
    capp.rebuild_menu()
    _open(capp)
    items = _account_items(capp)
    assert [item.view() is not None for item in items] == [bars, bars, bars]
    assert [item.toolTip() for item in items] == [None, expired, None]

    def codex_shows():
        return items[-1].view().panel.rows[0].pct_text if bars else items[-1].title()

    assert "56%" in codex_shows()
    codex.state = _codex_state(pct=57.0)  # one window as before: the same height
    assert capp.apply_snapshot_in_place(  # nothing is owed: both parts were redrawn
        _snap(_entry("1", "a@x.com", active=True), _sentinel_entry("2", "b@x.com", relogin))
    )
    assert _account_items(capp) == items
    assert "57%" in codex_shows()
    assert [item.toolTip() for item in items] == [None, relogin, None]
    _close(capp)


def test_show_codex_toggle_switches_the_monitor(capp, codex, monkeypatch):
    monkeypatch.setattr(capp.settings, "save", lambda _p: None)
    assert codex.enabled is True
    capp.on_toggle_codex(None)
    assert codex.enabled is False
    capp.on_toggle_codex(None)
    assert codex.enabled is True


def test_an_app_started_with_codex_off_disables_the_monitor(tmp_path, monkeypatch):
    menubar.MenuBarSettings(show_codex=False).save(tmp_path / "menubar_settings.json")
    monkeypatch.setattr(rumps.rumps, "application_support", lambda _name: str(tmp_path))
    monkeypatch.setattr("claude_swap.snapshot_source.SnapshotSource", _NoFetch)
    fake = _FakeCodex(_codex_state())
    built = menubar.create_app(_FakeSwitcher(tmp_path), codex_monitor=fake)
    try:
        assert fake.enabled is False and fake.requests == []
    finally:
        built.refresh_timer.stop()
        built.sync_timer.stop()


def test_codex_finishing_after_the_account_read_repaints_the_open_menu(capp, codex, cshown, on_screen):
    cshown(_Source(_AFTER))
    items = list(capp.menu._menu.itemArray())
    views = [i.view() for i in _account_items(capp)]
    assert _row(capp).accessibilityPerformPress()
    assert _pump(lambda: not _row(capp).busy)  # the account reading is drawn; Codex has not answered
    assert views[-1].panel.badge_text == "UR 2"
    worker = threading.Thread(target=codex.finish, args=(_codex_state(pct=61.0, credits=3),))
    worker.start()  # the Codex worker reports while the menu tracks
    worker.join(5)
    assert _pump(lambda: views[-1].panel.badge_text == "UR 3")
    assert views[-1].panel.rows[0].pct_text == "61%"
    assert list(capp.menu._menu.itemArray()) == items  # in place, nothing swapped
    assert [i.view() for i in _account_items(capp)] == views
    assert _pcts(capp)[:2] == ["55%", "66%"]
    assert capp.title.endswith(" · Codex 61%")
    assert capp._dirty  # the rebuild after the close still runs


def test_codex_finishing_with_the_menu_closed_does_not_hop(capp, codex, monkeypatch):
    hops = []
    monkeypatch.setattr(pv, "call_on_main", lambda fn: hops.append(fn))
    capp.snapshot = _snap(_entry("1", "a@x.com", active=True))
    capp.rebuild_menu()
    codex.finish(_codex_state(credits=3))
    assert hops == [] and capp._dirty  # the sync tick rebuilds, as before


@pytest.fixture
def answering_server(tmp_path):
    """The fake app-server in the mode that answers, then ignores SIGTERM and hangs."""
    import sys as _sys
    from pathlib import Path

    fake = Path(__file__).parent / "fixtures" / "fake_codex_app_server.py"
    log = tmp_path / "server.log"
    script = tmp_path / "codex-fake"
    script.write_text(
        f'#!/bin/sh\nexec "{_sys.executable}" "{fake}" answer-then-hang-ignore-term "{log}" "$@"\n',
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script, log


def test_quit_during_post_reply_cleanup_kills_before_exit(tmp_path, monkeypatch, answering_server):
    import os

    server, log = answering_server
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monitor = cu.CodexMonitor(
        sessions, cu.LaunchBudget(tmp_path / "launches.json"), server, logging.getLogger("claude-swap"),
        read_rollouts=lambda folder, now: None,
    )
    monkeypatch.setattr(rumps.rumps, "application_support", lambda _name: str(tmp_path))
    monkeypatch.setattr("claude_swap.snapshot_source.SnapshotSource", _NoFetch)
    monkeypatch.setattr(rumps, "notification", lambda *a, **k: None)
    built = menubar.create_app(_FakeSwitcher(tmp_path), codex_monitor=monitor)  # starts the read
    try:
        deadline = time.monotonic() + 5
        while (not log.exists() or "ANSWERED" not in log.read_text()) and time.monotonic() < deadline:
            time.sleep(0.02)
        (pid,) = [int(line[4:]) for line in log.read_text().splitlines() if line.startswith("PID ")]

        def alive():
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return False
            return True

        at_quit = []
        monkeypatch.setattr(rumps, "quit_application", lambda: at_quit.append(alive()))
        started = time.monotonic()
        built.on_quit(None)
        assert at_quit == [False]  # gone before the app would have gone
        assert time.monotonic() - started < 2.5
    finally:
        built.refresh_timer.stop()
        built.sync_timer.stop()


def test_blocked_codex_monitor_does_not_delay_or_drop_account_refreshes(tmp_path, monkeypatch):
    # A real monitor whose app-server read hangs (the fake sleeps 60 s; the
    # client gives up after 20 s) while the account rows refresh: every
    # refresh runs at once, none is lost, and each one's reading reaches the
    # app (its snapshot, its rows, its title).
    import os
    import sys as _sys
    from pathlib import Path

    monkeypatch.setattr(rumps.rumps, "application_support", lambda _name: str(tmp_path))
    monkeypatch.setattr("claude_swap.snapshot_source.SnapshotSource", _NoFetch)
    monkeypatch.setattr(rumps, "notification", lambda *a, **k: None)
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    log = tmp_path / "server.log"
    monitor = built = pid = None
    closed = took = None
    try:
        fake = Path(__file__).parent / "fixtures" / "fake_codex_app_server.py"
        script = tmp_path / "codex-hang"
        script.write_text(f'#!/bin/sh\nexec "{_sys.executable}" "{fake}" hang "{log}" "$@"\n', encoding="utf-8")
        script.chmod(0o755)
        sessions = tmp_path / "sessions"
        sessions.mkdir()
        monitor = cu.CodexMonitor(
            sessions, cu.LaunchBudget(tmp_path / "codex-launches.json"), script, logging.getLogger("claude-swap"),
            read_rollouts=lambda folder, now: None,
        )
        built = menubar.create_app(_FakeSwitcher(tmp_path), codex_monitor=monitor)  # starts the Codex read
        deadline = time.monotonic() + 5
        while (not log.exists() or "METHOD initialize" not in log.read_text()) and time.monotonic() < deadline:
            time.sleep(0.02)
        (pid,) = [int(line[4:]) for line in log.read_text().splitlines() if line.startswith("PID ")]
        assert monitor.busy  # the Codex read is stuck mid-conversation
        _wait_idle(built)
        takes = []

        def reading(n):
            # Each read its own numbers, so a reading dropped on the way is seen.
            return _snap(_entry("1", "a@x.com", active=True, pct=11.0 + n), _entry("2", "b@x.com", pct=31.0 + n))

        class Source:
            def take(self, **kw):
                takes.append(kw)
                return reading(len(takes))

        built._snapshot_source = Source()

        def refreshes_at_once(action):
            before, started = len(takes), time.monotonic()
            action()
            while (len(takes) == before or built._refreshing) and time.monotonic() - started < 5.0:
                time.sleep(0.01)
            assert len(takes) == before + 1  # this one ran, and only this one
            # Within 3 s: room for a loaded machine, and still far short of the
            # 20 s a refresh would take if it waited for the Codex read.
            assert time.monotonic() - started < 3.0
            pct = 11.0 + len(takes)
            published = [entry[3] for entry in built.snapshot["accounts"]]
            assert published == [{"five_hour": {"pct": pct}}, {"five_hour": {"pct": pct + 20.0}}]
            built.on_sync_tick(None)  # the menu is closed: the tick rebuilds from it
            assert _account_items(built)[0].view().panel.rows[0].pct_text == f"{pct:.0f}%"
            assert f"{pct:.0f}%" in built.title

        for _ in range(3):
            refreshes_at_once(lambda: built.on_refresh_tick(None))
        refreshes_at_once(built.on_refresh_pressed)
        refreshes_at_once(lambda: built._make_switch_to("2")(None))
        assert built.switcher.switched == ["2"]
        assert [kw["fresh"] for kw in takes] == [False, False, False, True, False]
        assert not built._press_pending  # the press reported back
        assert monitor.busy  # still stuck all along
    finally:
        # Every way out of the body: the monitor closed, the timers stopped.
        if monitor is not None:
            started = time.monotonic()
            closed = monitor.close(timeout=2.0)
            took = time.monotonic() - started
        if built is not None:
            built.refresh_timer.stop()
            built.sync_timer.stop()
    assert closed is True
    assert took < 4.0  # close(2.0) plus its 0.5 s reap allowance, with margin
    try:
        os.kill(pid, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    assert not alive


# --- limit resets on the Claude accounts (the UR tag) --------------------------------

def _stored_resets(left):
    """A stored limit-resets entry holding one grant until 2099."""
    return {
        "grants": [{
            "id": "g", "label": "Free limit reset", "left": left, "total": 1,
            "ends_at": "2099-01-01T00:00:00+00:00", "usable_now": True, "paused": False,
        }],
        "eligible": True, "fetched_at": 1.0,
    }


def _entry_resets(num, email, active=False, left=1, pct=10.0):
    usage = {"five_hour": {"pct": pct}, "limit_resets": _stored_resets(left)}
    return (num, email, active, usage, usage, None, False, None)


def test_the_title_shows_no_limit_resets_and_the_dropdown_keeps_them(app):
    app.snapshot = _snap(_entry_resets("1", "a@x.com", active=True), _entry("2", "b@x.com"))
    app.rebuild_menu()
    assert app.title.endswith("10%") and "UR" not in app.title
    assert "Limit resets in title" not in [i.title() for i in _submenu(app, "Settings").itemArray()]
    panels = [i.view().panel for i in _account_items(app)]
    assert [(p.num, p.badge_text) for p in panels] == [("1", "UR 1"), ("2", None)]


def test_account_panels_carry_the_resets_pill_only_with_a_grant(app):
    app.settings.show_usage_bars = True
    app.snapshot = _snap(
        _entry_resets("1", "a@x.com", active=True, left=0),
        _entry("2", "b@x.com"),
        _entry_resets("3", "c@x.com"),
    )
    app.rebuild_menu()
    got = [(i.view().panel.badge_text, i.view().panel.badge_state) for i in _account_items(app)]
    # A spent grant and no grant look alike: no pill. One left shows.
    assert got == [(None, "ok"), (None, "ok"), ("UR 1", "ok")]
    assert "UR" not in app.title  # the active account's spent grant stays out of the title too


def test_text_rows_carry_the_resets_too(app):
    app.settings.show_usage_bars = False
    app.snapshot = _snap(
        _entry_resets("1", "a@x.com", active=True), _entry("2", "b@x.com"), _entry_resets("3", "c@x.com", left=0)
    )
    app.rebuild_menu()
    titles = [i.title() for i in _account_items(app)]
    assert titles[0].endswith("5h 10% · UR 1") and "UR" not in titles[1]
    assert titles[2].endswith("5h 10%") and "UR" not in titles[2]  # nothing left: no "UR 0"


def test_usage_log_gains_the_resets_and_logs_again_when_only_they_change(app, caplog):
    with caplog.at_level(logging.INFO, logger="claude-swap"):
        app._log_usage(_snap(_entry_resets("1", "a@x.com", active=True, left=1)))
        app._log_usage(_snap(_entry_resets("1", "a@x.com", active=True, left=1)))  # same: not again
        app._log_usage(_snap(_entry_resets("1", "a@x.com", active=True, left=0)))  # the reset was used
        app._log_usage(_snap(_entry_resets("1", "a@x.com", active=True, left=0)))  # same: not again
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("usage a@x.com")]
    # The log keeps the spent count the dropdown hides: a trace of the reset.
    assert lines == ["usage a@x.com: 5h 10% · UR 1", "usage a@x.com: 5h 10% · UR 0"]
    app.snapshot = _snap(_entry_resets("1", "a@x.com", active=True, left=0))
    app.rebuild_menu()
    assert _account_items(app)[0].view().panel.badge_text is None


def test_resets_pill_appears_and_disappears_in_place_without_height_change(app, shown, on_screen):
    with_grant = _snap(_entry("1", "a@x.com", active=True, pct=55.0), _entry_resets("2", "b@x.com", left=1, pct=66.0))
    without = _snap(_entry("1", "a@x.com", active=True, pct=56.0), _entry("2", "b@x.com", pct=67.0))
    source = shown(_Source(with_grant, without))
    items = list(app.menu._menu.itemArray())
    views = [i.view() for i in _account_items(app)]
    heights = [v.frame().size.height for v in views]
    assert views[1].panel.badge_text is None

    assert _row(app).accessibilityPerformPress()
    assert _pump(lambda: not _row(app).busy)
    assert views[1].panel.badge_text == "UR 1"  # the pill appears in the open menu
    assert (list(app.menu._menu.itemArray()), [i.view() for i in _account_items(app)]) == (items, views)
    assert [v.frame().size.height for v in views] == heights
    assert not app._rebuild_pending  # nothing to redo when the menu closes

    assert _row(app).accessibilityPerformPress()
    assert _pump(lambda: not _row(app).busy)
    assert views[1].panel.badge_text is None  # and goes again
    assert (list(app.menu._menu.itemArray()), [i.view() for i in _account_items(app)]) == (items, views)
    assert [v.frame().size.height for v in views] == heights
    assert _pcts(app) == ["56%", "67%"]
    assert len(source.takes) == 2


@pytest.mark.parametrize("bars", [True, False], ids=["panels", "text-rows"])
def test_title_stays_ur_free_after_in_place_refresh(capp, codex, cshown, on_screen, bars):
    capp.settings.show_usage_bars = bars
    capp.rebuild_menu()
    after = _snap(
        _entry_resets("1", "a@x.com", active=True, left=1, pct=55.0),
        _entry_resets("2", "b@x.com", left=0, pct=66.0),
    )
    cshown(_Source(after))
    codex.state = _codex_state(credits=3)
    items = list(capp.menu._menu.itemArray())
    assert _row(capp).accessibilityPerformPress()
    assert _pump(lambda: not _row(capp).busy)
    assert list(capp.menu._menu.itemArray()) == items  # redrawn in place
    # The dropdown carries every count; the title carries none.
    if bars:
        assert [i.view().panel.badge_text for i in _account_items(capp)] == ["UR 1", None, "UR 3"]
    else:
        titles = [i.title() for i in _account_items(capp)]
        assert titles[0].endswith("· UR 1") and "UR" not in titles[1]  # account 2 has none left
        assert titles[2].startswith("Codex · 7d 56% · UR 3")
    assert capp.title == "⇄ a · 55% · Codex 56%"
    _close(capp)  # and after the full rebuild the close owes
    capp.on_sync_tick(None)
    assert capp.title == "⇄ a · 55% · Codex 56%"


# --- external rotation: a launchd daemon rotates accounts, the menu bar stands back --

import json  # noqa: E402

_LABEL = "com.example.rotate"
_NORMAL_SETTINGS = [
    "Show account name in menu bar", "Title percentage", "Show model limits in title",
    "Show usage bars", "Show names only", "Show Codex", "Codex in title", "Refresh interval",
    "Auto-switch accounts", "Auto-switch threshold",
    "", "Start at login",  # upstream's separator and login item
]


class _FakeEngine:
    """Stands in for AutoSwitchEngine: records every start and stop, switches nothing."""

    made: list = []

    def __init__(self, switcher, settings, on_event, *, dry_run=False, **_kw):
        self.stopped = threading.Event()
        _FakeEngine.made.append(self)

    def run_loop(self):
        self.stopped.wait(10)

    def stop(self):
        self.stopped.set()


@pytest.fixture
def rotation(tmp_path, monkeypatch):
    """Build the app over a temp LaunchAgents folder, with settings written first.

    Returns ``make(**settings) -> app``; ``make.agents`` is the folder and
    ``make.plist`` the daemon's plist path (absent until a test writes it).
    """
    monkeypatch.setattr(rumps.rumps, "application_support", lambda _name: str(tmp_path))
    monkeypatch.setattr("claude_swap.snapshot_source.SnapshotSource", _NoFetch)
    monkeypatch.setattr(rumps, "notification", lambda *a, **k: None)
    monkeypatch.setattr(rumps, "alert", lambda *a, **k: 1)
    _FakeEngine.made = []
    monkeypatch.setattr("claude_swap.autoswitch.AutoSwitchEngine", _FakeEngine)
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    built = []

    def make(**settings):
        (tmp_path / "menubar_settings.json").write_text(json.dumps(settings), encoding="utf-8")
        app = menubar.create_app(_FakeSwitcher(tmp_path), launch_agents_dir=agents)
        built.append(app)
        _wait_idle(app)
        return app

    make.agents = agents
    make.plist = agents / f"{_LABEL}.plist"
    make.settings_file = tmp_path / "menubar_settings.json"
    yield make
    for app in built:
        app.refresh_timer.stop()
        app.sync_timer.stop()
        app._stop_engine()


def _settings_titles(app):
    return [i.title() for i in _submenu(app, "Settings").itemArray()]


def _settings_item(app, title):
    return next(i for i in _submenu(app, "Settings").itemArray() if i.title() == title)


def _rotation_line(app):
    """The Settings line where the auto-switch items stand in normal mode."""
    titles = _settings_titles(app)
    return titles[titles.index("Refresh interval") + 1]


def _running(app):
    return app._engine is not None and not app._engine.stopped.is_set()


def test_settings_menu_unchanged_without_a_label(rotation):
    app = rotation()
    app.rebuild_menu()
    assert _settings_titles(app) == _NORMAL_SETTINGS
    thresholds = [i.title() for i in _settings_item(app, "Auto-switch threshold").submenu().itemArray()]
    assert thresholds == ["80%", "90%", "95%", "98%"]


def test_settings_menu_unchanged_while_the_plist_is_missing(rotation):
    app = rotation(external_rotation_label=_LABEL, external_rotation_summary="daemon")
    app.rebuild_menu()
    assert _settings_titles(app) == _NORMAL_SETTINGS


def test_settings_menu_unchanged_for_an_unsafe_label(rotation):
    (rotation.agents.parent / "outside.plist").write_text("x", encoding="utf-8")
    app = rotation(external_rotation_label="../outside")
    app.rebuild_menu()
    assert _settings_titles(app) == _NORMAL_SETTINGS


def test_settings_menu_names_the_daemon_instead_of_the_auto_switch_items(rotation):
    rotation.plist.write_text("x", encoding="utf-8")
    app = rotation(external_rotation_label=_LABEL, external_rotation_summary="cswap auto at 99.9%")
    app.rebuild_menu()
    # Written out, not derived from the normal list: the Rotation line takes
    # the two auto-switch items' place, and Start at login stays.
    assert _settings_titles(app) == [
        "Show account name in menu bar", "Title percentage", "Show model limits in title",
        "Show usage bars", "Show names only", "Show Codex", "Codex in title", "Refresh interval",
        "Rotation: cswap auto at 99.9%",
        "", "Start at login",
    ]
    item = _settings_item(app, "Rotation: cswap auto at 99.9%")
    assert item.action() is None  # a statement, not a control
    assert item.submenu() is None


def test_settings_menu_names_an_unnamed_daemon(rotation):
    rotation.plist.write_text("x", encoding="utf-8")
    app = rotation(external_rotation_label=_LABEL, external_rotation_summary="  \n ")
    app.rebuild_menu()
    assert _rotation_line(app) == "Rotation: external daemon"


def test_engine_never_starts_at_launch_under_the_daemon(rotation):
    rotation.plist.write_text("x", encoding="utf-8")
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    assert _FakeEngine.made == []
    assert app._engine is None
    assert app.settings.auto_switch_enabled is True  # overridden at run time only
    assert json.loads(rotation.settings_file.read_text())["auto_switch_enabled"] is True


def test_engine_starts_at_launch_without_the_daemon(rotation):
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    assert len(_FakeEngine.made) == 1 and _running(app)


def test_engine_stops_when_the_daemon_appears_and_returns_when_it_goes(rotation):
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL, external_rotation_summary="d")
    first = app._engine
    assert _running(app)
    before = rotation.settings_file.read_bytes()
    rotation.plist.write_text("x", encoding="utf-8")
    app.rebuild_menu()
    assert first.stopped.is_set() and app._engine is None
    assert _rotation_line(app) == "Rotation: d"
    app.rebuild_menu()  # still there: nothing starts
    assert len(_FakeEngine.made) == 1
    assert rotation.settings_file.read_bytes() == before  # the file is never rewritten
    rotation.plist.unlink()
    app.rebuild_menu()
    assert len(_FakeEngine.made) == 2 and _running(app) and app._engine is not first
    assert _settings_titles(app) == _NORMAL_SETTINGS
    assert _settings_item(app, "Auto-switch accounts").state() == 1


def test_engine_stays_off_when_the_daemon_goes_and_the_toggle_is_off(rotation):
    rotation.plist.write_text("x", encoding="utf-8")
    app = rotation(auto_switch_enabled=False, external_rotation_label=_LABEL)
    rotation.plist.unlink()
    app.rebuild_menu()
    assert _FakeEngine.made == [] and app._engine is None
    assert _settings_titles(app) == _NORMAL_SETTINGS


def test_restart_paths_never_start_the_engine_under_the_daemon(rotation, monkeypatch):
    from claude_swap.settings import load_settings

    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    rotation.plist.write_text("x", encoding="utf-8")
    app.rebuild_menu()
    assert app._engine is None
    threshold_before = load_settings(app.switcher.backup_dir).threshold
    file_before = rotation.settings_file.read_bytes()
    app._start_engine()
    app._restart_engine()
    app._make_threshold(80 if threshold_before != 80 else 95)(None)  # a stale threshold item
    app.on_toggle_autoswitch(None)  # a stale toggle item
    app.on_toggle_autoswitch(None)
    assert len(_FakeEngine.made) == 1 and app._engine is None
    assert load_settings(app.switcher.backup_dir).threshold == threshold_before
    assert app.settings.auto_switch_enabled is True
    assert rotation.settings_file.read_bytes() == file_before
    assert _rotation_line(app) == "Rotation: external daemon"


def test_rebuild_under_the_daemon_runs_no_process(rotation, monkeypatch):
    import subprocess

    rotation.plist.write_text("x", encoding="utf-8")
    app = rotation(external_rotation_label=_LABEL)

    def refuse(*a, **k):
        raise AssertionError("the mode check must be a stat, not a process")

    for name in ("run", "Popen", "check_output", "call", "check_call"):
        monkeypatch.setattr(subprocess, name, refuse)
    app.rebuild_menu()
    assert _rotation_line(app) == "Rotation: external daemon"


def test_engine_stops_on_the_sync_tick_while_the_menu_is_open(rotation):
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL, external_rotation_summary="d")
    app.rebuild_menu()
    first = app._engine
    _open(app)
    rotation.plist.write_text("x", encoding="utf-8")
    app.on_sync_tick(None)  # no refresh is due and nothing is dirty
    assert first.stopped.is_set() and app._engine is None
    assert _settings_titles(app) == _NORMAL_SETTINGS  # the redraw waits for the close
    _close(app)
    app.on_sync_tick(None)
    assert _rotation_line(app) == "Rotation: d"


def test_sync_tick_brings_the_engine_back_when_the_daemon_goes(rotation):
    rotation.plist.write_text("x", encoding="utf-8")
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    assert app._engine is None
    rotation.plist.unlink()
    app.on_sync_tick(None)
    assert _running(app)
    assert _settings_titles(app) == _NORMAL_SETTINGS


def test_sync_tick_without_a_label_never_looks_for_a_plist(rotation, monkeypatch):
    app = rotation(auto_switch_enabled=True)
    looked = []
    monkeypatch.setattr(menubar, "external_rotation_active", lambda *a: looked.append(a) or False)
    app.on_sync_tick(None)
    assert _running(app)
    assert all(label == "" for label, _dir in looked)  # an empty label never reaches a stat


def test_stale_toggle_stops_a_running_engine(rotation):
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    first = app._engine
    rotation.plist.write_text("x", encoding="utf-8")  # no tick or rebuild has seen it yet
    _open(app)  # the redraw cannot run: the stop must not wait for it
    app.on_toggle_autoswitch(None)
    assert first.stopped.is_set() and app._engine is None
    assert app.settings.auto_switch_enabled is True


def test_stale_threshold_stops_a_running_engine(rotation):
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    first = app._engine
    rotation.plist.write_text("x", encoding="utf-8")
    _open(app)
    app._make_threshold(95)(None)
    assert first.stopped.is_set() and app._engine is None


def test_no_engine_runs_when_the_daemon_appears_while_one_is_built(rotation, monkeypatch):
    runs = []

    class Slow(_FakeEngine):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            rotation.plist.write_text("x", encoding="utf-8")  # lands during construction

        def run_loop(self):
            runs.append(self)
            super().run_loop()

    monkeypatch.setattr("claude_swap.autoswitch.AutoSwitchEngine", Slow)
    app = rotation(auto_switch_enabled=False, external_rotation_label=_LABEL)
    app.on_toggle_autoswitch(None)  # turned on: the check passes, then the plist lands
    time.sleep(0.05)
    assert app._engine is None
    assert runs == []
    assert _FakeEngine.made[-1].stopped.is_set()


def test_engine_gets_a_gate_that_follows_the_plist(rotation, monkeypatch):
    seen = {}

    class Gated(_FakeEngine):
        def __init__(self, *a, may_act=None, **k):
            super().__init__(*a, **k)
            seen["gate"] = may_act

    monkeypatch.setattr("claude_swap.autoswitch.AutoSwitchEngine", Gated)
    rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    gate = seen["gate"]
    assert gate() is True
    rotation.plist.write_text("x", encoding="utf-8")
    assert gate() is False  # closed from the engine thread, before any rebuild or tick
    rotation.plist.unlink()
    assert gate() is True


def test_engine_gets_no_gate_without_a_label(rotation, monkeypatch):
    seen = {}

    class Gated(_FakeEngine):
        def __init__(self, *a, may_act="unset", **k):
            super().__init__(*a, **k)
            seen["gate"] = may_act

    monkeypatch.setattr("claude_swap.autoswitch.AutoSwitchEngine", Gated)
    rotation(auto_switch_enabled=True)
    assert seen["gate"] is None  # the engine runs exactly as it does today


def test_the_menu_bars_own_service_label_is_no_rotation_daemon(rotation, monkeypatch):
    # A label set by hand to the menu bar's own launchd job, whose plist sits
    # in the same folder whenever Start at login is on: no daemon rotates, so
    # the mode stays off, the engine starts with no gate, and Settings keeps
    # the auto-switch items.
    from claude_swap import launch_agent

    seen = {}

    class Gated(_FakeEngine):
        def __init__(self, *a, may_act="unset", **k):
            super().__init__(*a, **k)
            seen["gate"] = may_act

    monkeypatch.setattr("claude_swap.autoswitch.AutoSwitchEngine", Gated)
    (rotation.agents / f"{launch_agent.LABEL}.plist").write_text("x", encoding="utf-8")
    app = rotation(
        auto_switch_enabled=True, external_rotation_label=launch_agent.LABEL, external_rotation_summary="d",
    )
    app.rebuild_menu()
    assert app._external_rotation is False
    assert len(_FakeEngine.made) == 1 and _running(app)
    assert seen["gate"] is None
    assert _settings_titles(app) == _NORMAL_SETTINGS
    app.on_sync_tick(None)
    assert _running(app) and app._external_rotation is False



def test_stale_toggle_then_daemon_gone_restarts_on_the_next_tick(rotation):
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    rotation.plist.write_text("x", encoding="utf-8")
    _open(app)  # no redraw can record the mode
    app.on_toggle_autoswitch(None)
    assert app._engine is None
    rotation.plist.unlink()  # gone again before any sync tick
    _close(app)
    app.on_sync_tick(None)
    assert _running(app)
    assert _settings_titles(app) == _NORMAL_SETTINGS


def test_stale_threshold_then_daemon_gone_restarts_on_the_next_tick(rotation):
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    rotation.plist.write_text("x", encoding="utf-8")
    _open(app)
    app._make_threshold(95)(None)
    assert app._engine is None
    rotation.plist.unlink()
    _close(app)
    app.on_sync_tick(None)
    assert _running(app)


def test_refused_restart_then_daemon_gone_restarts_on_the_next_tick(rotation):
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    first = app._engine
    rotation.plist.write_text("x", encoding="utf-8")
    _open(app)
    app._restart_engine()  # stops, and the start is refused
    assert first.stopped.is_set() and app._engine is None
    rotation.plist.unlink()
    _close(app)
    app.on_sync_tick(None)
    assert _running(app)


def test_refused_after_build_then_daemon_gone_restarts_on_the_next_tick(rotation, monkeypatch):
    class Slow(_FakeEngine):
        landed = False

        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            if not Slow.landed:
                Slow.landed = True
                rotation.plist.write_text("x", encoding="utf-8")

    monkeypatch.setattr("claude_swap.autoswitch.AutoSwitchEngine", Slow)
    app = rotation(auto_switch_enabled=False, external_rotation_label=_LABEL)
    _open(app)
    app.on_toggle_autoswitch(None)  # on; the plist lands while the engine is built
    assert app._engine is None
    rotation.plist.unlink()
    _close(app)
    app.on_sync_tick(None)
    assert _running(app)


def _mode_reads(monkeypatch, *answers):
    """Make the app's plist stat answer ``answers`` in turn, then False for good.

    Stands for a plist that vanishes between two reads of the mode.
    """
    queue = list(answers)
    calls = []

    def read(label, _agents):
        calls.append(label)
        return queue.pop(0) if queue else False

    monkeypatch.setattr(menubar, "external_rotation_active", read)
    return calls


def test_start_refusal_decides_and_records_on_one_read(rotation, monkeypatch):
    app = rotation(auto_switch_enabled=False, external_rotation_label=_LABEL)
    app.settings.auto_switch_enabled = True
    _mode_reads(monkeypatch, True)  # the plist is there for this read only
    app._start_engine()
    assert app._engine is None  # refused on that read
    app.on_sync_tick(None)  # gone now: the recorded mode flips back
    assert _running(app)


def test_refusal_after_build_decides_and_records_on_one_read(rotation, monkeypatch):
    app = rotation(auto_switch_enabled=False, external_rotation_label=_LABEL)
    app.settings.auto_switch_enabled = True
    _mode_reads(monkeypatch, False, True)  # absent at the first check, there after the build
    app._start_engine()
    assert app._engine is None
    assert _FakeEngine.made[-1].stopped.is_set()
    app.on_sync_tick(None)
    assert _running(app)


def test_refused_restart_decides_and_records_on_one_read(rotation, monkeypatch):
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    first = app._engine
    _mode_reads(monkeypatch, True)
    app._restart_engine()
    assert first.stopped.is_set() and app._engine is None
    app.on_sync_tick(None)
    assert _running(app)


def test_leaving_the_mode_starts_exactly_one_engine(rotation):
    rotation.plist.write_text("x", encoding="utf-8")
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    assert _FakeEngine.made == []
    rotation.plist.unlink()
    app._start_engine()  # records the flip and starts; the flip must not start a second
    assert len(_FakeEngine.made) == 1 and _running(app)
    app.on_sync_tick(None)
    app.rebuild_menu()
    assert len(_FakeEngine.made) == 1


def test_sync_tick_leaving_the_mode_starts_exactly_one_engine(rotation):
    rotation.plist.write_text("x", encoding="utf-8")
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    rotation.plist.unlink()
    app.on_sync_tick(None)
    app.on_sync_tick(None)
    assert len(_FakeEngine.made) == 1 and _running(app)


def test_the_mode_is_read_once_per_decision(rotation, monkeypatch):
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    # The launch menu is drawn before the engine starts, so the first tick
    # redraws the health row once (a decision of its own); count after it.
    app.on_sync_tick(None)
    calls = _mode_reads(monkeypatch)
    app.on_sync_tick(None)
    assert len(calls) == 1
    calls.clear()
    app._restart_engine()  # one stop, one start: one read before the build, one after
    assert len(calls) == 2


@pytest.mark.parametrize("press", ["toggle", "threshold"])
def test_stale_item_decides_and_records_on_one_read(rotation, monkeypatch, press):
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    first = app._engine
    _mode_reads(monkeypatch, True)  # there for the item's read, gone after
    _open(app)  # the redraw waits, so only the item's own read decides
    if press == "toggle":
        app.on_toggle_autoswitch(None)
    else:
        app._make_threshold(95)(None)
    assert first.stopped.is_set()  # stopped on the read that saw the daemon
    assert app.settings.auto_switch_enabled is True
    _close(app)
    app.on_sync_tick(None)
    assert _running(app) and app._engine is not first


# --- Open dashboard: the item, its click, and a failure on the next tick -----------
#
# The launcher itself (script text, env, cwd, sweep, take_error) is pinned in
# test_menubar.py. These pin the glue a merge can drop without failing any of
# those: the top-level item, its click reaching the launcher, and the sync tick
# turning a stored failure into one notification.

_DASHBOARD = "Open dashboard…"


def _root_item(app, title):
    (item,) = [i for i in app.menu._menu.itemArray() if i.title() == title]
    return item


def _press_menu_item(item):
    # What AppKit does on a click: the item's action on its target.
    item.target().callback_(item)


def _dashboard_settled(app, timeout=5.0):
    deadline = time.monotonic() + timeout
    while app._dashboard.in_flight and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not app._dashboard.in_flight


def test_open_dashboard_is_one_top_level_item(app):
    app.snapshot = _snap(_entry("1", "a@x.com", active=True))
    app.rebuild_menu()
    assert _root_titles(app).count(_DASHBOARD) == 1
    item = _root_item(app, _DASHBOARD)
    assert item.submenu() is None  # a plain action, not a submenu
    assert item.isEnabled()
    assert item.target() is not None and item.action() is not None


def test_clicking_open_dashboard_starts_the_launcher_in_the_backup_folder(app, monkeypatch):
    opened = []
    monkeypatch.setattr(
        menubar, "_open_dashboard_from_here", lambda folder: opened.append(folder) or (True, "")
    )
    app.rebuild_menu()
    _press_menu_item(_root_item(app, _DASHBOARD))
    _dashboard_settled(app)
    assert opened == [app.switcher.backup_dir]


def test_a_failed_dashboard_open_is_one_notification_on_the_next_sync_tick(app, monkeypatch):
    notes = []
    monkeypatch.setattr(rumps, "notification", lambda *a, **k: notes.append(a))
    monkeypatch.setattr(
        menubar, "_open_dashboard_from_here", lambda _folder: (False, "Terminal said no")
    )
    app.rebuild_menu()
    _press_menu_item(_root_item(app, _DASHBOARD))
    _dashboard_settled(app)
    assert notes == []  # the worker only stores it; the main thread shows it
    app.on_sync_tick(None)
    assert notes == [("claude-swap", "Could not open dashboard", "Terminal said no")]
    app.on_sync_tick(None)
    assert len(notes) == 1  # taken once, not repeated on every tick


# --- notices: each with its words, and none of a test reaches the system ------------------

def test_every_notice_of_the_app_reaches_the_stand_in_and_starts_no_program(rotation, notes, monkeypatch):
    import subprocess

    from claude_swap import autoswitch

    def refuse(*_a, **_kw):
        raise RuntimeError("no settings")

    monkeypatch.setattr(autoswitch, "AutoSwitchEngine", refuse)
    app = rotation(show_codex=False)  # no notice comes from that panel, and its worker could outlive this test
    # ``pytest.fail`` is no Exception, so ``notify`` cannot take it for a runner that failed.
    monkeypatch.setattr(subprocess, "Popen", lambda argv, *_a, **_kw: pytest.fail(f"a notice started {argv}"))

    app._start_engine()
    app._engine = hosted = _FakeEngine(None, None, None)
    told = [
        ("Auto-switched account", autoswitch.SwitchEvent("at-limit", {"number": 1}, {"number": 2})),
        ("Account quarantined", autoswitch.QuarantineEvent("2", "b@example.com", "invalid_grant")),
        ("All accounts exhausted", autoswitch.AllExhaustedEvent(None)),
        ("Configuration warning", autoswitch.ConfigWarningEvent("no account reports this model")),
        ("Auto-switch error", autoswitch.ErrorEvent("no reading")),
    ]
    for _subtitle, event in told:
        app._on_engine_event(event)
    app._on_engine_event(menubar.EngineStoppedEvent(hosted, "RuntimeError: synthetic failure"))
    app._rename_outcomes.append(("busy",))
    app._dashboard._fail("Terminal said no")
    app.on_sync_tick(None)
    app._make_switch_to("2")(None)
    _wait_idle(app)  # both switches asked for a refresh; its worker ends inside this test

    assert notes == [
        ("claude-swap", "Auto-switch failed to start", "no settings"),
        *(("claude-swap", subtitle, event.human()) for subtitle, event in told),
        ("claude-swap", "Auto-switch stopped", "RuntimeError: synthetic failure. Open the menu to restart it."),
        ("claude-swap", "Could not rename", "Another cswap process is busy, try again"),
        ("claude-swap", "Could not open dashboard", "Terminal said no"),
        ("claude-swap", "Account switched",
         "Switch takes effect within ~30s \u2014 restart Claude Code to apply immediately."),
    ]


# --- a dead login's panel row is urgent by its sentinel (upstream's numbered note) ----

def _adapted_with(sentinel, tmp_path):
    """The menu's own adapter over one slot (number 3) in ``sentinel``."""
    from claude_swap.models import AccountSnapshot, AccountsSnapshot
    from claude_swap.usage_store import UsageEntry

    raw = AccountsSnapshot(
        active_number=None,
        accounts=(AccountSnapshot(
            number="3", email="c@x.com", org_name="", org_uuid="", is_active=False,
            kind="oauth", switchable=True, usage=UsageEntry(sentinel=sentinel),
        ),),
        taken_at=time.time(),
    )
    return menubar._adapt_snapshot(raw, marker_path=tmp_path / "no-marker")


@pytest.mark.parametrize("sentinel, urgent", [
    ("re-login needed", True),
    ("no credentials", True),
    ("token expired", False),
])
def test_a_dead_login_row_is_urgent_by_its_sentinel_with_the_slot_number(app, tmp_path, sentinel, urgent):
    snap = _adapted_with(sentinel, tmp_path)
    (display,) = [entry[3] for entry in snap["accounts"]]
    if sentinel == "re-login needed":
        assert display.endswith(" 3")  # premise: the note names the slot
    ((_num, panel),) = app._panels_for(snap, None, time.time())
    (row,) = panel.rows
    assert (row.note, row.urgent) == (menubar.menu_note(display), urgent)


# --- the health row under external rotation (upstream's row, the fork's daemon) ----

def _top_titles(app):
    return [i.title() for i in app.menu._menu.itemArray()]


def test_under_external_rotation_there_is_no_health_row_no_mark_and_no_restart(rotation, monkeypatch):
    notes = []
    monkeypatch.setattr(rumps, "notification", lambda *a, **k: notes.append(a))
    rotation.plist.write_text("x", encoding="utf-8")
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    app.snapshot = _snap(_entry("1", "a@x.com", active=True))
    app.rebuild_menu()
    assert app._health_item is None
    assert not any(t.startswith(("Auto-switch", "\u26a0")) for t in _top_titles(app))
    assert _top_titles(app)[0].startswith("1  a@x.com")  # the accounts lead
    assert app._health_attention is False and not app.title.startswith("\u26a0")
    app.on_sync_tick(None)  # the row's own refresh finds nothing to keep current
    assert app._health_item is None and not app.title.startswith("\u26a0")
    app.on_restart_engine(None)  # a click on a row drawn before the daemon came
    assert _FakeEngine.made == [] and app._engine is None
    assert notes == []


def test_a_hosted_engines_queued_exit_raises_no_notification_once_the_daemon_appears(rotation, monkeypatch):
    # The hosted engine has queued its own exit (a failure) when the agent's
    # plist appears. One sync tick lets the engine go under the mode before it
    # reads the queue, so the exit belongs to an engine the app no longer
    # hosts: no "Auto-switch stopped" notification, and nothing to restart.
    notes = []
    monkeypatch.setattr(rumps, "notification", lambda *a, **k: notes.append(a))
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    hosted = app._engine
    assert _running(app)
    app._on_engine_event(menubar.EngineStoppedEvent(hosted, "RuntimeError: synthetic failure"))
    rotation.plist.write_text("x", encoding="utf-8")
    app.on_sync_tick(None)
    assert notes == []
    assert hosted.stopped.is_set() and app._engine is None  # let go by the mode
    assert app._engine_failure is None
    assert _FakeEngine.made == [hosted]


def test_without_the_daemon_the_health_row_keeps_upstream_s_three_states(rotation, monkeypatch):
    # The label names a daemon whose plist is absent: the mode is off.
    app = rotation(auto_switch_enabled=False, external_rotation_label=_LABEL)
    app.snapshot = _snap(_entry("1", "a@x.com", active=True))
    app.rebuild_menu()
    assert _top_titles(app)[0].startswith("Auto-switch off")
    assert app._health_item is not None and not app.title.startswith("\u26a0")

    app.settings.auto_switch_enabled = True
    app._start_engine()
    app.rebuild_menu()
    assert _running(app) and _top_titles(app)[0].startswith("Auto-switch running")

    app._stop_engine()  # enabled, and no engine: stopped, click to restart
    app.rebuild_menu()
    assert _top_titles(app)[0].startswith("\u26a0 Auto-switch stopped")
    assert app._health_attention is True and app.title.startswith("\u26a0")
    app.on_restart_engine(None)
    assert _running(app) and _top_titles(app)[0].startswith("Auto-switch running")


# --- the whole top-level menu, in both modes ------------------------------------------

_TOP_TAIL = [
    "", "Open dashboard\u2026",
    "", "Rotate to next", "Switch to best", "Next available",
    "", "Add account", "Pause / resume account", "Rename account", "Re-login account",
    "Remove account",
    "Refresh current credentials", "Switch history",
    "", "Refresh now", "Settings", "Quit",
]


def test_the_top_level_order_in_normal_mode(rotation):
    app = rotation(external_rotation_label=_LABEL)  # named, but its plist is absent
    app.snapshot = _snap(_entry("1", "a@x.com", active=True), _entry("2", "b@x.com"))
    app.rebuild_menu()
    titles = _top_titles(app)
    # The health row first, then the accounts; Refresh now kept off Quit.
    assert titles[0].startswith("Auto-switch off")
    assert [t.split("  ", 1)[0] for t in titles[2:4]] == ["1", "2"]
    assert titles[1:2] + titles[4:] == [""] + _TOP_TAIL


def test_the_top_level_order_under_external_rotation(rotation):
    rotation.plist.write_text("x", encoding="utf-8")
    app = rotation(auto_switch_enabled=True, external_rotation_label=_LABEL)
    app.snapshot = _snap(_entry("1", "a@x.com", active=True), _entry("2", "b@x.com"))
    app.rebuild_menu()
    titles = _top_titles(app)
    # No health row: the accounts lead.
    assert [t.split("  ", 1)[0] for t in titles[:2]] == ["1", "2"]
    assert titles[2:] == _TOP_TAIL


# --- Re-login account: the submenu -----------------------------------------------------
#
# Which rows, in which order and with which words is pinned in test_menubar.py
# (relogin_rows); the titles' columns and colours in test_menubar_panel_view.py.
# These pin the glue: the items the menu really holds.

_RELOGIN = "Re-login account"
_DAY = 86400.0
_NOW = time.time()  # the one moment the logins below and the submenu's times are counted from
_REAL_RELOGIN_ROWS = menubar.relogin_rows


@pytest.fixture(autouse=True)
def relogin_times_from_one_moment(monkeypatch):
    """The submenu counts its times at ``_NOW``, however long the run takes.

    Its row builder alone is given that moment. The app reads the same clock
    for its panels, its health row and its refreshes, and they keep it.
    """
    monkeypatch.setattr(
        menubar, "relogin_rows",
        lambda snap, *, names_only, now: _REAL_RELOGIN_ROWS(snap, names_only=names_only, now=_NOW),
    )


def _login_entry(num, email, left=None, alias=None, active=False):
    """A roster row whose sign-in ends ``left`` seconds after ``_NOW`` (None: not known)."""
    expires_at = None if left is None else _NOW + left
    return _entry_alias(num, email, alias, active=active) + (expires_at, False)


def _relogin_snap():
    return _snap(
        _login_entry("1", "a@example.com", 6.6 * _DAY, alias="Mon", active=True),
        _login_entry("2", "b@example.com", 20.6 * _DAY),
        _login_entry("3", "c@example.com", None, alias="Wed"),
    )


def _relogin_items(app):
    return list(_submenu(app, _RELOGIN).itemArray())


def _relogin_items_as_shown(app):
    """The items once AppKit has greyed those with nothing to do, as it does before a menu shows."""
    AppKit.NSApplication.sharedApplication()  # AppKit asks the application; with none it greys every item
    _submenu(app, _RELOGIN).update()
    return _relogin_items(app)


def test_relogin_submenu_lists_the_accounts_with_their_times(app):
    app.snapshot = _relogin_snap()
    app.rebuild_menu()
    items = _relogin_items(app)
    assert [i.title() for i in items] == [
        "1  Mon  (a@example.com)\t6d 14h", "", "2  b@example.com\t20d 14h", "3  Wed  (c@example.com)",
    ]
    assert [i.isSeparatorItem() for i in items] == [False, True, False, False]
    rows = [i for i in items if not i.isSeparatorItem()]
    assert [i.accessibilityTitle() for i in rows] == [
        "1  Mon  (a@example.com), re-login in 6d 14h",
        "2  b@example.com, re-login in 20d 14h",
        "3  Wed  (c@example.com)",
    ]
    # Plain items with the system's highlight: no view, no picture, no checkmark.
    assert [(i.view(), i.image(), i.state(), i.submenu()) for i in rows] == [(None, None, 0, None)] * 3


@pytest.fixture
def app_with_no_log_file(request, monkeypatch, tmp_path):
    """``app`` with its log kept out of every file: ``(app, left_behind)``.

    A test that builds a real switcher leaves that switcher's log file on the
    logger the whole tool shares, so whatever logs later on the same worker
    writes into that test's folder. ``left_behind`` is such a file, and stays
    away as long as nothing reaches it. The handlers are off before the app
    opens: its first reading fails and is logged. They come back after the test.
    """
    shared = logging.getLogger("claude-swap")
    left_behind = tmp_path / "left-behind.log"
    monkeypatch.setattr(shared, "handlers", [logging.FileHandler(left_behind, delay=True)])
    monkeypatch.setattr(shared, "handlers", [])
    return request.getfixturevalue("app"), left_behind


def test_relogin_times_are_counted_when_the_menu_is_built(app_with_no_log_file, monkeypatch, caplog):
    # The other tests replace the moment, so what the menu passes is pinned
    # here. The menu is drawn again an hour after its last reading, and each
    # account carries that time as its own reading's too: a time left that is
    # counted from either would be an hour too long.
    app, left_behind = app_with_no_log_file
    monkeypatch.setattr(menubar, "_adapt_snapshot", lambda raw: raw)
    read_at = time.time() - 3600
    reading = _relogin_snap()
    reading["accounts"] = [(*a[:7], read_at, *a[8:]) for a in reading["accounts"]]
    app._snapshot_source = _Source(reading)
    with monkeypatch.context() as an_hour_ago, caplog.at_level(logging.INFO, logger="claude-swap"):
        an_hour_ago.setattr(time, "time", lambda: read_at)
        app.refresh_async()
        _wait_idle(app)
    assert app._snapshot_at == read_at  # premise: the reading carries its own time
    assert len([m for m in caplog.messages if m.startswith("usage ")]) == 3  # premise: it is logged
    assert not left_behind.exists()
    handed = []
    monkeypatch.setattr(
        menubar, "relogin_rows",
        lambda snap, *, names_only, now: handed.append(([(a[0], a[7]) for a in snap["accounts"]], now)) or [],
    )
    before = time.time()
    app.rebuild_menu()
    ((accounts, moment),) = handed
    assert accounts == [("1", read_at), ("2", read_at), ("3", read_at)]  # premise: so does each account
    assert before <= moment <= time.time()


def test_relogin_submenu_follows_show_names_only(app):
    app.snapshot = _relogin_snap()
    app.on_toggle_names_only(None)  # saves the setting and draws the menu again
    rows = [i for i in _relogin_items(app) if not i.isSeparatorItem()]
    assert [i.title().split("\t")[0] for i in rows] == ["1  Mon", "2  b@example.com", "3  Wed"]
    assert rows[0].accessibilityTitle() == "1  Mon, re-login in 6d 14h"


def test_the_relogin_helper_setting_survives_a_save_by_the_app(rotation):
    app = rotation(relogin_helper="/opt/my tools/renew-login", show_names_only=False)
    app.on_toggle_names_only(None)
    saved = json.loads(rotation.settings_file.read_text(encoding="utf-8"))
    assert (saved["relogin_helper"], saved["show_names_only"]) == ("/opt/my tools/renew-login", True)


def test_relogin_titles_come_from_the_one_builder(app, monkeypatch):
    # The capture script draws what this builder makes; the menu must hold it.
    made = []
    real = pv.relogin_titles
    monkeypatch.setattr(pv, "relogin_titles", lambda rows: made.append(real(rows)) or made[-1])
    app.snapshot = _relogin_snap()
    app.rebuild_menu()
    rows = [i for i in _relogin_items(app) if not i.isSeparatorItem()]
    assert [i.attributedTitle() for i in rows] == made[-1]


def test_relogin_rows_stay_readable_when_the_columns_cannot_be_made(app, monkeypatch):
    # The whole menu is built in one go: a failure here must not empty it.
    monkeypatch.setattr(pv, "relogin_titles", lambda _rows: (_ for _ in ()).throw(RuntimeError("no columns")))
    app.snapshot = _relogin_snap()
    app.rebuild_menu()
    assert [i.title() for i in _relogin_items(app)] == [
        "1  Mon  (a@example.com)  6d 14h", "", "2  b@example.com  20d 14h", "3  Wed  (c@example.com)",
    ]
    assert _spoken_relogin_rows(app) == _SPOKEN_RELOGIN_ROWS
    assert _root_titles(app)[-1] == "Quit"


_SPOKEN_RELOGIN_ROWS = [
    "1  Mon  (a@example.com), re-login in 6d 14h", "2  b@example.com, re-login in 20d 14h", "3  Wed  (c@example.com)",
]


def _spoken_relogin_rows(app):
    return [i.accessibilityTitle() for i in _relogin_items(app) if not i.isSeparatorItem()]


def _give_unusable_titles(monkeypatch, indices):
    """The rows at ``indices`` get an object that is no title: AppKit raises on
    it, as it would on a title it cannot use."""
    real = pv.relogin_titles
    monkeypatch.setattr(
        pv, "relogin_titles", lambda rows: [object() if i in indices else t for i, t in enumerate(real(rows))]
    )


@pytest.mark.parametrize("refused, shown", [
    ({0}, ["1  Mon  (a@example.com)  6d 14h", "2  b@example.com\t20d 14h", "3  Wed  (c@example.com)"]),
    ({1}, ["1  Mon  (a@example.com)\t6d 14h", "2  b@example.com  20d 14h", "3  Wed  (c@example.com)"]),
    ({0, 1, 2}, ["1  Mon  (a@example.com)  6d 14h", "2  b@example.com  20d 14h", "3  Wed  (c@example.com)"]),
])
def test_a_relogin_row_whose_title_is_refused_keeps_its_plain_one(app, monkeypatch, refused, shown):
    _give_unusable_titles(monkeypatch, refused)
    app.snapshot = _relogin_snap()
    app.rebuild_menu()
    rows = [i for i in _relogin_items(app) if not i.isSeparatorItem()]
    assert [i.title() for i in rows] == shown
    assert _spoken_relogin_rows(app) == _SPOKEN_RELOGIN_ROWS
    assert _root_titles(app)[-1] == "Quit"
    # It keeps a title it refused, and fails on it again as it lays the menu out.
    assert [i for i, row in enumerate(rows) if row.attributedTitle() is None] == sorted(refused)
    assert _submenu(app, _RELOGIN).size().width > 0


class _StubbornItem(AppKit.NSMenuItem):
    """A native item that fails on the title of some accounts and keeps what
    it failed on: it cannot be given its plain title back either. Some spoken
    texts it does not take. With no account named it takes and refuses titles
    as AppKit does."""

    refuses_title: frozenset = frozenset()  # the numbers of the accounts
    refuses_spoken: frozenset = frozenset()  # the texts
    refuses_with: Exception | None = None  # the error it raises; None: one of its own

    def setAttributedTitle_(self, title):
        if title is not None or not _StubbornItem.refuses_title:
            objc.super(_StubbornItem, self).setAttributedTitle_(title)
            if title is None or title.string().split("  ")[0] not in _StubbornItem.refuses_title:
                return
        raise _StubbornItem.refuses_with or ValueError("this title cannot be set")

    def setAccessibilityTitle_(self, text):
        if text in _StubbornItem.refuses_spoken:
            raise _StubbornItem.refuses_with or ValueError("this text cannot be set")
        objc.super(_StubbornItem, self).setAccessibilityTitle_(text)


@pytest.fixture
def stubborn(monkeypatch):
    """Menu items that refuse what the test names: ``stubborn(title=..., spoken=...)``, with ``error``."""
    def refuse(*, title=(), spoken=(), error=None):
        monkeypatch.setattr(_StubbornItem, "refuses_title", frozenset(title))
        monkeypatch.setattr(_StubbornItem, "refuses_spoken", frozenset(spoken))
        monkeypatch.setattr(_StubbornItem, "refuses_with", error)
        monkeypatch.setattr(rumps.rumps, "NSMenuItem", _StubbornItem)
    return refuse


@pytest.mark.parametrize("refused, shown", [
    ("1", ["1  Mon  (a@example.com)  6d 14h", "2  b@example.com\t20d 14h", "3  Wed  (c@example.com)"]),
    ("2", ["1  Mon  (a@example.com)\t6d 14h", "2  b@example.com  20d 14h", "3  Wed  (c@example.com)"]),
    ("123", ["1  Mon  (a@example.com)  6d 14h", "2  b@example.com  20d 14h", "3  Wed  (c@example.com)"]),
])
def test_a_relogin_row_that_cannot_be_given_its_plain_title_back_is_made_again(app, relogins, stubborn, refused, shown):
    stubborn(title=refused)
    app.rebuild_menu()
    rows = [i for i in _relogin_items(app) if not i.isSeparatorItem()]
    assert [i.title() for i in rows] == shown
    assert [row.title()[0] for row in rows if row.attributedTitle() is None] == list(refused)
    assert _spoken_relogin_rows(app) == _SPOKEN_RELOGIN_ROWS
    assert _root_titles(app)[-1] == "Quit"
    for num in "123":
        _press_relogin(app, num)
    assert [(num, cmd) for num, cmd, _folder in relogins] == [(num, [*_OWN, "login", num]) for num in "123"]
    # The item it replaces does not stay behind in rumps' registry.
    registered = len(rumps.rumps.NSApp._ns_to_py_and_callback)
    app.rebuild_menu()
    assert len(rumps.rumps.NSApp._ns_to_py_and_callback) == registered


@pytest.mark.parametrize("no_titles, refused_twice, shown", [
    (set(), "", "1  Mon  (a@example.com)\t6d 14h"),
    ({0}, "", "1  Mon  (a@example.com)  6d 14h"),
    (set(), "1", "1  Mon  (a@example.com)  6d 14h"),
], ids=["with its columns", "with its plain title", "made again"])
def test_a_relogin_row_that_takes_no_spoken_text_loses_nothing_else(
    app, relogins, monkeypatch, stubborn, caplog, no_titles, refused_twice, shown
):
    stubborn(title=refused_twice, spoken=_SPOKEN_RELOGIN_ROWS[:1])
    _give_unusable_titles(monkeypatch, no_titles)
    with caplog.at_level(logging.DEBUG, logger="claude-swap"):
        app.rebuild_menu()
    assert ("Re-login row 1 is made again (ValueError)" in caplog.messages) is bool(refused_twice)  # premise: the path
    # Premise: row 1 did refuse its spoken text, and no other row did.
    assert [m for m in caplog.messages if "no spoken text" in m] == [
        "Re-login row 1 has no spoken text of its own (ValueError)"
    ]
    rows = [i for i in _relogin_items(app) if not i.isSeparatorItem()]
    assert [i.title() for i in rows] == [shown, "2  b@example.com\t20d 14h", "3  Wed  (c@example.com)"]
    assert _spoken_relogin_rows(app)[1:] == _SPOKEN_RELOGIN_ROWS[1:]
    assert _root_titles(app)[-1] == "Quit"
    _press_relogin(app, "1")
    assert [num for num, _cmd, _folder in relogins] == ["1"]


@pytest.mark.parametrize("entries, extra", [
    ([], {}),
    ([_entry("1", "a@example.com")], {"api_keys": frozenset({"1"})}),
    ([_entry("1", "setup-token-1@token.local")], {}),
])
def test_relogin_submenu_with_no_account_to_sign_in_is_one_greyed_row(app, entries, extra):
    app.snapshot = {**_snap(*entries), **extra}
    app.rebuild_menu()
    (item,) = _relogin_items_as_shown(app)
    assert item.title() == "No account to sign in"
    assert item.action() is None and not item.isEnabled()


# --- Re-login account: the submenu while one account is being signed in -------------------

_STOP = "Stop signing in"
_SPOKEN_WHILE_1_RUNS = ["1  Mon  (a@example.com), signing in", *_SPOKEN_RELOGIN_ROWS[1:]]


@pytest.fixture
def running(app, monkeypatch):
    """Draws the menu while account ``num`` is being signed in, as ``running(num)``; returns the items.

    The run stands still before its helper is started, until ``running.end()``.
    """
    runs, workers = app._relogin_background, []
    monkeypatch.setattr(runs, "_start_thread", workers.append)
    monkeypatch.setattr(runs, "_start_process", lambda _argv: (_ for _ in ()).throw(OSError(2, "no helper here")))
    monkeypatch.setattr(
        menubar, "relogin_rows",
        lambda snap, *, names_only, now, signing_in=None: _REAL_RELOGIN_ROWS(
            snap, names_only=names_only, now=_NOW, signing_in=signing_in
        ),
    )

    def draw(num):
        app.snapshot = _relogin_snap()
        assert runs.start(_drawn_row(app, num), ["/no/helper", num], None) is True
        app.rebuild_menu()
        return _relogin_items_as_shown(app)

    def end():
        workers.pop()()
        assert runs.take() is not None

    draw.end = end
    return draw


def _off(item):
    return item.action() is None and not item.isEnabled()


def test_no_account_is_being_signed_in_when_the_app_opens(app):
    assert app._relogin_background.running is None


@pytest.mark.parametrize("num, first, second", [
    ("1", "1  Mon  (a@example.com)\tsigning in\u2026", "2  b@example.com\t20d 14h"),
    ("2", "1  Mon  (a@example.com)\t6d 14h", "2  b@example.com\tsigning in\u2026"),
])
def test_relogin_submenu_while_an_account_is_being_signed_in(running, num, first, second):
    items = running(num)
    assert [i.title() for i in items] == [first, "", second, "3  Wed  (c@example.com)", "", _STOP]
    assert [i.isSeparatorItem() for i in items] == [False, True, False, False, True, False]
    assert all(_off(i) for i in (items[0], items[2], items[3]))
    # The command is a plain item: its title is the menu's own, with no column.
    assert items[-1].attributedTitle() is None and items[-1].view() is None


def test_relogin_submenu_is_as_it_was_once_the_sign_in_has_ended(app, running):
    app.snapshot = _relogin_snap()
    app.rebuild_menu()
    idle = [(i.title(), i.isSeparatorItem(), i.isEnabled(), i.attributedTitle()) for i in _relogin_items_as_shown(app)]
    assert running("1")[-1].title() == _STOP  # premise: it was drawn while one ran
    running.end()
    app.rebuild_menu()
    assert [
        (i.title(), i.isSeparatorItem(), i.isEnabled(), i.attributedTitle()) for i in _relogin_items_as_shown(app)
    ] == idle


@pytest.mark.parametrize("path, shown", [
    ("with its columns", ["1  Mon  (a@example.com)\tsigning in\u2026", "2  b@example.com\t20d 14h"]),
    ("no columns at all", ["1  Mon  (a@example.com)  signing in\u2026", "2  b@example.com  20d 14h"]),
    ("with its plain title", ["1  Mon  (a@example.com)  signing in\u2026", "2  b@example.com  20d 14h"]),
    ("made again", ["1  Mon  (a@example.com)  signing in\u2026", "2  b@example.com  20d 14h"]),
])
def test_a_row_that_is_off_has_no_click_on_any_path(app, running, monkeypatch, stubborn, caplog, path, shown):
    if path == "no columns at all":
        monkeypatch.setattr(pv, "relogin_titles", lambda _rows: (_ for _ in ()).throw(RuntimeError("no columns")))
    elif path == "with its plain title":
        _give_unusable_titles(monkeypatch, {0, 1, 2})
    elif path == "made again":
        stubborn(title="123")
    with caplog.at_level(logging.DEBUG, logger="claude-swap"):
        items = running("1")
    assert [m for m in caplog.messages if "is made again" in m] == (
        [f"Re-login row {n} is made again (ValueError)" for n in "123"] if path == "made again" else []
    )  # premise: the path
    rows = [i for i in items if not i.isSeparatorItem()][:-1]
    assert [i.title() for i in rows] == [*shown, "3  Wed  (c@example.com)"]
    assert all(_off(i) for i in rows)
    assert [i.accessibilityTitle() for i in rows] == _SPOKEN_WHILE_1_RUNS
    assert _root_titles(app)[-1] == "Quit"


def test_a_sign_in_can_be_stopped_when_its_account_is_gone_from_the_menu(app, running):
    running("1")
    app.snapshot = _snap()
    app.rebuild_menu()
    items = _relogin_items_as_shown(app)
    assert [i.title() for i in items] == ["No account to sign in", "", _STOP]


# --- Re-login account: the click --------------------------------------------------------

_OWN = ["/venv/bin/cswap"]


@pytest.fixture
def relogin_menu(app, monkeypatch):
    """The app with three accounts in the store and in its menu."""
    monkeypatch.setattr(menubar, "cswap_executable", lambda: list(_OWN))
    app.switcher.roster = {"1": "a@example.com", "2": "b@example.com", "3": "c@example.com"}
    app.snapshot = _relogin_snap()
    app.rebuild_menu()
    return app


@pytest.fixture
def relogins(relogin_menu, monkeypatch):
    """The re-logins the app opened: ``[(number, command, folder), ...]``. No window opens."""
    opened = []
    monkeypatch.setattr(
        menubar, "open_relogin_from_here",
        lambda num, cmd, folder: opened.append((num, cmd, folder)) or (True, "ok"),
    )
    return opened


@pytest.fixture
def notes(monkeypatch):
    shown = []
    monkeypatch.setattr(rumps, "notification", lambda *a, **k: shown.append(a))
    return shown


def _press_relogin(app, num, wait=True):
    (item,) = [i for i in _relogin_items(app) if i.title().startswith(f"{num}  ")]
    _press_menu_item(item)
    deadline = time.monotonic() + 5
    while wait and app._relogin.in_flight and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not (wait and app._relogin.in_flight)


def _usable_helper(tmp_path):
    program = tmp_path / "my tools" / "renew-login"
    program.parent.mkdir()
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    return program


def test_every_relogin_row_can_be_clicked(app, relogins):
    rows = [i for i in _relogin_items_as_shown(app) if not i.isSeparatorItem()]
    assert len(rows) == 3
    assert all(i.target() is not None and i.action() is not None and i.isEnabled() for i in rows)


def test_clicking_a_relogin_row_opens_that_accounts_login(app, relogins, notes):
    _press_relogin(app, "2")
    assert relogins == [("2", [*_OWN, "login", "2"], app.switcher.backup_dir)]
    app.on_sync_tick(None)
    assert notes == []  # success says nothing


def test_a_relogin_click_reaches_terminal_with_the_script_alone(relogin_menu, monkeypatch):
    # The whole way down, with only the last step replaced: what would open.
    ran = []

    def run(argv, **_kw):
        with open(argv[3], encoding="utf-8") as script:
            ran.append((argv[:3], script.read()))
        return type("Proc", (), {"returncode": 0, "stderr": ""})()

    monkeypatch.setattr(menubar.subprocess, "run", run)
    _press_relogin(relogin_menu, "2")
    ((argv, script),) = ran
    assert argv == ["open", "-b", "com.apple.Terminal"]
    assert "printf '%s\\n' 'cswap: re-login of account 2'\n" in script
    assert " /venv/bin/cswap login 2\n" in script


# A helper runs in the background. The run itself, its process and its signals are
# pinned in test_menubar.py; a stand-in is the process here.

class _HelperProcess:
    """The helper's process: it runs until the test ends it, or until it is told to end."""

    pid = 4242  # no signal is sent to it: see ``background``

    def __init__(self):
        self.returncode, self._ended = None, threading.Event()

    def end(self, status):
        self.returncode = status
        self._ended.set()

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if not self._ended.wait(timeout):
            raise menubar.subprocess.TimeoutExpired("the helper", timeout)
        return self.returncode


class _Background:
    """What the app's run object did, and the end of its run."""

    def __init__(self, app, helper):
        self.app, self.helper = app, helper
        self.started, self.signals, self.processes, self.threads = [], [], [], []
        self.ends_when_told = True  # False: it has work of its own to end first (``end``)
        # The processes and whether the test is over change under one lock. So
        # a start is among those that ``close`` ends, or it sees that the test
        # is over and ends its own: there is no moment between the two.
        self._lock = threading.Lock()
        self.over = False

    def start_process(self, argv):
        self.started.append(argv)
        process = _HelperProcess()
        with self._lock:
            self.processes.append(process)  # last: ``wait_for_start`` goes by it
            over = self.over
        if over:
            process.end(0)
        return process

    def signal_process(self, _pid, *, kill):
        self.signals.append("kill" if kill else "terminate")
        if self.ends_when_told:
            self.processes[-1].end(-9 if kill else -15)

    def start_thread(self, target):
        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        self.threads.append(thread)  # once it has started: one the system refused cannot be waited for

    def wait_for_start(self, count=1):
        """Until ``count`` helpers have started: the last one's process is there, to be ended."""
        assert _until(lambda: len(self.processes) == count)
        assert len(self.started) == count

    def end(self, status=0, *, ends_at=None):
        """The helper of the last run ends, having stored a sign-in that ends at ``ends_at``."""
        if ends_at is not None:
            num = self.started[-1][-1]
            self.app.switcher.sign_ins = {**self.app.switcher.sign_ins, num: ends_at}
        self.processes[-1].end(status)
        self.settle()

    def settle(self):
        """Until the worker of the last run is done: its end waits for the tick."""
        self.threads[-1].join(30)
        assert not self.threads[-1].is_alive()

    def close(self):
        """No worker outlives the test, whatever it was at."""
        with self._lock:
            self.over, there = True, list(self.processes)
        for process in there:
            process.end(0)
        for thread in self.threads:
            thread.join(30)
            assert not thread.is_alive()


def _wait_long_for_each_click(app, monkeypatch):
    """A click on a row comes back once its worker is over, which has the long
    bound to end in. ``_press_relogin`` alone would give it five seconds."""
    def start_thread(target):
        worker = threading.Thread(target=target, daemon=True)
        worker.start()
        worker.join(30)

    monkeypatch.setattr(app._relogin, "_start_thread", start_thread)


@pytest.fixture
def rows_of_a_run(monkeypatch):
    """The stand-in for the row builder above, for a menu that is drawn while a sign-in runs."""
    monkeypatch.setattr(
        menubar, "relogin_rows",
        lambda snap, *, names_only, now, signing_in=None: _REAL_RELOGIN_ROWS(
            snap, names_only=names_only, now=_NOW, signing_in=signing_in
        ),
    )


@pytest.fixture
def background(app, relogins, rows_of_a_run, monkeypatch, tmp_path):
    """The app with a usable helper set, whose background runs are stand-ins (``_Background``)."""
    helper = str(_usable_helper(tmp_path))
    app.settings.relogin_helper = helper
    app.switcher.sign_ins = {"1": _NOW + 6 * _DAY, "2": _NOW + 20 * _DAY}  # account 3's is not known
    stand_in = _Background(app, helper)
    runs = app._relogin_background
    monkeypatch.setattr(runs, "_start_process", stand_in.start_process)
    monkeypatch.setattr(runs, "_signal_process", stand_in.signal_process)
    monkeypatch.setattr(runs, "_start_thread", stand_in.start_thread)
    monkeypatch.setattr(runs, "_poll", 0.005)
    monkeypatch.setattr(runs, "_stop_wait", 30)  # no test here wants it to run out
    _wait_long_for_each_click(app, monkeypatch)
    yield stand_in
    stand_in.close()


def test_a_background_stand_in_says_that_a_helper_started_once_its_process_is_there(app, monkeypatch):
    # The worker is held while it makes the process, until the first look for it was made.
    background, real, real_until = _Background(app, "/no/helper"), _HelperProcess, _until
    making, looked, first_looks = threading.Event(), threading.Event(), []

    def make_process():
        making.set()
        looked.wait()
        return real()

    def until(holds):
        assert making.wait(30)
        first_looks.append(holds())
        looked.set()
        return real_until(holds)

    monkeypatch.setitem(globals(), "_HelperProcess", make_process)
    monkeypatch.setitem(globals(), "_until", until)
    try:
        background.start_thread(lambda: background.start_process(["/no/helper", "2"]))
        background.wait_for_start()
        assert first_looks == [False]
        assert len(background.processes) == 1 and background.started == [["/no/helper", "2"]]
    finally:
        looked.set()
        background.close()


def test_a_background_stand_in_ends_a_process_that_starts_while_the_test_ends(app):
    # The worker of a click can come to its start after the look at what runs:
    # this one does when the end of the test begins to wait for it.
    background, release = _Background(app, "/no/helper"), threading.Event()

    def late():
        release.wait()
        background.start_process(["/no/helper", "2"])

    background.start_thread(late)
    (worker,) = background.threads

    def join(timeout):
        assert background.processes == []  # premise: it looked, and found none
        release.set()
        worker.join(timeout)

    background.threads = [SimpleNamespace(join=join, is_alive=worker.is_alive)]
    try:
        background.close()
        assert [process.poll() for process in background.processes] == [0]
    finally:
        release.set()
        worker.join(30)


def test_the_end_of_a_test_does_not_wait_for_a_background_thread_the_system_refused(
    app, notes, background, monkeypatch
):
    def refuse(_thread):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(app._relogin, "_start_thread", lambda target: target())  # the click's own is not refused
    with monkeypatch.context() as refused:
        refused.setattr(threading.Thread, "start", refuse)
        _press_relogin(app, "2")
    app.on_sync_tick(None)
    assert [message for _app, _subtitle, message in notes] == [f"The helper could not be started. {_CLICK_AGAIN}"]
    background.close()  # as the end of each test does


def _relogin_titles(app):
    """The titles of the submenu as they are shown, a divider as an empty one."""
    return [i.title() for i in _relogin_items_as_shown(app)]


def _drawn_row(app, num):
    rows = _REAL_RELOGIN_ROWS(app.snapshot, names_only=app.settings.show_names_only, now=_NOW)
    return next(row for row in rows if row.num == num)


def test_a_relogin_click_runs_the_helper_in_the_background(app, relogins, notes, background):
    clicked = _drawn_row(app, "2")
    _press_relogin(app, "2")
    background.wait_for_start()
    assert background.started == [[background.helper, "2"]]
    assert app._relogin_background.running == clicked  # as it was drawn: it keeps that place while it runs
    app.on_sync_tick(None)
    assert _relogin_titles(app) == [
        "1  Mon  (a@example.com)\t6d 14h", "", "2  b@example.com\tsigning in\u2026", "3  Wed  (c@example.com)",
        "", _STOP,
    ]
    assert relogins == []  # no Terminal window,
    assert notes == []  # and no notice: the browser window that opens is the sign


def test_the_live_accounts_relogin_runs_the_helper_too_while_it_is_signed_in(app, relogins, background):
    _press_relogin(app, "1")
    background.wait_for_start()
    assert background.started == [[background.helper, "1"]] and relogins == []


@pytest.mark.parametrize("helper_still_set", [True, False])
def test_a_relogin_click_while_one_runs_is_dropped_and_says_nothing(
    app, relogins, notes, background, monkeypatch, helper_still_set
):
    # Not drawn yet, so the rows can still be clicked: a click that was on its way.
    _press_relogin(app, "2")
    background.wait_for_start()
    if not helper_still_set:
        app.settings.relogin_helper = ""  # nor does the tool's own command open its window beside it
    asked = []
    with monkeypatch.context() as watched:
        for read in ("live_login_signed_out", "read_login_expires_at"):
            watched.setattr(app.switcher, read, lambda *which, read=read: asked.append((read, *which)))
        for num in ("3", "2"):
            _press_relogin(app, num)
    assert asked == []  # nothing is chosen or prepared for it
    app.on_sync_tick(None)
    assert len(background.threads) == 1  # no run was begun for it, whose helper could start later
    assert relogins == [] and notes == []


def test_a_relogin_click_while_one_runs_still_says_that_its_account_is_gone(app, notes, background):
    # The roster is asked first, for this click as for any other.
    _press_relogin(app, "2")
    background.wait_for_start()
    app.switcher.roster = {"2": "b@example.com"}
    _press_relogin(app, "3")
    assert _refused_relogin(app, notes, "3")


def test_a_relogin_whose_time_cannot_be_read_first_runs_the_helper_in_a_window(
    app, relogins, notes, background, caplog
):
    # Nobody could tell afterwards whether it did anything, so it does not run out of sight.
    in_a_window = ("2", [background.helper, "2"], app.switcher.backup_dir)
    app.switcher.sign_ins = {"2": menubar.CredentialReadError("the login of b@example.com cannot be read")}
    with caplog.at_level(logging.DEBUG, logger="claude-swap"):
        _press_relogin(app, "2")
    assert relogins == [in_a_window]
    assert [m for m in caplog.messages if "2" in m] == [
        "When the sign-in of account 2 ends could not be read: CredentialReadError"  # and none of its words
    ]
    assert app._relogin_background.running is None
    # It leaves no mark: once the time can be read, the next click runs in the background.
    app.switcher.sign_ins = {"2": None}  # read, and not known, is no failure
    _press_relogin(app, "2")
    background.wait_for_start()
    assert background.started == [[background.helper, "2"]]
    assert relogins == [in_a_window] and notes == []


def _run_that_does_not_finish(app, background, num):
    count = len(background.started)
    _press_relogin(app, num)
    background.wait_for_start(count + 1)
    background.end(status=1)
    app.on_sync_tick(None)  # tells it, and marks the account
    app.on_sync_tick(None)  # draws the rows again


def test_after_a_run_that_did_not_finish_the_next_click_opens_the_window_once(app, relogins, background):
    _run_that_does_not_finish(app, background, "2")
    _press_relogin(app, "2")
    assert relogins == [("2", [background.helper, "2"], app.switcher.backup_dir)]
    assert app._relogin_background.running is None  # and nothing beside it in the background
    _press_relogin(app, "2")  # and the one after it is in the background again
    background.wait_for_start(2)
    assert background.started == [[background.helper, "2"]] * 2 and len(relogins) == 1


def test_a_run_that_did_not_finish_marks_its_own_account_alone(app, relogins, background):
    _run_that_does_not_finish(app, background, "2")
    _press_relogin(app, "3")
    background.wait_for_start(2)
    assert background.started == [[background.helper, "2"], [background.helper, "3"]] and relogins == []


def test_a_run_that_did_not_finish_marks_no_other_organization_of_its_address(app, relogins, background, refreshes):
    # One address in two organizations is two accounts.
    orgs, shared = {"1": "", "2": "org-a", "3": "org-b"}, "shared@example.com"
    app.switcher.roster, app.switcher.roster_orgs = {"1": "a@example.com", "2": shared, "3": shared}, orgs
    _draw_relogin_rows(app, orgs, slot2=shared, slot3=shared)
    _run_that_does_not_finish(app, background, "2")
    _press_relogin(app, "3")
    assert relogins == []
    background.wait_for_start(2)
    background.end(ends_at=_in_27_days())
    app.on_sync_tick(None)  # tells it, which takes off no mark but its own
    app.on_sync_tick(None)
    _press_relogin(app, "2")
    assert relogins == [("2", [background.helper, "2"], app.switcher.backup_dir)]
    assert background.started == [[background.helper, "2"], [background.helper, "3"]]


def test_the_window_that_does_not_open_leaves_the_mark(app, relogins, notes, background, monkeypatch):
    _run_that_does_not_finish(app, background, "2")
    del notes[:]
    with monkeypatch.context() as broken:
        broken.setattr(menubar, "open_relogin_from_here", lambda *_a: (False, "Terminal said no"))
        _press_relogin(app, "2")
    app.on_sync_tick(None)
    assert notes == [("claude-swap", "Could not open the re-login", "Terminal said no")]
    _press_relogin(app, "2")
    assert [cmd for _num, cmd, _folder in relogins] == [[background.helper, "2"]]  # the window again
    assert app._relogin_background.running is None


def test_the_window_that_does_not_open_sets_no_mark(app, relogins, notes, background, monkeypatch):
    # The click went to the window because the time could not be read, and not because of a mark.
    app.switcher.sign_ins = {"2": menubar.CredentialReadError("the login of b@example.com cannot be read")}
    with monkeypatch.context() as broken:
        broken.setattr(menubar, "open_relogin_from_here", lambda *_a: (False, "Terminal said no"))
        _press_relogin(app, "2")
    app.on_sync_tick(None)
    assert notes == [("claude-swap", "Could not open the re-login", "Terminal said no")]  # premise: it was tried
    app.switcher.sign_ins = {"2": _NOW + 20 * _DAY}
    _press_relogin(app, "2")
    assert relogins == []
    background.wait_for_start()
    assert background.started == [[background.helper, "2"]]


def test_the_tools_own_command_opens_its_window_with_a_mark_and_leaves_it(app, relogins, background, monkeypatch):
    _run_that_does_not_finish(app, background, "2")
    with monkeypatch.context() as signed_out:
        signed_out.setattr(app.switcher, "live_login_signed_out", lambda _num: True)
        _press_relogin(app, "2")
    _press_relogin(app, "2")
    # The second click is the marked account's next one with the helper as its program.
    assert [cmd for _num, cmd, _folder in relogins] == [[*_OWN, "login", "2"], [background.helper, "2"]]
    assert app._relogin_background.running is None


# How it ended: one notice on the tick, the mark, and the rows again.

def _in_27_days():
    """A sign-in that ends in 27 days and 23 hours, with half an hour of room for a slow run."""
    return time.time() + 27 * _DAY + 23 * 3600 + 1800


@pytest.fixture
def refreshes(app, monkeypatch):
    """The readings the app asked for: the generation and the cache drops there were by then."""
    asked = []
    monkeypatch.setattr(
        app, "_request_refresh", lambda: asked.append((app._snapshot_gen, app.switcher.login_cache_drops))
    )
    return asked


@pytest.mark.parametrize("names_only, num, name", [
    (False, "1", "Mon (a@example.com)"), (True, "1", "Mon"), (True, "2", "b@example.com"),
])
def test_signed_in_again_is_told_once_and_read_at_once(app, notes, background, refreshes, names_only, num, name):
    app.settings.show_names_only = names_only
    generation = app._snapshot_gen
    _press_relogin(app, num)
    background.wait_for_start()
    app.on_sync_tick(None)
    background.end(status=3, ends_at=_in_27_days())  # its status decides nothing
    assert notes == [] and refreshes == []  # the worker only stores it; the main thread shows it
    app.on_sync_tick(None)
    assert notes == [
        ("claude-swap", f"{name} is signed in again", "The sign-in lasts 27d 23h. You can close its browser window."),
    ]
    # One reading, with the cache dropped before it; one already on its way is outdated by now.
    assert refreshes == [(generation + 1, 1)]
    app.on_sync_tick(None)
    app.on_sync_tick(None)
    assert len(notes) == 1 and len(refreshes) == 1


_CLICK_AGAIN = "Click the account again to do it in a Terminal window."


@pytest.mark.parametrize("how, reason", [
    ("status 0", ""), ("status 3", ""), ("a stop", "It was stopped. "),
    ("the limit", "It took longer than 30 minutes. "), ("no start", "The helper could not be started. "),
])
def test_a_sign_in_that_did_not_finish_is_told_with_its_reason_and_the_next_click_opens_the_window(
    app, relogins, notes, background, refreshes, monkeypatch, how, reason
):
    runs, generation = app._relogin_background, app._snapshot_gen
    if how == "the limit":
        monkeypatch.setattr(runs, "_limit", 0)
    if how == "no start":
        monkeypatch.setattr(runs, "_start_process", lambda _argv: (_ for _ in ()).throw(OSError(8, "Exec format error")))
    _press_relogin(app, "1")
    if how == "a stop":
        runs.stop(runs.running)
    elif how.startswith("status"):
        background.wait_for_start()
        background.end(status=int(how[-1]))
    background.settle()
    app.on_sync_tick(None)
    app.on_sync_tick(None)
    assert notes == [
        ("claude-swap", "The sign-in of Mon (a@example.com) did not finish", f"{reason}{_CLICK_AGAIN}"),
    ]
    assert refreshes == [] and app.switcher.login_cache_drops == 0  # nothing new to read
    assert app._snapshot_gen == generation
    assert relogins == []
    _press_relogin(app, "1")
    assert relogins == [("1", [background.helper, "1"], app.switcher.backup_dir)]
    assert runs.running is None


def test_an_account_that_moved_while_it_ran_is_told_by_its_number_and_not_marked(
    app, relogins, notes, background, refreshes
):
    _press_relogin(app, "2")
    background.wait_for_start()
    roster, app.switcher.roster = app.switcher.roster, {**app.switcher.roster, "2": "new@example.com"}
    background.end(ends_at=_in_27_days())
    app.on_sync_tick(None)
    app.on_sync_tick(None)
    assert notes == [
        ("claude-swap", "The sign-in of account 2 did not finish", "The account was removed or moved while it ran."),
    ]
    assert refreshes == [] and app.switcher.login_cache_drops == 0
    app.switcher.roster = roster
    _press_relogin(app, "2")  # nothing is marked: this one is in the background too
    background.wait_for_start(2)
    assert relogins == []


def test_signed_in_again_takes_the_accounts_mark_off(app, relogins, background, refreshes):
    _run_that_does_not_finish(app, background, "2")
    marked = set(app._relogin_marks)
    assert len(marked) == 1  # premise
    app._relogin_marks.clear()
    _press_relogin(app, "2")
    background.wait_for_start(2)
    app._relogin_marks |= marked  # as it would be, had it been marked while this one ran
    background.end(ends_at=_in_27_days())
    app.on_sync_tick(None)
    assert app._relogin_marks == set()


@pytest.mark.parametrize("moment, ends_at, windows, runs", [
    # Before the mark is right, the run is still held: the click is dropped.
    ("as the mark changes", None, 0, 1), ("as the mark changes", "later", 0, 1),
    # Once the next run can start, the click finds the mark set, or taken off.
    ("as the run is given free", None, 1, 1), ("as the run is given free", "later", 0, 2),
])
def test_a_click_that_comes_while_the_tick_takes_the_end_finds_the_run_held_or_the_mark_right(
    app, relogins, background, refreshes, monkeypatch, moment, ends_at, windows, runs
):
    # The click was made on the rows of before, and its worker looks at the run
    # and at the mark in between two steps of the tick.
    row, held = _drawn_row(app, "2"), app._relogin_background
    on_its_way = [app._make_relogin(row)] * 2
    on_its_way.pop()(None)
    background.wait_for_start()
    background.end(ends_at=ends_at and _in_27_days())

    def the_click_comes():
        if on_its_way:
            on_its_way.pop()(None)  # back once its worker is over

    class Marks(set):
        def add(self, account):
            the_click_comes()
            super().add(account)

        def discard(self, account):
            the_click_comes()
            super().discard(account)

    def take(taken=held.take):
        done = taken()
        the_click_comes()
        return done

    if ends_at:
        app._relogin_marks.add(app._relogin_account(row))  # as it would be, had it been marked while this one ran
    if moment == "as the mark changes":
        monkeypatch.setattr(app, "_relogin_marks", Marks(app._relogin_marks))
    else:
        monkeypatch.setattr(held, "take", take)
    app.on_sync_tick(None)
    assert on_its_way == []  # premise
    assert (len(relogins), len(background.threads)) == (windows, runs)
    assert (held.running is not None) is (runs == 2)


@pytest.mark.parametrize("ends_at", [None, "later"], ids=["the tick sets the mark", "the tick takes the mark off"])
def test_a_click_that_found_the_run_held_is_dropped_though_the_tick_then_takes_the_end(
    app, relogins, background, refreshes, monkeypatch, ends_at
):
    # The other way round: a whole tick comes between the two looks of the
    # click. The first is at the run. Were it at the mark, the click would find
    # the run free after it, and go by a mark that the tick has changed since.
    row, held, looks = _drawn_row(app, "2"), app._relogin_background, []
    app._make_relogin(row)(None)
    background.wait_for_start()
    background.end(ends_at=ends_at and _in_27_days())

    def looked(found):
        looks.append(found)
        if len(looks) == 1:
            app.on_sync_tick(None)
        return found

    class Marks(set):
        def __contains__(self, account):
            return looked(super().__contains__(account))

    running = type(held).running
    if ends_at:
        app._relogin_marks.add(app._relogin_account(row))  # as it would be, had it been marked while this one ran
    monkeypatch.setattr(app, "_relogin_marks", Marks(app._relogin_marks))
    monkeypatch.setattr(type(held), "running", property(lambda runs: looked(running.fget(runs))))
    monkeypatch.setattr(app._relogin, "_start_thread", lambda target: target())  # the tick is the main thread's
    app._make_relogin(row)(None)
    assert (len(relogins), len(background.threads)) == (0, 1)
    assert held.running is None  # premise: the tick took the end
    assert (app._relogin_account(row) in app._relogin_marks) is (ends_at is None)


def test_the_rows_can_be_clicked_again_at_the_first_rebuild_after_the_end_was_told(app, background, refreshes):
    idle = _relogin_titles(app)
    _press_relogin(app, "2")
    background.wait_for_start()
    app.on_sync_tick(None)
    assert _relogin_titles(app)[-1] == _STOP
    background.end(ends_at=_in_27_days())
    app.on_sync_tick(None)
    assert app._relogin_background.running is None
    app.on_sync_tick(None)
    assert _relogin_titles(app) == idle
    rows = [i for i in _relogin_items_as_shown(app) if not i.isSeparatorItem()]
    assert all(i.action() is not None and i.isEnabled() for i in rows)


def test_the_notice_names_the_account_as_its_row_is_named_by_then(app, notes, background, refreshes):
    _press_relogin(app, "2")
    background.wait_for_start()
    app._apply_rename("2", "b@example.com", None, "Tue")  # while its sign-in runs
    app.settings.show_names_only = True
    background.end(ends_at=_in_27_days())
    app.on_sync_tick(None)
    assert [subtitle for _app, subtitle, _message in notes] == ["Tue is signed in again"]


@pytest.mark.parametrize("names_only, name", [(True, "Mon"), (False, "Mon (a@example.com)")])
@pytest.mark.parametrize("ends_at, told", [
    (None, "The sign-in of {} did not finish"), ("later", "{} is signed in again"),
])
def test_an_account_that_changed_its_slot_before_the_tick_is_told_by_its_name(
    app, notes, background, refreshes, names_only, name, ends_at, told
):
    # The run was judged while account Mon was in slot 1. A refresh shows it in slot 2 by the tick.
    app.settings.show_names_only = names_only
    _press_relogin(app, "1")
    background.wait_for_start()
    background.end(ends_at=ends_at and _in_27_days())
    app.snapshot = _snap(
        _login_entry("1", "b@example.com", 20.6 * _DAY),
        _login_entry("2", "a@example.com", 6.6 * _DAY, alias="Mon", active=True),
    )
    app.on_sync_tick(None)
    assert [subtitle for _app, subtitle, _message in notes] == [told.format(name)]


@pytest.mark.parametrize("names_only", [True, False])
@pytest.mark.parametrize("ends_at, told", [
    (None, ("The sign-in of account 1 did not finish", "Click the account again to do it in a Terminal window.")),
    ("later", ("Account 1 is signed in again", "The sign-in lasts 27d 23h. You can close its browser window.")),
])
def test_an_account_the_menu_does_not_hold_at_the_tick_is_told_by_its_number(
    app, notes, background, refreshes, names_only, ends_at, told
):
    # Nobody can say by then whether it had a name to be shown by, so its address does not stand in for one.
    app.settings.show_names_only = names_only
    _press_relogin(app, "1")
    background.wait_for_start()
    background.end(ends_at=ends_at and _in_27_days())
    app.snapshot = _snap(_login_entry("1", "new@example.com", 20.6 * _DAY, alias="Tue"))
    app.on_sync_tick(None)
    assert notes == [("claude-swap", *told)]


# Ending one early, and quitting while one runs.

def _start_and_draw(app, background, num):
    """Account ``num`` is being signed in, and the menu shows it; the row that stops it."""
    count = len(background.started)
    _press_relogin(app, num)
    background.wait_for_start(count + 1)
    app.on_sync_tick(None)
    return _stop_row(app)


def _stop_row(app):
    item = _relogin_items_as_shown(app)[-1]
    assert item.title() == _STOP
    return item


def test_stop_signing_in_ends_the_run_and_is_greyed_until_it_has_ended(app, notes, background):
    background.ends_when_told = False
    stop = _start_and_draw(app, background, "2")
    assert stop.target() is not None and stop.action() is not None and stop.isEnabled()
    assert stop.attributedTitle() is None and stop.view() is None  # a plain item
    drawn = _relogin_titles(app)
    _press_menu_item(stop)
    assert _until(lambda: background.signals == ["terminate"])
    app.on_sync_tick(None)
    assert _off(_stop_row(app))
    assert _relogin_titles(app) == drawn and notes == []  # it runs until it has ended

    background.end(status=0)
    app.on_sync_tick(None)
    app.on_sync_tick(None)
    assert notes == [
        ("claude-swap", "The sign-in of b@example.com did not finish", f"It was stopped. {_CLICK_AGAIN}"),
    ]
    assert _STOP not in _relogin_titles(app)
    stop = _start_and_draw(app, background, "3")  # the next one can be stopped again
    assert stop.action() is not None and stop.isEnabled()


@pytest.mark.parametrize("step", ["start", "_start_thread"])
def test_a_stop_as_soon_as_the_menu_shows_the_running_sign_in_ends_it(app, notes, background, monkeypatch, step):
    # The click's own thread is held at one point of the start, and the main
    # thread draws the menu there. It either shows no sign-in yet, or one that
    # can be stopped.
    runs = app._relogin_background
    real, shown = getattr(runs, step), []

    def held(*args):
        app.rebuild_menu()
        item = _relogin_items_as_shown(app)[-1]
        shown.append(item.title() == _STOP)
        if shown[-1]:
            _press_menu_item(item)
        return real(*args)

    monkeypatch.setattr(app._relogin, "_start_thread", lambda target: target())  # AppKit is used on this thread alone
    monkeypatch.setattr(runs, step, held)
    _press_relogin(app, "2")
    background.wait_for_start()
    if shown == [False]:  # then the first menu that does show it
        app.rebuild_menu()
        _press_menu_item(_stop_row(app))
    assert _until(lambda: background.signals == ["terminate"])
    background.settle()
    app.on_sync_tick(None)
    assert notes == [
        ("claude-swap", "The sign-in of b@example.com did not finish", f"It was stopped. {_CLICK_AGAIN}"),
    ]


def test_a_second_click_on_stop_before_it_is_greyed_does_nothing(app, background):
    background.ends_when_told = False
    stop = _start_and_draw(app, background, "2")
    _press_menu_item(stop)
    assert _until(lambda: background.signals == ["terminate"])
    _press_menu_item(stop)
    background.end(status=0)
    assert background.signals == ["terminate"]


@pytest.mark.parametrize("second", ["2", "1"], ids=["another account's", "the same account's"])
def test_the_row_that_stops_a_sign_in_does_nothing_to_the_one_that_came_after(app, background, refreshes, second):
    # Both clicks were made on the rows of one menu, and the second one's worker
    # comes late: when the tick has taken the first run's end, and before the
    # next tick draws the menu again. The row of the first run is still there.
    clicks = {num: app._make_relogin(_drawn_row(app, num)) for num in ("1", "2")}
    clicks["1"](None)
    background.wait_for_start()
    app.on_sync_tick(None)
    of_the_first = _stop_row(app)
    background.end(ends_at=_in_27_days())
    app.on_sync_tick(None)
    clicks[second](None)
    background.wait_for_start(2)
    runs = app._relogin_background
    assert runs.running.num == second  # premise
    _press_menu_item(of_the_first)
    assert runs.stopping is False
    # The one that is drawn for it does end it.
    app.on_sync_tick(None)
    _press_menu_item(_stop_row(app))
    assert runs.stopping is True


def test_a_sign_in_that_was_approved_before_the_stop_stands(app, notes, background, refreshes):
    background.ends_when_told = False
    _press_menu_item(_start_and_draw(app, background, "2"))
    assert _until(lambda: background.signals == ["terminate"])
    background.end(status=1, ends_at=_in_27_days())
    app.on_sync_tick(None)
    assert [subtitle for _app, subtitle, _message in notes] == ["b@example.com is signed in again"]


def test_quit_neither_waits_for_a_running_sign_in_nor_ends_it(app, notes, background, monkeypatch):
    _start_and_draw(app, background, "2")
    runs, sleep, here = app._relogin_background, time.sleep, threading.get_ident()
    asked = []

    class Watched:
        """The run object, as the app has it while it quits: it notes what is asked of it."""

        def __getattr__(self, name):
            asked.append(name)
            return getattr(runs, name)

    def sleep_elsewhere(seconds):
        if threading.get_ident() == here:
            pytest.fail("the quit waits")  # by sleeping, as it does for a rename
        sleep(seconds)

    with monkeypatch.context() as at_quit:
        at_quit.setattr(app, "_relogin_background", Watched())
        at_quit.setattr(time, "sleep", sleep_elsewhere)
        at_quit.setattr(app._codex, "close", lambda timeout: True)  # a wait of its own, and none for a sign-in
        quits, alerts, _took = _quit(app, monkeypatch)
    assert quits == [1] and alerts == []
    assert asked == []  # no stop, no wait and not even a look: the quit does not know of the run
    # Asked of the run: were it told to stop, its worker could send the signal at any moment after this.
    assert runs.running is not None and runs.stopping is False
    assert background.signals == [] and background.processes[-1].poll() is None
    assert notes == []


def test_the_mark_follows_its_account_to_another_slot(app, relogins, background):
    # It is the account whose sign-in did not finish, whatever its number is now.
    _run_that_does_not_finish(app, background, "2")
    app.switcher.roster = {"1": "a@example.com", "2": "c@example.com", "3": "b@example.com"}
    _draw_relogin_rows(app, None, slot2="c@example.com", slot3="b@example.com")
    _press_relogin(app, "3")
    assert relogins == [("3", [background.helper, "3"], app.switcher.backup_dir)]
    _press_relogin(app, "2")
    background.wait_for_start(2)
    assert background.started[-1] == [background.helper, "2"]


_BLANK_LOGIN = json.dumps({"claudeAiOauth": {"accessToken": "", "refreshToken": "", "expiresAt": 0}})


def _full_login(tag):
    """A login that holds tokens; its sign-in ends 20.6 days after ``_NOW`` ("20d 14h")."""
    return json.dumps({"claudeAiOauth": {
        "accessToken": f"sk-ant-oat01-{tag}", "refreshToken": f"rt-{tag}", "expiresAt": 99999999999000,
        "refreshTokenExpiresAt": int((_NOW + 20.6 * _DAY) * 1000),
    }})


def _live_login(switcher, email, login):
    """``email`` is the account in use, with ``login`` in the live store."""
    switcher._get_claude_config_path().write_text(
        json.dumps({"oauthAccount": {"emailAddress": email, "accountUuid": f"u-{email}"}}), encoding="utf-8"
    )
    switcher._write_credentials(login)


def _fill_slots(switcher, *accounts):
    """Slots 1 and up of the store hold ``accounts``, ``(address, organization)`` each, with a full login."""
    data = switcher._get_sequence_data()
    data["sequence"] = list(range(1, len(accounts) + 1))
    for num, (email, org) in zip(map(str, data["sequence"]), accounts):
        data["accounts"][num] = {
            "email": email, "uuid": f"u-{email}", "organizationUuid": org, "organizationName": "", "added": "t",
        }
        switcher._write_account_credentials(num, email, _full_login(num))
    switcher._write_json(switcher.sequence_file, data)


@pytest.fixture
def relogin_store(real_app, rows_of_a_run, monkeypatch, tmp_path):
    """The app over a real store of accounts 1 and 2, with a usable helper set:
    ``(app, switcher, helper, opened)``. No window opens and no helper runs;
    ``opened`` holds what each click would have run, ``[(number, command), ...]``.
    A helper in the background ends at once (``_tell_the_end``)."""
    app, switcher = real_app
    _fill_slots(switcher, ("a@example.com", ""), ("b@example.com", ""))
    helper = str(_usable_helper(tmp_path))
    app.settings.relogin_helper = helper
    opened = []
    monkeypatch.setattr(menubar, "cswap_executable", lambda: list(_OWN))
    monkeypatch.setattr(
        menubar, "open_relogin_from_here", lambda num, cmd, _folder: opened.append((num, cmd)) or (True, "ok")
    )

    def start_process(argv):
        opened.append((argv[-1], argv))
        process = _HelperProcess()
        process.end(0)
        return process

    workers = []

    def start_thread(target):
        worker = threading.Thread(target=target, daemon=True)
        worker.start()
        workers.append(worker)  # once it has started: one the system refused cannot be waited for

    monkeypatch.setattr(app._relogin_background, "_start_process", start_process)
    monkeypatch.setattr(app._relogin_background, "_start_thread", start_thread)
    _wait_long_for_each_click(app, monkeypatch)
    yield app, switcher, helper, opened
    # Its helper has ended, so a worker has only its look at the store left.
    for worker in workers:
        worker.join(30)
    assert not any(worker.is_alive() for worker in workers), "the worker of a background sign-in is still alive"
    # A tick that sees another account in use reads again, and so does one that
    # tells of a new sign-in. The wait is here, so a test that failed has it too.
    _wait_idle(app, timeout=30)


def _tell_the_end(app):
    """The ticks until the end of a background run was told, and the one that draws the rows again."""
    assert app._relogin_background.running is not None
    assert _until(lambda: app.on_sync_tick(None) or app._relogin_background.running is None)
    app.on_sync_tick(None)


def _draw_from_store(app, switcher, tmp_path):
    """The menu from the store as it is now; the right column of its Re-login rows by number."""
    app.snapshot = menubar._adapt_snapshot(
        switcher.accounts_snapshot(fetch=set()), marker_path=tmp_path / "no-marker"
    )
    app.rebuild_menu()
    rows = [i.title() for i in _relogin_items(app) if not i.isSeparatorItem()]
    return {title.split("  ")[0]: title.partition("\t")[2] for title in rows}


@pytest.mark.parametrize("drawn, at_the_click, runs_the_helper", [
    # The menu shows a time; the sign-in ended since. Only the tool's own
    # command brings a blank live login back.
    (("a@example.com", _full_login("live")), ("a@example.com", _BLANK_LOGIN), False),
    # It shows "needed", and the person has signed in again since,
    (("a@example.com", _BLANK_LOGIN), ("a@example.com", _full_login("live")), True),
    # or another account is in use by now: account 1's live login is no more.
    (("a@example.com", _BLANK_LOGIN), ("b@example.com", _full_login("live")), True),
], ids=["signed out since", "signed in since", "another account since"])
def test_a_relogin_click_judges_the_live_login_as_the_store_has_it_then(
    relogin_store, tmp_path, drawn, at_the_click, runs_the_helper
):
    app, switcher, helper, opened = relogin_store
    _live_login(switcher, *drawn)
    times = _draw_from_store(app, switcher, tmp_path)
    assert times["1"] == ("needed" if drawn[1] == _BLANK_LOGIN else "20d 14h")  # what the menu still shows
    _live_login(switcher, *at_the_click)

    _press_relogin(app, "1")
    if runs_the_helper:
        _tell_the_end(app)
    assert opened == [("1", [helper, "1"] if runs_the_helper else [*_OWN, "login", "1"])]


@pytest.mark.parametrize("signed_out, email, healthy", [
    ("1", "a@example.com", "2"), ("2", "b@example.com", "1"),
])
def test_a_relogin_click_asks_about_the_account_that_was_clicked(
    relogin_store, tmp_path, signed_out, email, healthy
):
    app, switcher, helper, opened = relogin_store
    _live_login(switcher, email, _BLANK_LOGIN)
    assert _draw_from_store(app, switcher, tmp_path) == {signed_out: "needed", healthy: "20d 14h"}

    _press_relogin(app, healthy)
    _tell_the_end(app)
    _press_relogin(app, signed_out)
    assert opened == [(healthy, [helper, healthy]), (signed_out, [*_OWN, "login", signed_out])]


def test_a_relogin_click_goes_by_the_account_the_live_config_names(relogin_store, tmp_path):
    # Account 1 is in use and signed out. Account 2's stored login is the same
    # blank text, so by its text alone the live login could be account 2's.
    app, switcher, helper, opened = relogin_store
    switcher._write_account_credentials("2", "b@example.com", _BLANK_LOGIN)
    _live_login(switcher, "a@example.com", _BLANK_LOGIN)
    _draw_from_store(app, switcher, tmp_path)

    _press_relogin(app, "1")
    _press_relogin(app, "2")
    _tell_the_end(app)
    assert opened == [("1", [*_OWN, "login", "1"]), ("2", [helper, "2"])]


def test_a_relogin_click_runs_the_helper_in_a_window_while_the_login_in_use_cannot_be_read(
    relogin_store, monkeypatch, tmp_path
):
    # Account 1 is in use by the live config. Whether it is by its login nobody
    # knows then, so account 2's time could be that of a login it does not use.
    app, switcher, helper, opened = relogin_store
    _live_login(switcher, "a@example.com", _full_login("live"))
    _draw_from_store(app, switcher, tmp_path)
    behind = ActiveCredentials(_full_login("behind"), keychain_unavailable=False, degraded=True)
    monkeypatch.setattr(switcher._store, "_read_active_credentials", lambda: behind)
    _press_relogin(app, "2")
    assert app._relogin_background.running is None
    assert opened == [("2", [helper, "2"])]
    assert app._relogin_marks == set()


@pytest.mark.parametrize("days_stored, told", [
    (21.6, "b@example.com is signed in again"), (None, "The sign-in of b@example.com did not finish"),
], ids=["the helper stored a login", "it stored none"])
def test_a_background_run_is_judged_by_the_store_and_not_by_the_apps_cache(
    relogin_store, notes, monkeypatch, tmp_path, days_stored, told
):
    # The app's cache is a login behind when the click comes. Were "before"
    # read from it, a helper that stored nothing would have signed in again;
    # were "after", one that did store a login would not have finished.
    app, switcher, _helper, _opened = relogin_store
    another_program = ClaudeAccountSwitcher()  # the same store, and a cache of its own

    def store(days):
        login = json.loads(_full_login("2"))
        login["claudeAiOauth"]["refreshTokenExpiresAt"] = int((_NOW + days * _DAY) * 1000)
        another_program._write_account_credentials("2", "b@example.com", json.dumps(login))

    def helper(_argv):
        if days_stored:
            store(days_stored)
        process = _HelperProcess()
        process.end(0)
        return process

    monkeypatch.setattr(app._relogin_background, "_start_process", helper)
    store(10.6)
    assert _draw_from_store(app, switcher, tmp_path)["2"] == "10d 14h"
    store(20.6)
    assert _draw_from_store(app, switcher, tmp_path)["2"] == "10d 14h"  # premise: the cache is behind

    _press_relogin(app, "2")
    _tell_the_end(app)
    assert [subtitle for _app, subtitle, _message in notes] == [told]
    if days_stored:  # and the views read the new login at once
        assert _draw_from_store(app, switcher, tmp_path)["2"] == "21d 14h"


# The accounts whose slots change hands. One address in two organizations is two accounts.
_two_accounts = pytest.mark.parametrize("first, second", [
    (("a@example.com", ""), ("b@example.com", "")),
    (("shared@example.com", "org-a"), ("shared@example.com", "org-b")),
], ids=["two addresses", "one address in two organizations"])


@_two_accounts
def test_a_relogin_click_starts_nothing_when_its_slot_changes_hands_before_its_time_is_read(
    relogin_store, notes, monkeypatch, tmp_path, first, second
):
    # The roster check of the click found account 1 in slot 1, and the program
    # was chosen for it. The look for "before" is the last one of the app, and
    # finds account 2 there: ``<helper> 1`` would sign in that one.
    app, switcher, _helper, opened = relogin_store
    _fill_slots(switcher, first, second)
    _draw_from_store(app, switcher, tmp_path)
    another_program, read = ClaudeAccountSwitcher(), switcher.read_login_expires_at

    def read_after_an_exchange(*which):
        another_program.swap_accounts("1", "2")
        return read(*which)

    monkeypatch.setattr(switcher, "read_login_expires_at", read_after_an_exchange)
    _press_relogin(app, "1")
    assert opened == [] and app._relogin_background.running is None  # no window, and nothing in the background
    assert _refused_relogin(app, notes, "1")
    assert app._relogin_marks == set()
    assert _STOP not in _relogin_titles(app)


@_two_accounts
@pytest.mark.parametrize("before_look, told", [
    (1, ("The sign-in of account 1 did not finish", "The account was removed or moved while it ran.")),
    (2, ("The sign-in of {} did not finish", "Click the account again to do it in a Terminal window.")),
], ids=["before the look", "after the look"])
def test_who_holds_the_slot_and_when_its_sign_in_ends_come_from_one_look_at_the_end(
    relogin_store, notes, monkeypatch, tmp_path, before_look, told, first, second
):
    # Slots 1 and 2 are exchanged once the helper has ended, and account 2's
    # sign-in ends later than account 1's. Asked for its holder in one look and
    # for its login in the next, slot 1 would say that account 1 is renewed.
    app, switcher, _helper, _opened = relogin_store
    _fill_slots(switcher, first, second)
    later = json.loads(_full_login("2"))
    later["claudeAiOauth"]["refreshTokenExpiresAt"] = int((_NOW + 25.6 * _DAY) * 1000)
    switcher._write_account_credentials("2", second[0], json.dumps(later))
    _draw_from_store(app, switcher, tmp_path)
    workers, looks = [], []
    monkeypatch.setattr(app._relogin_background, "_start_thread", workers.append)
    _press_relogin(app, "1")
    another_program, roster = ClaudeAccountSwitcher(), switcher._get_sequence_data

    def look():
        looks.append(1)
        if len(looks) == before_look:
            another_program.swap_accounts("1", "2")
        return roster()

    monkeypatch.setattr(switcher, "_get_sequence_data", look)
    workers.pop()()  # the whole run, on this thread
    monkeypatch.setattr(switcher, "_get_sequence_data", roster)
    app.on_sync_tick(None)
    assert notes == [("claude-swap", told[0].format(first[0]), told[1])]
    assert len(looks) == 1


def _live_login_unread(_num):
    raise menubar.ClaudeSwitchError("~/.claude.json exists but could not be parsed")


@pytest.mark.parametrize("answer", [lambda _num: None, _live_login_unread], ids=["cannot tell", "raises"])
def test_a_relogin_click_that_cannot_read_the_live_login_is_the_tools_own(
    app, relogins, notes, tmp_path, monkeypatch, caplog, answer
):
    # Its command is right for every account; the helper's only for one that
    # is not the signed-out live one.
    app.settings.relogin_helper = str(_usable_helper(tmp_path))
    monkeypatch.setattr(app.switcher, "live_login_signed_out", answer)
    with caplog.at_level(logging.WARNING, logger="claude-swap"):
        _press_relogin(app, "2")
    app.on_sync_tick(None)
    assert relogins == [("2", [*_OWN, "login", "2"], app.switcher.backup_dir)]
    assert notes == [] and caplog.records == []  # nothing is wrong with the helper, or with the click


def test_a_relogin_click_without_a_helper_leaves_the_live_login_unread(app, relogins, monkeypatch):
    # There is nothing to choose, so the keychain is not asked.
    monkeypatch.setattr(app.switcher, "live_login_signed_out", lambda _num: pytest.fail("the live login was read"))
    _press_relogin(app, "1")
    assert [cmd for _num, cmd, _folder in relogins] == [[*_OWN, "login", "1"]]


def test_an_unusable_helper_is_named_in_the_log_once_for_each_reason(app, relogins, tmp_path, caplog):
    def warnings():
        return [r.getMessage() for r in caplog.records if "relogin_helper" in r.getMessage()]

    program = tmp_path / "my tools" / "renew-login"
    app.settings.relogin_helper = str(program)
    with caplog.at_level(logging.WARNING, logger="claude-swap"):
        _press_relogin(app, "2")
        _press_relogin(app, "3")
        assert len(warnings()) == 1 and "no such file" in warnings()[0]
        program.mkdir(parents=True)
        _press_relogin(app, "2")
        _press_relogin(app, "2")
        assert len(warnings()) == 2 and "not a regular file" in warnings()[1]
        app.settings.relogin_helper = "renew-login"  # another value: its own warning
        _press_relogin(app, "2")
        assert len(warnings()) == 3 and "not an absolute path" in warnings()[2]
    assert {cmd[0] for _num, cmd, _folder in relogins} == set(_OWN)  # every click still started a login
    assert len(relogins) == 5


def test_each_unusable_helper_is_warned_of_once_with_its_value_and_its_reason(app, relogins, tmp_path, caplog):
    locked = _usable_helper(tmp_path)
    locked.chmod(0o644)
    dangling = tmp_path / "link"
    dangling.symlink_to(tmp_path / "gone")
    unusable = [
        (tmp_path / "missing", "no such file"),
        (tmp_path / "missing too", "no such file"),  # another value for the same reason
        (dangling, "no such file"),
        (locked, "not executable"),
    ]
    with caplog.at_level(logging.WARNING, logger="claude-swap"):
        for _ in range(2):  # the second time round the log has each already
            for helper, _reason in unusable:
                app.settings.relogin_helper = str(helper)
                _press_relogin(app, "2")
    assert [r.getMessage() for r in caplog.records] == [
        f"relogin_helper {str(helper)!r} is not used ({reason}); running cswap login instead"
        for helper, reason in unusable
    ]
    assert [cmd for _num, cmd, _folder in relogins] == [[*_OWN, "login", "2"]] * 8


@pytest.mark.parametrize("roster", [
    {"1": "a@example.com"},                                          # removed
    {"1": "a@example.com", "2": "new@example.com"},                  # its slot holds another account
    {},
])
def test_a_relogin_of_an_account_that_left_its_slot_starts_nothing(app, relogins, notes, roster):
    app.switcher.roster = roster  # since the row was drawn
    _press_relogin(app, "2")
    assert relogins == []
    assert notes == []  # the worker only stores it; the main thread shows it
    app.on_sync_tick(None)
    ((_app, title, message),) = notes
    assert title == "Could not open the re-login"
    assert message == "Account 2 was removed or moved since the menu was drawn. Nothing was started."
    app.on_sync_tick(None)
    assert len(notes) == 1


def _draw_relogin_rows(app, orgs, **emails):
    """The menu again, from a snapshot with these organizations (None: it carries none)."""
    snap = _relogin_snap()
    if orgs is not None:
        snap["orgs"] = orgs
    snap["accounts"] = [(e[0], emails.get(f"slot{e[0]}", e[1]), *e[2:]) for e in snap["accounts"]]
    app.snapshot = snap
    app.rebuild_menu()


def _refused_relogin(app, notes, num):
    """The click's refusal, as the next tick shows it."""
    app.on_sync_tick(None)
    return notes == [(
        "claude-swap", "Could not open the re-login",
        f"Account {num} was removed or moved since the menu was drawn. Nothing was started.",
    )]


@pytest.mark.parametrize("drawn, stored", [
    ("org-a", {"2": "org-b"}),
    ("org-a", {"2": ""}),
    ("org-a", {}),              # its record names no organization
    ("", {"2": "org-b"}),
])
def test_a_relogin_of_the_same_address_in_another_organization_starts_nothing(app, relogins, notes, drawn, stored):
    # The slot was given to another account since the row was drawn: the same
    # address in another organization is one.
    _draw_relogin_rows(app, {"1": "", "2": drawn, "3": ""})
    app.switcher.roster_orgs = stored
    _press_relogin(app, "2")
    assert relogins == []
    assert _refused_relogin(app, notes, "2")


@pytest.mark.parametrize("drawn, stored", [
    ("org-b", {"2": "org-b"}),
    ("", {}),                   # no organization: a record without the key,
    ("", {"2": ""}),            # with an empty one,
    ("", {"2": None}),          # and with a null
])
def test_a_relogin_of_the_same_account_in_its_organization_starts(app, relogins, notes, drawn, stored):
    _draw_relogin_rows(app, {"1": "org-a", "2": drawn, "3": "org-c"})
    app.switcher.roster_orgs = stored
    _press_relogin(app, "2")
    app.on_sync_tick(None)
    assert relogins == [("2", [*_OWN, "login", "2"], app.switcher.backup_dir)]
    assert notes == []


def test_a_relogin_row_without_a_known_organization_goes_by_the_address(app, relogins, notes):
    # The store's rule for a caller that never saw an organization.
    _draw_relogin_rows(app, None)
    app.switcher.roster_orgs = {"2": "org-b"}
    _press_relogin(app, "2")
    app.on_sync_tick(None)
    assert [num for num, _cmd, _folder in relogins] == ["2"] and notes == []
    app.switcher.roster = {**app.switcher.roster, "2": "new@example.com"}
    _press_relogin(app, "2")
    assert len(relogins) == 1
    assert _refused_relogin(app, notes, "2")


@pytest.mark.parametrize("second, third", [
    (("b@example.com", ""), ("c@example.com", "")),
    (("shared@example.com", "org-a"), ("shared@example.com", "org-b")),
])
def test_a_relogin_does_not_follow_an_account_to_another_slot(app, relogins, notes, second, third):
    # Slots 2 and 3 were exchanged since the row was drawn. A rename follows
    # its account; the re-login's command names a slot, and the person chose
    # the row by its number.
    _draw_relogin_rows(app, {"1": "", "2": second[1], "3": third[1]}, slot2=second[0], slot3=third[0])
    app.switcher.roster = {"1": "a@example.com", "2": third[0], "3": second[0]}
    app.switcher.roster_orgs = {"2": third[1], "3": second[1]}
    _press_relogin(app, "2")
    assert relogins == []
    assert _refused_relogin(app, notes, "2")


def test_a_relogin_with_an_unreadable_roster_starts_nothing_and_says_why(app, relogins, notes, monkeypatch):
    def torn():
        raise menubar.ClaudeSwitchError("sequence.json exists but could not be parsed")

    monkeypatch.setattr(app.switcher, "_get_sequence_data", torn)
    _press_relogin(app, "2")
    app.on_sync_tick(None)
    assert relogins == []
    assert notes == [("claude-swap", "Could not open the re-login", "sequence.json exists but could not be parsed")]


@pytest.mark.parametrize("num", ["work", "02"])
def test_a_relogin_of_a_slot_that_is_not_a_number_starts_nothing(app, relogins, notes, monkeypatch, num):
    # Such a slot has no row; a start for it says so and opens no window. The
    # worker runs once the start has returned, as on its own thread: the
    # start's own guard is over by then, and what the worker lets out is lost.
    app.switcher.roster = {**app.switcher.roster, num: "a@example.com"}
    workers = []
    monkeypatch.setattr(app._relogin, "_start_thread", workers.append)
    assert app._relogin.start(replace(_drawn_row(app, "1"), num=num)) is True
    workers.pop()()
    assert app._relogin.in_flight is False  # free at once
    assert relogins == []

    _press_relogin(app, "2", wait=False)  # and the next click works
    workers.pop()()
    assert relogins == [("2", [*_OWN, "login", "2"], app.switcher.backup_dir)]

    refusal = ("claude-swap", "Could not open the re-login", f"'{num}' is not an account number. Nothing was started.")
    assert notes == []  # the worker only stores it; the main thread shows it
    app.on_sync_tick(None)
    assert notes == [refusal]
    app.on_sync_tick(None)
    assert notes == [refusal]


def test_a_failed_relogin_window_is_one_notification_under_its_own_title(app, relogins, notes, monkeypatch):
    monkeypatch.setattr(menubar, "open_relogin_from_here", lambda *_a: (False, "Terminal said no"))
    monkeypatch.setattr(menubar, "_open_dashboard_from_here", lambda _folder: (False, "nor to this"))
    _press_relogin(app, "2")
    assert notes == []
    app.on_sync_tick(None)
    app.on_sync_tick(None)
    assert notes == [("claude-swap", "Could not open the re-login", "Terminal said no")]
    # Both launchers can fail between two ticks: each says so under its title.
    _press_relogin(app, "2")
    _press_menu_item(_root_item(app, _DASHBOARD))
    _dashboard_settled(app)
    app.on_sync_tick(None)
    assert notes[1:] == [
        ("claude-swap", "Could not open dashboard", "nor to this"),
        ("claude-swap", "Could not open the re-login", "Terminal said no"),
    ]


def test_two_failed_relogin_starts_before_a_tick_are_two_notifications(app, relogins, notes):
    # Both rows are of accounts that left the store since the menu was drawn.
    app.switcher.roster = {"1": "a@example.com"}
    _press_relogin(app, "3")
    _press_relogin(app, "2")
    assert relogins == [] and notes == []
    app.on_sync_tick(None)
    assert notes == [
        ("claude-swap", "Could not open the re-login",
         f"Account {num} was removed or moved since the menu was drawn. Nothing was started.")
        for num in ("3", "2")
    ]
    app.on_sync_tick(None)
    assert len(notes) == 2


def test_a_second_relogin_click_is_dropped_while_the_first_window_opens(app, relogins, monkeypatch):
    release, opened = threading.Event(), []
    monkeypatch.setattr(
        menubar, "open_relogin_from_here",
        lambda num, *_a: opened.append(num) or release.wait(5) and (True, "ok"),
    )
    _press_relogin(app, "2", wait=False)
    _press_relogin(app, "3", wait=False)
    release.set()
    deadline = time.monotonic() + 5
    while app._relogin.in_flight and time.monotonic() < deadline:
        time.sleep(0.01)
    assert opened == ["2"]
    _press_relogin(app, "3")
    assert opened == ["2", "3"]  # a later click works again


def test_nothing_about_a_relogin_happens_without_a_click(app, relogins, notes, monkeypatch, tmp_path):
    # Drawing the submenu and the ticks read no roster, judge no helper and say nothing.
    monkeypatch.setattr(app.switcher, "_get_sequence_data", lambda: pytest.fail("the roster was read"))
    monkeypatch.setattr(app.switcher, "live_login_signed_out", lambda _num: pytest.fail("the live login was read"))
    monkeypatch.setattr(app.switcher, "read_login_expires_at", lambda *_which: pytest.fail("a login was read"))
    monkeypatch.setattr(menubar, "relogin_helper_problem", lambda _path: pytest.fail("the helper was judged"))
    app.settings.relogin_helper = str(tmp_path / "missing")
    app.rebuild_menu()
    app.on_sync_tick(None)
    assert relogins == [] and notes == []


# What the log has of an error the item meets outside a background run, whose own
# lines are pinned in test_menubar.py: at the two reads of a click, and as its
# submenu is drawn. Each place, and the lines it leaves with the error's name in them.
_MET_BY_THE_ITEM = [
    pytest.param("live_login_signed_out", ["The live login of account 2 could not be read: {}"], id="live-login"),
    pytest.param("read_login_expires_at", ["When the sign-in of account 2 ends could not be read: {}"], id="time-first"),
    pytest.param("relogin_titles", ["Re-login rows have no right column ({}); plain titles"], id="columns"),
    pytest.param("title", [
        "Re-login row 2 has no right column ({}); plain title", "Re-login row 2 is made again ({})",
    ], id="title"),
    pytest.param("spoken", ["Re-login row 2 has no spoken text of its own ({})"], id="spoken-text"),
]


@pytest.fixture
def item_meets(app, relogins, notes, background, stubborn, monkeypatch):
    """The item meets ``error`` at ``place``, as ``item_meets(place, error)``, and goes on as it must."""
    def meets(place, error):
        def fail(*_what):
            raise error

        if place in ("live_login_signed_out", "read_login_expires_at"):
            monkeypatch.setattr(app.switcher, place, fail)
            _press_relogin(app, "2")
            program = [*_OWN, "login"] if place == "live_login_signed_out" else [background.helper]
            assert relogins == [("2", [*program, "2"], app.switcher.backup_dir)]  # its Terminal window
            assert app._relogin_background.running is None and app._relogin.take_error() is None and notes == []
            return
        if place == "relogin_titles":
            monkeypatch.setattr(pv, place, fail)
        else:
            stubborn(**{place: {"title": "2", "spoken": _SPOKEN_RELOGIN_ROWS[1:2]}[place]}, error=error)
        app.rebuild_menu()
        assert [i.title()[:1] for i in _relogin_items(app)] == ["1", "", "2", "3"]
        assert _root_titles(app)[-1] == "Quit"

    return meets


@pytest.mark.parametrize("place, lines", _MET_BY_THE_ITEM)
@pytest.mark.parametrize("error, name", [
    pytest.param(lambda said: FileNotFoundError(2, said, said), "FileNotFoundError", id="of-a-trusted-module"),
    pytest.param(_named_after, "Exception", id="named-after-a-secret"),
    pytest.param(lambda said: _nameless("__name__", said), "Exception", id="whose-name-cannot-be-read"),
    pytest.param(lambda said: _nameless("__qualname__", said), "Exception", id="whose-full-name-cannot-be-read"),
])
def test_a_line_of_the_relogin_item_names_an_error_by_the_logs_own_rule(item_meets, caplog, place, lines, error, name):
    for logger in (None, "claude-swap"):
        caplog.set_level(1, logger=logger)
    secret = _secret()
    item_meets(place, error(secret))
    assert _told_of(caplog, secret) == []
    starts = ("The live login", "When the sign-in", "Re-login row")
    assert [m for m in caplog.messages if m.startswith(starts)] == [line.format(name) for line in lines]


@pytest.mark.parametrize("place, lines", _MET_BY_THE_ITEM)
def test_a_log_that_cannot_be_written_prints_no_words_of_an_error_the_item_met(
    item_meets, caplog, capsys, place, lines
):
    secret = _secret()
    with _full_log(caplog):
        item_meets(place, RuntimeError(secret))
    printed = capsys.readouterr().err
    for line in lines:
        assert line.replace("2", "%s").format("%s") in printed  # premise: the line was tried
    assert secret not in printed
