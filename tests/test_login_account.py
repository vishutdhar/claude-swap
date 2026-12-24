"""`cswap login` (ClaudeAccountSwitcher.login_account).

The sign-in itself is `signin.run`, replaced here by the `SignIn` it would
return; these tests are about which slot a completed sign-in lands in and
what is left untouched.
"""
import errno
import json
import os
from functools import partial
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import credentials, macos_keychain, signin
from claude_swap.exceptions import (
    ConfigError,
    CredentialReadError,
    SignInError,
    SwitchError,
    ValidationError,
)
from claude_swap.json_output import USAGE_NO_CREDENTIALS, USAGE_RELOGIN_REQUIRED
from claude_swap.models import Platform
from claude_swap.paths import get_credentials_path
from claude_swap.switcher import ClaudeAccountSwitcher, LoginExpiry

REQUIRE_CODE_INPUT = signin.require_code_input


@pytest.fixture(autouse=True)
def code_input(monkeypatch):
    """A terminal to paste the code into, whatever the test runner's own
    standard input is."""
    monkeypatch.setattr(signin, "require_code_input", lambda: None)


@pytest.fixture
def null_input(monkeypatch):
    """Standard input is the null device, as in a coding agent's shell tool."""
    fd = os.open(os.devnull, os.O_RDONLY)
    monkeypatch.setattr(signin, "require_code_input", partial(REQUIRE_CODE_INPUT, fd))
    yield
    os.close(fd)


def _creds(tag: str) -> str:
    return json.dumps({"claudeAiOauth": {
        "accessToken": f"sk-ant-oat01-{tag}", "refreshToken": f"rt-{tag}",
        "expiresAt": 99999999999000}})


def _account(email: str, org: str, uuid: str) -> dict:
    return {
        "emailAddress": email, "accountUuid": uuid,
        "organizationUuid": org, "organizationName": f"{org} name" if org else "",
    }


def _sign_in(email: str, org: str, uuid: str, tag: str = "new") -> signin.SignIn:
    account = _account(email, org, uuid)
    return signin.SignIn(
        email=email,
        organization_uuid=org,
        organization_name=account["organizationName"],
        account_uuid=uuid,
        credentials=_creds(tag),
        config=json.dumps({"oauthAccount": account}),
    )


A = ("a@example.com", "org-a", "u-a")
B = ("b@example.com", "org-b", "u-b")
C = ("c@example.com", "org-c", "u-c")


def _switcher(temp_home: Path, *, live=A, stored=((1, A),)) -> ClaudeAccountSwitcher:
    """A switcher whose live login is ``live`` and whose slots are ``stored``."""
    s = ClaudeAccountSwitcher()
    s._setup_directories()
    s._init_sequence_file()
    if live is not None:
        s._get_claude_config_path().write_text(
            json.dumps({"oauthAccount": _account(*live), "numStartups": 7}),
            encoding="utf-8",
        )
    data = s._get_sequence_data()
    for num, (email, org, uuid) in stored:
        data["accounts"][str(num)] = {
            "email": email, "uuid": uuid, "organizationUuid": org,
            "organizationName": f"{org} name", "added": "2026-01-01T00:00:00Z",
        }
        data["sequence"].append(num)
        s._write_account_credentials(str(num), email, _creds(f"old{num}"))
        s._write_account_config(
            str(num), email, json.dumps({"oauthAccount": _account(email, org, uuid)})
        )
        if live is not None and (email, org) == live[:2]:
            data["activeAccountNumber"] = num
    s._write_json(s.sequence_file, data)
    return s


def _login(s: ClaudeAccountSwitcher, result, *args, **kwargs):
    with patch("claude_swap.signin.run", return_value=result) as run:
        s.login_account(*args, **kwargs)
    return run


# -- a new account -----------------------------------------------------------


def test_a_new_account_gets_the_next_slot_and_is_not_activated(
    temp_home: Path, capsys
):
    s = _switcher(temp_home)
    live_before = s._get_claude_config_path().read_bytes()

    _login(s, _sign_in(*B))

    data = s._get_sequence_data()
    assert data["accounts"]["2"]["email"] == "b@example.com"
    assert data["accounts"]["2"]["uuid"] == "u-b"
    assert data["accounts"]["2"]["organizationUuid"] == "org-b"
    assert data["sequence"] == [1, 2]
    assert s._read_account_credentials("2", "b@example.com") == _creds("new")
    stored_config = json.loads(s._read_account_config("2", "b@example.com"))
    assert stored_config["oauthAccount"]["emailAddress"] == "b@example.com"
    # The login Claude Code is using, and cswap's record of it, are untouched.
    assert data["activeAccountNumber"] == 1
    assert s._get_claude_config_path().read_bytes() == live_before
    out = capsys.readouterr().out
    assert "Added" in out and "Account 2" in out
    assert "still signed in as a@example.com" in out
    assert "cswap switch 2" in out


def test_a_new_account_with_no_live_login_says_how_to_start_using_it(
    temp_home: Path, capsys
):
    s = _switcher(temp_home, live=None, stored=())

    _login(s, _sign_in(*B))

    assert s._get_sequence_data()["accounts"]["1"]["email"] == "b@example.com"
    assert s._get_sequence_data()["activeAccountNumber"] is None
    out = capsys.readouterr().out
    assert "Claude Code is not signed in" in out and "cswap switch 1" in out


def test_the_same_address_in_another_organization_is_a_new_account(temp_home: Path):
    s = _switcher(temp_home)

    _login(s, _sign_in("a@example.com", "org-other", "u-a2"))

    accounts = s._get_sequence_data()["accounts"]
    assert accounts["2"]["organizationUuid"] == "org-other"
    assert s._read_account_credentials("1", "a@example.com") == _creds("old1")


def test_an_alias_is_set_on_the_new_account(temp_home: Path):
    s = _switcher(temp_home)

    _login(s, _sign_in(*B), alias="Work")

    # An alias keeps the case it was typed in; lookups fold case.
    assert s._get_sequence_data()["accounts"]["2"]["alias"] == "Work"


def test_an_alias_another_account_holds_stores_nothing(temp_home: Path):
    s = _switcher(temp_home)
    s.set_alias("1", "work")

    with pytest.raises(ValidationError, match="already used by account 1"):
        _login(s, _sign_in(*B), alias="work")

    assert "2" not in s._get_sequence_data()["accounts"]


def test_the_email_hint_is_passed_to_the_sign_in(temp_home: Path):
    s = _switcher(temp_home)

    run = _login(s, _sign_in(*B), email="b@example.com", sso=True)

    run.assert_called_once_with(
        s.backup_dir, email="b@example.com", sso=True, open_browser=False
    )


def test_the_link_is_left_to_the_person_unless_the_browser_is_asked_for(
    temp_home: Path, capsys
):
    """By default the sign-in says where to open the link; with the browser
    asked for, that is passed on and the instruction is not printed."""
    s = _switcher(temp_home)

    _login(s, _sign_in(*B))
    assert "private window" in capsys.readouterr().out.split("Added")[0]

    run = _login(s, _sign_in(*C), open_browser=True)
    run.assert_called_once_with(s.backup_dir, email=None, sso=False, open_browser=True)
    assert "Open the link below" not in capsys.readouterr().out


def test_a_sign_in_with_nowhere_to_paste_the_code_is_refused_before_it_starts(
    temp_home: Path, null_input, capsys
):
    """Claude Code would wait for the code forever: the error is all that
    is printed."""
    s = _switcher(temp_home)

    with patch("claude_swap.signin.run") as run:
        with pytest.raises(SignInError, match="nowhere to paste"):
            s.login_account()

    run.assert_not_called()
    assert capsys.readouterr().out == ""
    assert list(s._get_sequence_data()["accounts"]) == ["1"]


def test_with_the_browser_no_code_is_needed(temp_home: Path, null_input):
    """The browser hands the sign-in back to Claude Code by itself."""
    s = _switcher(temp_home)

    run = _login(s, _sign_in(*B), open_browser=True)

    run.assert_called_once()
    assert list(s._get_sequence_data()["accounts"]) == ["1", "2"]


def test_the_instruction_names_the_account_being_signed_in_again(
    temp_home: Path, capsys
):
    s = _switcher(temp_home, stored=((1, A), (2, B)))

    _login(s, _sign_in(*B), "2")

    assert "sign in as b@example.com" in capsys.readouterr().out


def test_a_sign_in_as_another_address_than_asked_stores_nothing(temp_home: Path):
    s = _switcher(temp_home)

    with pytest.raises(SignInError, match="not c@example.com") as e:
        _login(s, _sign_in(*B), email="c@example.com")

    assert "private window" in str(e.value)
    assert list(s._get_sequence_data()["accounts"]) == ["1"]


def test_a_cancelled_sign_in_changes_nothing(temp_home: Path, capsys):
    s = _switcher(temp_home)
    before = s.sequence_file.read_bytes()

    _login(s, None)

    assert s.sequence_file.read_bytes() == before
    assert "cancelled" in capsys.readouterr().out.lower()


# -- an account that already has a slot --------------------------------------


def test_an_idle_account_gets_the_new_login_without_naming_it(
    temp_home: Path, capsys
):
    """Its stored login can be dead without cswap knowing (#674), so the
    login that just came back replaces it. The live login is not touched,
    and the output says how to sign in a different account."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(_creds("live1"))
    s.set_alias("2", "spare")
    live_config = s._get_claude_config_path().read_bytes()

    with patch.object(s._usage_store, "clear_dead_token") as clear, \
         patch.object(s, "_activate_stored_login") as activate:
        _login(s, _sign_in(*B))

    assert s._read_account_credentials("2", "b@example.com") == _creds("new")
    clear.assert_called_once_with(["2"], {"2": ("b@example.com", "org-b")})
    activate.assert_not_called()
    data = s._get_sequence_data()
    assert list(data["accounts"]) == ["1", "2"]
    assert data["accounts"]["2"]["alias"] == "spare"
    assert data["activeAccountNumber"] == 1
    assert s._read_active_credentials().value == _creds("live1")
    assert s._get_claude_config_path().read_bytes() == live_config
    out = capsys.readouterr().out
    assert "Updated credentials" in out and "Account 2" in out
    assert "private window" in out


def test_naming_the_account_replaces_even_a_healthy_login(temp_home: Path):
    s = _switcher(temp_home, stored=((1, A), (2, B)))

    run = _login(s, _sign_in(*B), "2")

    assert s._read_account_credentials("2", "b@example.com") == _creds("new")
    # The stored address is what gets pre-filled on the sign-in page.
    run.assert_called_once_with(
        s.backup_dir, email="b@example.com", sso=False, open_browser=False
    )


def test_naming_an_account_and_signing_in_as_another_stores_nothing(
    temp_home: Path,
):
    """Neither the named slot nor a new one: the person asked for account 2."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))

    with pytest.raises(SignInError, match="Account 2 is b@example.com") as e:
        _login(s, _sign_in(*C), "2")

    assert "c@example.com" in str(e.value)
    assert s._read_account_credentials("2", "b@example.com") == _creds("old2")
    assert list(s._get_sequence_data()["accounts"]) == ["1", "2"]


def test_an_account_can_be_named_by_alias(temp_home: Path):
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s.set_alias("2", "spare")

    _login(s, _sign_in(*B), "spare")

    assert s._read_account_credentials("2", "b@example.com") == _creds("new")


@pytest.mark.parametrize("named", [True, False])
def test_an_address_that_now_belongs_to_another_account_stores_nothing(
    temp_home: Path, named
):
    """Same address and organization, another account id: the slot's login
    is not replaced and is not reported as already saved."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    args = ("2",) if named else ()

    with pytest.raises(SignInError, match="account ids differ") as e:
        _login(s, _sign_in("b@example.com", "org-b", "u-b-recreated"), *args)

    assert "cswap remove 2" in str(e.value)
    assert s._read_account_credentials("2", "b@example.com") == _creds("old2")
    assert s._get_sequence_data()["accounts"]["2"]["uuid"] == "u-b"


def test_a_slot_without_an_account_id_gets_the_one_that_came_back(temp_home: Path):
    s = _switcher(temp_home, stored=((1, A), (2, ("b@example.com", "org-b", ""))))

    _login(s, _sign_in(*B), "2")

    assert s._read_account_credentials("2", "b@example.com") == _creds("new")
    assert s._get_sequence_data()["accounts"]["2"]["uuid"] == "u-b"


def test_a_failed_config_write_leaves_the_slot_with_the_login_it_had(
    temp_home: Path,
):
    s = _switcher(temp_home, stored=((1, A), (2, B)))

    with patch.object(s, "_write_account_config", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            _login(s, _sign_in(*B), "2")

    assert s._read_account_credentials("2", "b@example.com") == _creds("old2")


def test_a_slot_that_changed_hands_during_the_sign_in_is_not_replaced(
    temp_home: Path,
):
    """Account 2 was B when the command started. The slots were swapped
    while the browser was open and the browser came back as C, which now
    sits in slot 2: C's stored login is not what was asked to be replaced."""
    s = _switcher(temp_home, stored=((1, A), (2, B), (3, C)))

    def swap_then_return(*args, **kwargs):
        s.swap_accounts("2", "3")
        return _sign_in(*C)

    with patch("claude_swap.signin.run", side_effect=swap_then_return):
        with pytest.raises(SignInError, match="Account 2 is b@example.com"):
            s.login_account("2")

    assert s._read_account_credentials("2", "c@example.com") == _creds("old3")


def test_the_named_account_moved_during_the_sign_in_is_reported(temp_home: Path):
    s = _switcher(temp_home, stored=((1, A), (2, B), (3, C)))

    def swap_then_return(*args, **kwargs):
        s.swap_accounts("2", "3")
        return _sign_in(*B)

    with patch("claude_swap.signin.run", side_effect=swap_then_return):
        with pytest.raises(SignInError, match="removed or moved"):
            s.login_account("2")

    assert s._read_account_credentials("3", "b@example.com") == _creds("old2")


def test_the_dead_mark_is_read_under_the_lock(temp_home: Path):
    """Read before the lock, the mark could be cleared by another cswap that
    repaired the slot in between, and that repair would then be replaced."""
    from claude_swap.locking import FileLock

    s = _switcher(temp_home)
    lock_held = []

    def dead(num, email):
        probe = FileLock(s.lock_file)
        free = probe.acquire(timeout=0)
        if free:
            probe.release()
        lock_held.append(not free)
        return False

    with patch.object(s, "_slot_token_dead", side_effect=dead):
        _login(s, _sign_in(*A))

    assert lock_held == [True]
    assert s._read_account_credentials("1", "a@example.com") == _creds("old1")


# -- the account Claude Code is using ----------------------------------------


def test_the_live_account_with_a_healthy_login_is_left_alone(
    temp_home: Path, capsys
):
    """Replacing it would rewrite the login running sessions use, for what
    is usually the browser holding it while another account was wanted.
    The output says the sign-in was not saved and how to save it."""
    s = _switcher(temp_home)

    with patch.object(s, "_activate_stored_login") as activate:
        _login(s, _sign_in(*A))

    activate.assert_not_called()
    assert s._read_account_credentials("1", "a@example.com") == _creds("old1")
    out = capsys.readouterr().out
    assert "the new sign-in was not saved" in out
    assert "private window" in out
    assert "cswap login 1" in out


def test_renewing_the_live_account_rewrites_the_live_login_from_the_slot(
    temp_home: Path, capsys
):
    s = _switcher(temp_home)
    seen = {}

    def activate(data, target, identity, current, *, warnings_out, **kwargs):
        # The slot already holds the new login when the activation reads it.
        seen["slot"] = s._read_account_credentials("1", "a@example.com")
        seen["call"] = (target, identity, current, kwargs)
        warnings_out.append("the old login could not be kept")

    with patch.object(s, "_activate_stored_login", side_effect=activate):
        _login(s, _sign_in(*A), "1")

    assert seen["slot"] == _creds("new")
    assert seen["call"] == (
        "1", ("a@example.com", "org-a"), "1",
        {"emit_output": False, "force_activate": True},
    )
    captured = capsys.readouterr()
    assert "Claude Code now uses the new login" in captured.out
    assert "the old login could not be kept" in captured.out + captured.err


def test_a_dead_live_account_is_repaired_without_naming_it(temp_home: Path):
    s = _switcher(temp_home)

    with patch.object(s, "_slot_token_dead", return_value=True), \
         patch.object(s, "_activate_stored_login") as activate:
        _login(s, _sign_in(*A))

    activate.assert_called_once()
    assert activate.call_args.args[1] == "1"
    assert s._read_account_credentials("1", "a@example.com") == _creds("new")


def test_renewing_the_live_account_really_replaces_the_live_credential(
    temp_home: Path,
):
    """The same, with the activation not replaced: the live store and the
    live config's account section end up holding the new login."""
    s = _switcher(temp_home)
    s._write_credentials(_creds("live-old"))

    _login(s, _sign_in(*A), "1")

    assert s._read_active_credentials().value == _creds("new")
    live = json.loads(s._get_claude_config_path().read_text(encoding="utf-8"))
    assert live["oauthAccount"]["emailAddress"] == "a@example.com"
    assert live["numStartups"] == 7
    assert s._get_sequence_data()["activeAccountNumber"] == 1


@pytest.mark.parametrize(
    "live_login",
    [json.dumps({"claudeAiOauth": {"accessToken": "", "refreshToken": "", "expiresAt": 0}}), ""],
    ids=["both tokens emptied", "nothing stored"],
)
def test_renewing_the_signed_out_live_account_brings_the_live_login_back(
    temp_home: Path, capsys, live_login
):
    """A refused refresh empties the live login and leaves the account's name
    in the live config. The menu then reads the account as the one in use with
    no credentials, and sends its re-login here: the new login must reach the
    live store as well as the slot."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(live_login)
    before = {a.number: a for a in s.accounts_snapshot(fetch=set()).accounts}
    assert before["1"].is_active and before["1"].usage.sentinel == USAGE_NO_CREDENTIALS
    with patch.object(s, "_entry_token_dead", return_value=True):
        marked = {a.number: a for a in s.accounts_snapshot(fetch=set()).accounts}
    # A dead mark on the slot does not hide it behind "re-login needed".
    assert marked["1"].usage.sentinel == USAGE_NO_CREDENTIALS
    assert marked["2"].usage.sentinel == USAGE_RELOGIN_REQUIRED

    _login(s, _sign_in(*A), "1")

    assert s._read_account_credentials("1", "a@example.com") == _creds("new")
    assert s._read_active_credentials().value == _creds("new")
    live = json.loads(s._get_claude_config_path().read_text(encoding="utf-8"))
    assert live["oauthAccount"]["emailAddress"] == "a@example.com"
    assert s._get_sequence_data()["activeAccountNumber"] == 1
    assert s._read_account_credentials("2", "b@example.com") == _creds("old2")
    assert "Claude Code now uses the new login" in capsys.readouterr().out
    after = {a.number: a for a in s.accounts_snapshot(fetch=set()).accounts}
    assert after["1"].is_active and after["1"].usage.sentinel is None


# -- is the account in use signed out? (what the menu's re-login asks first) --

_EMPTIED = json.dumps({"claudeAiOauth": {"accessToken": "", "refreshToken": "", "expiresAt": 0}})


def _signed_out(s: ClaudeAccountSwitcher) -> dict[str, bool | None]:
    """The answer for each slot."""
    return {num: s.live_login_signed_out(num) for num in s._get_sequence_data()["accounts"]}


def _snapshot_says(s: ClaudeAccountSwitcher) -> dict[str, bool]:
    """The same from the account snapshot, which goes by the live login's own
    marks (its ids, then the stored login that holds its lineage) before the
    config's name; the read at the click goes by the config's name. So for a
    live login with no access token the two can name different slots: when the
    login still carries another account's ids, for example. The snapshot has no
    answer for "cannot tell" either."""
    return {
        a.number: a.is_active and a.usage.sentinel == USAGE_NO_CREDENTIALS
        for a in s.accounts_snapshot(fetch=set()).accounts
    }


@pytest.mark.parametrize("live_login", [_EMPTIED, ""], ids=["both tokens emptied", "nothing stored"])
def test_the_account_in_use_is_signed_out_while_its_live_login_is_blank(temp_home: Path, live_login):
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(_creds("live1"))
    assert _signed_out(s) == _snapshot_says(s) == {"1": False, "2": False}

    s._write_credentials(live_login)
    assert _signed_out(s) == _snapshot_says(s) == {"1": True, "2": False}

    s._write_credentials(_creds("live-new"))
    assert _signed_out(s) == _snapshot_says(s) == {"1": False, "2": False}


def test_the_signed_out_account_is_the_one_the_live_config_names(temp_home: Path):
    """Another account is in use: its blank login says nothing of account 1."""
    s = _switcher(temp_home, live=B, stored=((1, A), (2, B)))
    s._write_credentials(_EMPTIED)
    assert _signed_out(s) == _snapshot_says(s) == {"1": False, "2": True}


@pytest.mark.parametrize("live_login", [_EMPTIED, ""], ids=["both tokens emptied", "nothing stored"])
def test_with_no_account_in_use_none_is_signed_out(temp_home: Path, live_login):
    s = _switcher(temp_home, live=None, stored=((1, A), (2, B)))
    s._write_credentials(live_login)
    assert _signed_out(s) == _snapshot_says(s) == {"1": False, "2": False}


def test_with_an_api_key_in_use_no_account_is_signed_out(temp_home: Path):
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials("sk-ant-api03-key")  # the config still names account 1
    assert _signed_out(s) == _snapshot_says(s) == {"1": False, "2": False}


def test_a_dead_or_blank_stored_login_is_not_a_signed_out_live_one(temp_home: Path):
    """Account 1 is struck dead and account 2's stored login is blank, while
    the live login still holds account 1's token."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(_creds("live1"))
    s._write_account_credentials("2", "b@example.com", _EMPTIED)
    with patch.object(s, "_entry_token_dead", return_value=True):
        rows = {a.number: a for a in s.accounts_snapshot(fetch=set()).accounts}
        assert (rows["1"].usage.sentinel, rows["2"].usage.sentinel) == (
            USAGE_RELOGIN_REQUIRED, USAGE_NO_CREDENTIALS,
        )
        assert _signed_out(s) == _snapshot_says(s) == {"1": False, "2": False}


_EMPTIED_WITH_IDS_OF_B = json.dumps({"claudeAiOauth": {
    "accessToken": "", "refreshToken": "", "expiresAt": 0, "accountUuid": "u-b", "organizationUuid": "org-b",
}})


@pytest.mark.parametrize("live_login, stored_2", [
    (_EMPTIED, _EMPTIED), (_EMPTIED_WITH_IDS_OF_B, _creds("old2")),
], ids=["another slot holds the same blank text", "the blank text names another account"])
def test_a_blank_live_login_is_the_named_accounts_whatever_its_text(temp_home: Path, live_login, stored_2):
    """The views go by the login over the config's label, which is right for a
    login that holds a token and says nothing of one that holds none."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(live_login)
    s._write_account_credentials("2", "b@example.com", stored_2)
    assert s.current_account_number() == "2"  # premise: by its text it is account 2's
    assert _signed_out(s) == {"1": True, "2": False}


@pytest.mark.parametrize("num, account", [("1", A), ("2", B)])
@pytest.mark.parametrize("live, answers", [
    (A, {"1": True, "2": False}),
    ((*A[:2], ""), {"1": True, "2": False}),
    ((*A[:2], "u-a-other"), {"1": None, "2": False}),
    (B, {"1": False, "2": True}),
    (None, {"1": False, "2": False}),
], ids=["account 1", "account 1 with no id", "its address under another id", "account 2", "no account"])
def test_the_signed_out_account_is_the_one_whose_sign_in_writes_the_live_login(
    temp_home: Path, live, answers, num, account
):
    """What the answer is for: only `cswap login N` for that account brings
    the live login back, and for any other it leaves the live login blank.
    False runs the menu's helper and None does not, so each is pinned as it is."""
    s = _switcher(temp_home, live=live, stored=((1, A), (2, B)))
    s._write_credentials(_EMPTIED)
    answer = s.live_login_signed_out(num)

    _login(s, _sign_in(*account), num)

    assert s._read_account_credentials(num, account[0]) == _creds("new")
    assert s._read_active_credentials().value == (_creds("new") if answers[num] else _EMPTIED)
    assert answer is answers[num]


@pytest.mark.parametrize("returned_id", [A[2], ""], ids=["the sign-in returns the id", "the sign-in returns none"])
def test_a_slot_with_no_account_id_is_the_one_the_live_config_names(temp_home: Path, returned_id):
    """The matrix above takes the id out of the config; here the slot has none.
    An id that one side alone carries rules nothing out, so the address and the
    organization decide, as they do for the sign-in. With no id from the sign-in
    either, the live config is the only one that carries an id."""
    s = _switcher(temp_home, stored=((1, (*A[:2], "")), (2, B)))
    s._write_credentials(_EMPTIED)
    answer = s.live_login_signed_out("1")

    _login(s, _sign_in(*A[:2], returned_id), "1")

    assert s._read_account_credentials("1", "a@example.com") == _creds("new")
    assert s._read_active_credentials().value == _creds("new")
    assert answer is True


def test_an_address_in_use_under_another_account_id_cannot_be_told(temp_home: Path):
    """The sign-in is compared by the account id it returns, not by the one the
    slot stores. One that returns none is taken for the live account's, so the
    live login is written here and is not with the slot's own id (above)."""
    s = _switcher(temp_home, live=(*A[:2], "u-a-other"), stored=((1, A), (2, B)))
    s._write_credentials(_EMPTIED)
    answer = s.live_login_signed_out("1")

    _login(s, _sign_in(*A[:2], ""), "1")

    assert s._read_account_credentials("1", "a@example.com") == _creds("new")
    assert s._read_active_credentials().value == _creds("new")
    assert answer is None


def test_a_live_login_with_a_refresh_token_alone_is_signed_out(temp_home: Path):
    """The snapshot's rule asks for the access token alone; the read at the
    click has no second rule of its own."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(json.dumps({"claudeAiOauth": {
        "accessToken": "", "refreshToken": "rt-live1", "expiresAt": 99999999999000}}))
    assert _signed_out(s) == _snapshot_says(s) == {"1": True, "2": False}


def test_the_signed_out_account_is_told_by_its_organization_too(temp_home: Path):
    """One person's accounts in two organizations share the address and the
    account id: the organization alone tells them apart."""
    in_b = ("a@example.com", "org-b", "u-a")
    s = _switcher(temp_home, live=in_b, stored=((1, A), (2, in_b)))
    s._write_credentials(_EMPTIED)
    assert _signed_out(s) == _snapshot_says(s) == {"1": False, "2": True}


@pytest.mark.parametrize("live, num, without, answer", [
    (A, "2", (), False),
    (C, "1", (), False),
    (None, "1", (), False),
    ((*A[:2], "u-a-other"), "1", (), None),
    (A, "1", ("organizationUuid",), None),
], ids=[
    "another account", "an account with no slot", "no account", "its address under another id", "a record to migrate",
])
def test_the_live_login_is_read_only_when_it_decides(
    temp_home: Path, monkeypatch, live, num, without, answer
):
    """What the live config and the roster settle asks nothing of the Keychain."""
    s = _switcher(temp_home, live=live, stored=((1, A), (2, B)))
    data = s._get_sequence_data()
    for field in without:
        del data["accounts"][num][field]
    s._write_json(s.sequence_file, data)
    monkeypatch.setattr(s, "_read_active_credentials", lambda: pytest.fail("the live login was read"))
    assert s.live_login_signed_out(num) is answer


def test_a_live_login_that_cannot_be_read_is_not_called_signed_out_or_signed_in(temp_home: Path):
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    get_credentials_path().mkdir()  # a read that fails on every system
    assert s.live_login_signed_out("1") is None
    assert s.live_login_signed_out("2") is False  # not the account in use, whatever the login holds


@pytest.mark.parametrize("in_the_file", [None, _creds("behind"), _EMPTIED], ids=["no file", "a login", "a blank one"])
def test_a_keychain_that_does_not_answer_leaves_the_live_login_unknown(
    temp_home: Path, monkeypatch, in_the_file
):
    """Claude Code writes its renewed logins to the Keychain alone there, so
    a login in the file does not show that the account is signed in."""
    def locked(*_args, **_kwargs):
        raise macos_keychain.KeychainError("keychain is locked")

    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s.platform = Platform.MACOS
    if in_the_file is not None:
        get_credentials_path().write_text(in_the_file, encoding="utf-8")
    monkeypatch.setattr(credentials, "_ACTIVE_READ_RETRY_DELAY", 0)
    monkeypatch.setattr(macos_keychain, "get_password", locked)

    assert s.live_login_signed_out("1") is None
    assert s.live_login_signed_out("2") is False


def test_a_live_config_that_cannot_be_read_is_an_error_not_an_answer(temp_home: Path):
    """Read as "no account in use", it would call a signed-out account fine."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(_EMPTIED)
    s._get_claude_config_path().write_text('{"oauthAccount": {', encoding="utf-8")
    with pytest.raises(ConfigError, match="could not be parsed"):
        s.live_login_signed_out("1")


def test_a_record_to_migrate_is_judged_before_the_live_config_is_read(temp_home: Path):
    """No config could settle such a record, so none is read for it, and one
    that cannot be read is no error. For the complete record beside it, it is."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    data = s._get_sequence_data()
    del data["accounts"]["1"]["organizationUuid"]
    s._write_json(s.sequence_file, data)
    config, read_json = s._get_claude_config_path(), s._read_json
    config.write_text('{"oauthAccount": {', encoding="utf-8")

    def all_but_the_config(path, **kwargs):  # the roster comes through the same reader
        return pytest.fail("the live config was read") if path == config else read_json(path, **kwargs)

    with patch.object(s, "_read_json", all_but_the_config):
        with pytest.raises(pytest.fail.Exception, match="the live config was read"):
            s.live_login_signed_out("2")  # premise: this is the reader the config comes through
        assert s.live_login_signed_out("1") is None
    with pytest.raises(ConfigError, match="could not be parsed"):
        s.live_login_signed_out("2")


def test_asking_whether_the_account_in_use_is_signed_out_writes_nothing(
    temp_home: Path, block_real_keychain
):
    """Not even what a snapshot pass writes. The roster is one that pass
    rewrites: account 2 has no organisation key yet."""
    def stored() -> tuple[dict, dict]:
        files = {
            path: (path.stat().st_mtime_ns, path.read_bytes())
            for path in temp_home.rglob("*") if path.is_file()
        }
        return files, dict(block_real_keychain.data)

    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(_EMPTIED)
    data = s._get_sequence_data()
    del data["accounts"]["2"]["organizationUuid"]
    s._write_json(s.sequence_file, data)

    before = stored()
    assert s.live_login_signed_out("1") is True
    # An account whose record cannot be compared yet is neither one.
    assert s.live_login_signed_out("2") is None
    assert stored() == before
    s.accounts_snapshot(fetch=set())
    assert stored() != before  # the pass this read stands in for does write


# -- when does an account's sign-in end? (what the menu's re-login compares) --


def _creds_until(tag: str, ends_at: float) -> str:
    """A login whose sign-in ends at ``ends_at`` (seconds since the epoch)."""
    login = json.loads(_creds(tag))
    login["claudeAiOauth"]["refreshTokenExpiresAt"] = int(ends_at * 1000)
    return json.dumps(login)


def _ends_at(s: ClaudeAccountSwitcher, num: str) -> float | None:
    """The answer for slot ``num``, asked of the account the roster has there."""
    record = s._get_sequence_data()["accounts"][num]
    answer = s.read_login_expires_at(num, record["email"], record.get("organizationUuid"))
    assert answer.held
    return answer.expires_at


def _until(s: ClaudeAccountSwitcher) -> dict[str, float | None]:
    """The answer for each slot."""
    return {num: _ends_at(s, num) for num in s._get_sequence_data()["accounts"]}


def _snapshot_until(s: ClaudeAccountSwitcher) -> dict[str, float | None]:
    """What the rows of the menu count from."""
    return {a.number: a.login_expires_at for a in s.accounts_snapshot(fetch=set()).accounts}


def _store_logins(s: ClaudeAccountSwitcher, first: str, second: str) -> None:
    s._write_account_credentials("1", "a@example.com", first)
    s._write_account_credentials("2", "b@example.com", second)


def test_a_sign_in_ends_when_the_login_its_row_counts_from_says(temp_home: Path):
    """The live login for the account in use, whose stored one can be behind
    it, and the stored login for any other."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    _store_logins(s, _creds_until("old1", 1000.5), _creds_until("old2", 2000))
    s._write_credentials(_creds_until("live1", 3000))
    assert _until(s) == _snapshot_until(s) == {"1": 3000.0, "2": 2000.0}


def test_the_account_in_use_is_the_one_whose_login_is_live(temp_home: Path):
    """The live config still names account 1 while the live login is account
    2's: the rows go by the login, and so does this."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    _store_logins(s, _creds_until("old1", 1000), _creds_until("old2", 2000))
    s._write_credentials(_creds_until("old2", 3000))
    assert _until(s) == _snapshot_until(s) == {"1": 1000.0, "2": 3000.0}


def test_with_no_account_in_use_a_sign_in_ends_when_its_stored_login_says(temp_home: Path):
    s = _switcher(temp_home, live=None, stored=((1, A), (2, B)))
    _store_logins(s, _creds_until("old1", 1000), _creds_until("old2", 2000))
    assert _until(s) == _snapshot_until(s) == {"1": 1000.0, "2": 2000.0}


@pytest.mark.parametrize("login", [_creds("no-time"), _EMPTIED, ""], ids=["no time in it", "blank", "no login"])
def test_a_login_that_carries_no_time_is_read_and_has_none(temp_home: Path, login):
    """Read, and not known: another answer than a read that failed."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(login)
    if login:
        s._write_account_credentials("2", "b@example.com", login)
    else:
        s._store._delete_account_credentials("2", "b@example.com")
    assert _until(s) == _snapshot_until(s) == {"1": None, "2": None}


def test_a_live_login_that_cannot_be_read_has_no_answer_for_any_account(temp_home: Path):
    """The live login says which account is in use, and with that which login
    is the account's own. Nobody knows it then, for no slot."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    _store_logins(s, _creds_until("old1", 1000), _creds_until("old2", 2000))
    get_credentials_path().mkdir()  # a read that fails on every system
    for num in ("1", "2"):
        with pytest.raises(CredentialReadError):
            _ends_at(s, num)


@pytest.mark.parametrize("how", ["no file beside it", "a login file beside it", "the read raises"])
def test_a_live_login_not_read_for_certain_has_no_answer_for_the_account_it_is(
    temp_home: Path, monkeypatch, block_real_keychain, how
):
    """The live config names account 1 while the live login is account 2's, and
    account 2's stored one is older. Were that one's time taken while the
    Keychain is silent, the live login's would look like a renewal once it
    answers again, with nobody signed in in between."""
    def locked(*_args, **_kwargs):
        raise macos_keychain.KeychainError("keychain is locked")

    def refused():
        raise PermissionError(errno.EACCES, "Permission denied")

    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s.platform, store = Platform.MACOS, s._store
    for num, email, ends_at in (("1", "a@example.com", 1000), ("2", "b@example.com", 2000)):
        store._delete_account_credentials(num, email)
        store._write_backup_enc(num, email, _creds_until(f"old{num}", ends_at))  # a file: no Keychain is asked for it
    block_real_keychain.data[
        (credentials.CLAUDE_CODE_KEYCHAIN_SERVICE, macos_keychain.keychain_account_name())
    ] = _creds_until("old2", 3000)
    # A Keychain that answers: the live login for the account in use, the stored one for the other.
    assert _until(s) == {"1": 1000.0, "2": 3000.0}

    if how == "the read raises":
        monkeypatch.setattr(store, "_read_active_credentials", refused)
    else:
        monkeypatch.setattr(credentials, "_ACTIVE_READ_RETRY_DELAY", 0)
        monkeypatch.setattr(macos_keychain, "get_password", locked)
    if how == "a login file beside it":
        get_credentials_path().write_text(_creds_until("old1", 2500), encoding="utf-8")
    for num in ("1", "2"):
        with pytest.raises(CredentialReadError):
            _ends_at(s, num)


def test_where_the_live_config_alone_says_who_is_in_use_a_silent_live_login_is_that_accounts_alone(
    temp_home: Path, tmp_path, monkeypatch
):
    """With the variable set the live login is not asked whose it is
    (``_active_slot``), so a read of it that fails leaves nothing open for
    another account: both looks go to its stored login, and none to the live one."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    _store_logins(s, _creds_until("old1", 1000), _creds_until("old2", 2000))
    monkeypatch.setenv("CLAUDE_SECURESTORAGE_CONFIG_DIR", str(tmp_path / "secure"))
    get_credentials_path().mkdir(parents=True)
    with pytest.raises(CredentialReadError):
        _ends_at(s, "1")
    monkeypatch.setattr(s._store, "_read_active_credentials", lambda: pytest.fail("the live login was read"))
    with pytest.raises(pytest.fail.Exception, match="the live login was read"):
        _ends_at(s, "1")  # premise: this is the reader the live login comes through
    assert _ends_at(s, "2") == 2000.0


def test_a_stored_login_that_cannot_be_read_has_no_answer(temp_home: Path):
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(_creds_until("live1", 3000))
    s._store._delete_account_credentials("2", "b@example.com")
    s._store._backup_enc_path("2", "b@example.com").mkdir()  # there, and no file
    with pytest.raises(CredentialReadError):
        _ends_at(s, "2")
    assert _ends_at(s, "1") == 3000.0


@pytest.mark.parametrize("in_the_file", [None, _creds_until("behind", 3000)], ids=["no file", "a login"])
def test_a_keychain_that_does_not_answer_has_no_answer_for_any_account(
    temp_home: Path, monkeypatch, in_the_file
):
    """A login file that stands in for the Keychain can be behind it, so the
    time in it is not the time the sign-in ends."""
    def locked(*_args, **_kwargs):
        raise macos_keychain.KeychainError("keychain is locked")

    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s.platform = Platform.MACOS
    for num, email in (("1", "a@example.com"), ("2", "b@example.com")):
        s._store._delete_account_credentials(num, email)  # what Linux and Windows keep in files
    if in_the_file is not None:
        get_credentials_path().write_text(in_the_file, encoding="utf-8")
    monkeypatch.setattr(credentials, "_ACTIVE_READ_RETRY_DELAY", 0)
    monkeypatch.setattr(macos_keychain, "get_password", locked)
    for num in ("1", "2"):
        with pytest.raises(CredentialReadError):
            _ends_at(s, num)


@pytest.mark.parametrize("refused", ["read_bytes", "stat"], ids=["the file refuses", "its folder refuses"])
def test_a_login_file_that_cannot_be_read_beside_an_older_keychain_copy_has_no_answer(
    temp_home: Path, monkeypatch, block_real_keychain, refused
):
    """The file wins over a Keychain copy, which can be a stale one. Were the
    Keychain's time taken while the file is refused, the login that is in the
    file all along would look like a renewal once it can be read again."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s.platform, store = Platform.MACOS, s._store
    store._delete_account_credentials("2", "b@example.com")
    block_real_keychain.data[
        (credentials.SECURITY_SERVICE, store._backup_username("2", "b@example.com"))
    ] = _creds_until("older", 1000)
    store._write_backup_enc("2", "b@example.com", _creds_until("newer", 2000))
    login_file, real = store._backup_enc_path("2", "b@example.com"), getattr(Path, refused)

    def refuse(path, *args, **kwargs):
        if path == login_file:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return real(path, *args, **kwargs)

    with monkeypatch.context() as while_refused:
        while_refused.setattr(Path, refused, refuse)
        # Premise: the store itself goes on to the Keychain, and says the read went well.
        assert s._read_account_credentials_ex("2", "b@example.com") == (_creds_until("older", 1000), False)
        with pytest.raises(CredentialReadError):
            _ends_at(s, "2")
    assert _ends_at(s, "2") == 2000.0


@pytest.mark.parametrize("torn", ["config", "roster"])
def test_a_store_that_cannot_be_read_has_no_answer_for_when_a_sign_in_ends(temp_home: Path, torn):
    """Without the config nobody can say which login is the account's: a time
    read from the other one, before or after, would tell a renewal that was none."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    path = s._get_claude_config_path() if torn == "config" else s.sequence_file
    path.write_text('{"cut": {', encoding="utf-8")
    with pytest.raises(ConfigError, match="could not be parsed"):
        s.read_login_expires_at("2", *B[:2])


@pytest.mark.parametrize("num, email, org", [
    ("2", "a@example.com", "org-b"),  # another address holds the slot,
    ("2", "b@example.com", "org-a"),  # the same one in another organization,
    ("2", "b@example.com", ""),       # or in one where the account had none
    ("1", "b@example.com", "org-b"),  # the account in use, whose login is the live one
    ("3", "b@example.com", "org-b"),  # nobody does
    ("2", "c@example.com", None),     # known by its address alone, and that is another
])
def test_a_slot_that_holds_another_account_or_none_is_an_answer_and_its_login_is_not_read(
    temp_home: Path, monkeypatch, num, email, org
):
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(_creds_until("live1", 3000))
    _store_logins(s, _creds_until("old1", 1000), _creds_until("old2", 2000))
    for read in ("_read_account_credentials", "_read_active_credentials"):  # what every read of a login ends in
        monkeypatch.setattr(s._store, read, lambda *_a, **_kw: pytest.fail("a login was read"))
    assert s.read_login_expires_at(num, email, org) == LoginExpiry(held=False, expires_at=None)


def test_an_account_whose_organization_is_not_known_is_held_by_its_address(temp_home: Path):
    """The store's rule for a caller that never saw an organization."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    _store_logins(s, _creds_until("old1", 1000), _creds_until("old2", 2000))
    assert s.read_login_expires_at("2", "b@example.com", None) == LoginExpiry(held=True, expires_at=2000.0)


def test_who_holds_the_slot_and_whose_login_is_read_are_of_one_read_of_the_roster(temp_home: Path, monkeypatch):
    """The slots are exchanged right after that read: what was the account's
    own login is gone, and the other one's is not taken for it."""
    s, another_program = _switcher(temp_home, stored=((1, A), (2, B))), ClaudeAccountSwitcher()
    _store_logins(s, _creds_until("old1", 1000), _creds_until("old2", 2000))
    roster, looks = s._get_sequence_data, []

    def look():
        data = roster()
        if not looks:
            another_program.swap_accounts("1", "2")
        looks.append(data["accounts"]["2"]["email"])
        return data

    monkeypatch.setattr(s, "_get_sequence_data", look)
    assert s.read_login_expires_at("2", *B[:2]) == LoginExpiry(held=True, expires_at=None)
    assert looks == ["b@example.com"]
    assert s.read_login_expires_at("2", *B[:2]) == LoginExpiry(held=False)  # premise: it did change hands


def test_asking_when_a_sign_in_ends_writes_nothing(temp_home: Path, block_real_keychain):
    """Not even what a snapshot pass writes: the roster is one it rewrites."""
    def stored() -> tuple[dict, dict]:
        files = {
            path: (path.stat().st_mtime_ns, path.read_bytes())
            for path in temp_home.rglob("*") if path.is_file()
        }
        return files, dict(block_real_keychain.data)

    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(_creds_until("live1", 3000))
    data = s._get_sequence_data()
    del data["accounts"]["2"]["organizationUuid"]
    s._write_json(s.sequence_file, data)

    before = stored()
    assert _until(s) == {"1": 3000.0, "2": None}
    assert stored() == before
    s.accounts_snapshot(fetch=set())
    assert stored() != before  # the pass this read stands beside does write


def test_a_failed_activation_says_the_slot_was_updated_and_what_to_run(
    temp_home: Path,
):
    s = _switcher(temp_home)

    with patch.object(
        s, "_activate_stored_login", side_effect=SwitchError("busy.")
    ):
        with pytest.raises(SwitchError, match="cswap switch 1 --force") as e:
            _login(s, _sign_in(*A), "1")

    assert "busy." in str(e.value)
    assert s._read_account_credentials("1", "a@example.com") == _creds("new")


def test_a_switch_right_after_renewing_the_live_account_finds_both_in_step(
    temp_home: Path,
):
    """Another cswap switches away the moment the renewal lets go of its
    locks. The slot and the live store already hold the new login by then, so
    the slot keeps it and the other switch stands."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(_creds("live-old"))

    # The first thing login_account does once its locks are released.
    with patch.object(
        s._usage_store, "clear_dead_token",
        side_effect=lambda *a, **k: s.switch_to("2"),
    ):
        _login(s, _sign_in(*A), "1")

    stored = json.loads(s._read_account_credentials("1", "a@example.com"))
    assert stored["claudeAiOauth"]["refreshToken"] == "rt-new"
    assert s._get_sequence_data()["activeAccountNumber"] == 2
    live = json.loads(s._get_claude_config_path().read_text(encoding="utf-8"))
    assert live["oauthAccount"]["emailAddress"] == "b@example.com"


def test_a_switch_made_while_the_browser_was_open_is_left_standing(
    temp_home: Path, capsys
):
    """The person switched to another account before the sign-in finished:
    the slot gets the new login and the live login is not touched."""
    s = _switcher(temp_home, stored=((1, A), (2, B)))
    s._write_credentials(_creds("old1"))

    def switch_then_return(*args, **kwargs):
        s.switch_to("2")
        capsys.readouterr()
        return _sign_in(*A)

    with patch("claude_swap.signin.run", side_effect=switch_then_return), \
         patch.object(s, "_activate_stored_login") as activate:
        s.login_account("1")

    activate.assert_not_called()
    assert s._read_account_credentials("1", "a@example.com") == _creds("new")
    assert s._get_sequence_data()["activeAccountNumber"] == 2
    out = capsys.readouterr().out
    assert "Updated credentials" in out
    assert "now uses the new login" not in out


def test_a_live_login_under_another_account_id_is_not_rewritten(temp_home: Path):
    """The live config names the same address and organization under another
    account id: the slot is renewed and the live login is left alone."""
    s = _switcher(temp_home, live=("a@example.com", "org-a", "u-a-other"))
    s._write_credentials(_creds("live-other"))

    with patch.object(s, "_activate_stored_login") as activate:
        _login(s, _sign_in(*A), "1")

    activate.assert_not_called()
    assert s._read_account_credentials("1", "a@example.com") == _creds("new")
    assert s._read_active_credentials().value == _creds("live-other")


@pytest.mark.parametrize("failing_write, slot_after", [(1, "old1"), (2, "new")])
def test_a_roster_write_that_fails_while_renewing_the_live_account(
    temp_home: Path, failing_write, slot_after
):
    """Renewing the live account writes the roster twice: with the slot, and
    with the live rewrite. A failure of the first leaves the slot's login as
    it was. A failure of the second leaves the new login in the slot and the
    old one live, and the error says so and what to run."""
    s = _switcher(temp_home)
    s._write_credentials(_creds("live-old"))
    write_json, roster_writes = s._write_json, []

    def flaky(path, data, *args, **kwargs):
        if path == s.sequence_file:
            roster_writes.append(path)
            if len(roster_writes) == failing_write:
                raise OSError("disk full")
        return write_json(path, data, *args, **kwargs)

    expected = OSError if failing_write == 1 else SwitchError
    with patch.object(s, "_write_json", side_effect=flaky):
        with pytest.raises(expected, match="disk full") as e:
            _login(s, _sign_in(*A), "1")

    assert s._read_account_credentials("1", "a@example.com") == _creds(slot_after)
    assert s._read_active_credentials().value == _creds("live-old")
    if failing_write == 2:
        assert "stored login was updated" in str(e.value)
        assert "cswap switch 1 --force" in str(e.value)


def test_the_live_account_without_a_slot_is_left_to_add(temp_home: Path, capsys):
    s = _switcher(temp_home, stored=())

    _login(s, _sign_in(*A))

    assert s._get_sequence_data()["accounts"] == {}
    assert "cswap add" in capsys.readouterr().out


# -- refusals before and after the sign-in -----------------------------------


def test_a_credential_that_is_another_accounts_is_refused(temp_home: Path):
    """What the scratch store held does not belong to the account the scratch
    config names (a Keychain item left by a dead run): nothing is stored."""
    s = _switcher(temp_home)

    with patch("claude_swap.oauth.fetch_oauth_profile",
               return_value={"uuid": "u-someone-else", "email": "x@example.com",
                             "organizationUuid": "org-x"}):
        with pytest.raises(ConfigError, match="does not belong"):
            _login(s, _sign_in(*B))

    assert list(s._get_sequence_data()["accounts"]) == ["1"]


def test_an_account_and_an_email_together_are_rejected_before_signing_in(
    temp_home: Path,
):
    s = _switcher(temp_home)

    with patch("claude_swap.signin.run") as run:
        with pytest.raises(ValidationError, match="--email cannot be combined"):
            s.login_account("1", email="a@example.com")

    run.assert_not_called()


def test_an_api_key_account_has_no_sign_in(temp_home: Path):
    s = _switcher(temp_home, stored=())
    s.add_account_from_token("sk-ant-api03-key")

    with patch("claude_swap.signin.run") as run:
        with pytest.raises(ValidationError, match="API key"):
            s.login_account("1")

    run.assert_not_called()


def test_a_setup_token_account_records_no_account_to_sign_in_as(temp_home: Path):
    s = _switcher(temp_home, stored=())
    s.add_account_from_token("sk-ant-oat01-setup")

    with patch("claude_swap.signin.run") as run:
        with pytest.raises(ValidationError, match="added from a token"):
            s.login_account("1")

    run.assert_not_called()


def test_an_account_removed_during_the_sign_in_is_reported(temp_home: Path):
    s = _switcher(temp_home, stored=((1, A), (2, B)))

    def remove_then_return(*args, **kwargs):
        s.remove_account("2", assume_yes=True)
        return _sign_in(*B)

    with patch("claude_swap.signin.run", side_effect=remove_then_return):
        with pytest.raises(SignInError, match="was removed"):
            s.login_account("2")

    assert list(s._get_sequence_data()["accounts"]) == ["1"]


# -- the surrounding messages -------------------------------------------------


def test_add_on_an_account_already_saved_points_at_login(
    temp_home: Path, capsys
):
    s = _switcher(temp_home)

    with patch.object(s, "_read_capture_credentials", return_value=_creds("live")):
        s.add_account()

    out = capsys.readouterr().out
    assert "Updated credentials" in out
    assert "cswap login" in out


def test_the_relogin_note_names_the_account_when_it_is_known():
    from claude_swap.switcher import (
        SENTINEL_NOTES, USAGE_RELOGIN_REQUIRED, USAGE_API_KEY, sentinel_note,
    )

    assert sentinel_note(USAGE_RELOGIN_REQUIRED, 3).endswith("run: cswap login 3")
    assert sentinel_note(USAGE_RELOGIN_REQUIRED).endswith("run: cswap login")
    assert sentinel_note(USAGE_API_KEY, 3) == SENTINEL_NOTES[USAGE_API_KEY]
    assert sentinel_note("some other state", 3) == "some other state"
