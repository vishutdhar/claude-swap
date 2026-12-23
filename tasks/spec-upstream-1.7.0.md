# Specification: bring upstream v1.7.0 into the fork

Written 2026-12-21. Branch `sync/upstream-1.7.0`. Status: approved goal ("let's merge"), specification before any merge commit.

## 1. Goal

The fork's `main` (af9b7ae, version 0.29.0) is merged with the upstream release tag `v1.7.0` (da3c7c5). After the merge:

1. Every behaviour the fork added still works (section 4).
2. Every upstream behaviour of 1.7.0 works, except where section 5 names a decision.
3. The three local callers of the tool keep working with no change to them: the rotation job, the renew helper and the usage widget (section 8).
4. An existing 0.29.0 install moves to the merged build with no loss of stored data, and can move back (sections 7 and 12).

The installed tool is not touched by this work. The install is a separate step that needs the owner's word (section 12).

## 2. Target and base

| Item | Value |
|---|---|
| Fork side | `main` af9b7ae |
| Upstream side | tag `v1.7.0` da3c7c5. Not upstream `main` (1.8.0b1, a beta) |
| Merge base | 480d194 (upstream v0.29.0) |
| Fork holds | 38 commits, 38 files, 21,988 added lines |
| Upstream holds | 255 commits, 119 files |
| Textual conflicts | 16 files, 75 hunks (measured in git objects, tree 69942ae) |
| Version of the merged build | `1.7.0`, upstream's own string. `uv.lock` is the tag's. `pyproject.toml` is the tag's plus the fork's pytest marker `no_limit_resets_fake` |
| Merge method | one merge commit (`git merge v1.7.0`), fixes as later commits, landed with a merge commit, never squashed |

## 3. Rules of the merge

1. Upstream's structure wins where both sides changed one mechanism for different purposes. The fork's behaviour is applied again on top of it. Example from the last sync: upstream's atomic writer and its `_read_only_fetch` structure were kept and the fork's arguments were threaded through.
2. The fork's behaviour wins where section 4 or 5 says so. These are the behaviours the owner asked for.
3. No upstream behaviour is dropped unless section 5 names it.
4. Widened signatures are passed by keyword. Test doubles accept extra keywords.
5. No new feature. The only additions are the ones section 5 names, each because the two sides meet there.
6. A behaviour with no pinning test gets its pin BEFORE the merge commit (section 6, part A), green at af9b7ae. A behaviour the merge creates gets its test RED first, after the merge commit (section 6, part B).
7. Text the fork writes (comments, docs, test names, messages) carries no em dash and no emoji. Upstream's text keeps its own punctuation.
8. Synthetic fixtures only. No account address, no token, no value from a real store or keychain in any file.

## 4. The fork's features and what pins each

Test counts are a floor: distinct test names present at `main`, parametrized cases not expanded. "Overlap" says how upstream 1.7.0 meets the feature. Detail with file and line evidence is in the research notes (section 14).

| # | Feature | Behaviour that must hold | Tests at `main` | Overlap at 1.7.0 | Rule |
|---|---|---|---|---|---|
| F1 | "Open dashboard…" menu item | The item opens `cswap watch` in a new Terminal window through a one-use launcher script that deletes itself. Stale scripts of dead processes are swept. A failure becomes a notification on the next sync tick | 78 in `test_menubar.py`. No pin for the item, its callback, the notification | Adjacent (upstream's sign-in item uses the same mechanism under another file name) | Keep. D12 adds `-P`. Pins A1, A2 |
| F2 | Per-account usage bars | Each account is a drawn panel with one bar per window, a pace tick on weekly bars, click to switch. "Show usage bars" in Settings, on by default. A panel that cannot draw falls back to text rows | 95 (`test_menubar_panel.py`, `test_menubar_panel_view.py`, `test_menubar_app.py`) | Clash with upstream 625 | Keep. D3 |
| F3 | Alias writes under the account lock | `set_alias` and `unset_alias` hold the lock from resolve to write. `expected_email` and `expected_org` pin the account the caller showed | 15 in `test_switcher.py` | Adjacent, merged with no conflict | Keep |
| F4 | Rename accounts from the menu | "Rename account" submenu, prompt prefilled, empty clears. The store call runs on a worker in order. Quit waits for a rename in flight. "Show names only" | 38 | Adjacent (10-field snapshot rows) | Keep |
| F5 | An alias keeps its typed case | Stored and shown as typed. Lookups and the uniqueness check use `str.casefold`. Invisible characters dropped. The live install has four aliases with capitals | 16 | Adjacent | Keep the fork's form |
| F6 | `cswap list --fresh` | Re-measures every account now through the normal reserve, fetch and record path. Quarantine, backoff, a claim, the import hold, a recent 429 and a pending post-429 floor still hold a row back. The usage widget calls `list --json --fresh` | 36 | Adjacent (`--usable-first`, `struck_ok`) | Keep. D13 |
| F7 | v2 account panel | Header with slot gutter, name, email, ACTIVE tag or state words, age. Accent card on the active account. Hairline under inactive panels but not the last. Muted when exhausted, dimmed when disabled | 38 | Adjacent, with a gap: the panels ignore two new snapshot fields | Keep. D10 |
| F8 | A dead login's note in red | A "re-login needed" or "no credentials" row is urgent and red | 7, none on the real path | Same in its own form (upstream's `sentinel_note(sentinel, account_num)`) | D5 |
| F9 | Usage colours and the limit constant | Green under 75%, yellow from 75% up to the limit, red at 100% and over, on every surface. `LIMIT_PCT = 100` is the "over" fact | 13 | Clash in values (upstream 70 and 90 in `usage_bars.py`), moved location | D4 |
| F10 | Refresh now keeps the menu open | A press re-measures every account (`fresh=True`), leaves the menu open, says "Refreshing...", redraws in place. A press during a timer read queues one fresh read. The row sits before Settings | 45 | Same in its own form (upstream 549) | D6 |
| F11 | "held" or "paused", not "disabled" | A slot held by the rotation guard reads "held · 28m" or "held". Any other disabled slot reads "paused". VoiceOver wording. Submenu "Pause / resume account" | 38 | Adjacent | Keep the fork's wording plus upstream's re-login note |
| F12 | A dead login verdict is never carried past a read that drops it | The old verdict and its age are not carried. With no reading the slot shows "usage unavailable" | 11 | Untouched | Keep |
| F13 | Snapshot read failures are logged, redacted by design | One WARNING per ten minutes with class name (trusted modules only), integer status and raise site. Never the message. Slow reads log their duration | 21 | Adjacent (upstream rewrote the same worker lines) | Keep, inside upstream's worker structure |
| F14 | The second usage block (`codex_usage.py`) with usage resets | The block after the accounts, its budgeted read-only child, the pill, "Show Codex" and "Codex in title", the title segment, Quit ends a read in flight | 189 | Adjacent (title gained `attention` and a per-model stand-in) | Keep. The title carries both sides' arguments |
| F15 | Usage resets pill on accounts | The rare resets read after a good usage read, attested by a profile probe. The entry rides in `lastGood.limit_resets`. "UR n", nothing at zero. The title never carries a reset count | 182. No pin for the two conftest safety nets | Adjacent, with a security gap | Keep. D11. Pins A3, A4 |
| F16 | Policy writes under the account lock | `threshold`, `priority`, `disable` setters hold the lock across resolve, re-read and write | 3 (10 cases) | Untouched | Keep |
| F17 | Pause and resume on the store worker | In order with renames. The menu never blocks on the lock. One store read per batch. A thread that cannot start leaves nothing stuck. Quit waits | 10 | Adjacent | Keep |
| F18 | External rotation mode | While `external_rotation_label` names a launchd job whose plist exists: Settings shows one inert "Rotation: <summary>" line in place of the two auto-switch items. The in-process engine never starts and a running one stops. The engine's `may_act` gate and `switch_to(proceed=)` refuse after lock waits. `auto_switch_enabled` is never rewritten | 66 | Clash with upstream 561 and 522 | Keep. D7, D8, D14 |

Three base tests stay replaced, as in the last sync: `test_format_account_label_disabled_marker` (F11), `test_set_alias_normalizes_to_lowercase` (F5), `test_severity_ramp_and_none` (F9).

## 5. Decisions where the two sides meet

Each decision names the behaviour, the reason and the test. "RED first" means the test is written after the merge commit, fails for the stated reason, then passes after the fix.

**D3. A passed weekly window in the panels (F2 against upstream 625).**
Upstream now prints `?` for a window whose reset time has passed and deleted the roll-forward helper from `menubar.py`. Decision: the account panels keep the fork's rule. A weekly window past its reset draws as 0% with no pace, as at `main`, and as the second usage block already does. Every other surface follows upstream: the title, the text rows, `cswap list`, `cswap status`, the TUI print `?`.
Reason: the panels are the owner's main view. A slot whose week has reset has room, and the rotation job treats it so. `?` on a healthy idle slot reads as a fault. The two rules differ only between a reset and the next reading.
How: the helper and its period constant live in `menubar_panel.py` as fork code, so an upstream edit of `menubar.py` cannot delete them again. No other caller uses them.
Test: the fork's existing roll-forward tests stay green. New, RED first: a text row and the title print `?` for the same passed window (proves upstream's rule was not reverted with the helper).

**D4. Colour bands (F9 against upstream 636).**
One value set on every surface: `WARN_PCT = 75.0`, `CRIT_PCT = LIMIT_PCT = 100`. They live in upstream's new home `usage_bars.py`, with `LIMIT_PCT` added there, and `tui/theme.py` re-exports them. `cswap list` and `cswap status` bars and `list_view.countdown_style` use the same bands.
Reason: the owner's rule is "green under 75%, yellow up to the limit, red at 100%" on every surface.
Test: `test_theme.py::test_band_edges` (75.0, 100.0) stays. Upstream tests that assert 70 or 90 are retargeted to the constants, each named in the merge notes. New, RED first: a list bar at 80% is in the warn band and at 95% is still in the warn band.

**D5. The dead login note (F8).**
Upstream's `switcher.sentinel_note(sentinel, account_num)` is the one helper. The fork's one-argument copy in `menubar.py` is removed. The panel shows `menu_note(...)` of that text (the state half, without the remedy). Urgency is decided by the sentinel itself (`json_output.DEAD_LOGIN_SENTINELS`), never by comparing note text.
Reason: upstream's note now ends with the slot number, so a text comparison never matches and the row would draw grey while every fork test stays green.
Test, RED first: through `_adapt_snapshot` with a real account number, a "re-login needed" row and a "no credentials" row are urgent; a non-dead sentinel is not.

**D6. Refresh now (F10 against upstream 549).**
The fork's form stays: a press re-measures (`fresh=True`), the menu stays open, the panels redraw in place. Upstream's `_take_worker_snapshot` is kept and gains a `fresh` argument; its `refresh_plans()` call after a store-only read is kept.
Test: the fork's 45 tests and upstream's `_take_worker_snapshot` test both pass. New, RED first: a press with a hosted engine running passes `fresh=True` through `_take_worker_snapshot`.

**D7. The health row under external rotation (F18 against upstream 561 and 522).**
Upstream adds a first menu row that says whether auto-switch runs, a warning mark in the title, and a restart click. While external rotation is active:
1. The health row is not drawn.
2. The title carries no warning mark for the engine.
3. `on_restart_engine` does nothing and no notification about a stopped engine is raised.
4. `cswap menubar --auto-switch`, `--install-service --auto-switch` and the line they print do not say "auto-switch: on". They say rotation is external and name the summary. The toggle value is still written as asked; it has no effect while the agent's plist exists.
While external rotation is not active, upstream's row, mark and restart work as upstream wrote them.
Reason: with the rotation agent installed the in-process engine must not run. Upstream's row would then show "stopped, click to restart" for ever, and the click is refused.
Test, RED first: with the toggle on and the plist present, no health row, `attention` false, restart is a no-op, and the printed line. With the plist absent, upstream's three states.

**D8. Settings under external rotation.**
Settings holds every normal item except "Auto-switch accounts" and "Auto-switch threshold", with the inert "Rotation: <summary>" line in their place. Upstream's "Start at login" stays visible.
Test, RED first: the exact list of Settings titles in rotation mode, written out, not derived from the normal list.

**D9. Menu order.**
The last three top-level items stay `Refresh now`, `Settings`, `Quit` (the owner asked for Refresh now away from Quit). Upstream's new items keep upstream's relative order above them. The health row, when drawn, is first.
Test: the fork's order pin stays. New: the full top-level order in normal mode and in rotation mode, written out.

**D10. Two upstream notes reach the panels (F7).**
The panels ignore two snapshot fields upstream added, so two states would show only in text rows:
1. A confirmed quota rejection. The panel leads with a red note row `rejected (!)` with its countdown, as resolved on `ref/sync-main-0.30.0b1`.
2. A login due within a week. The panel ends with a note row carrying `oauth.format_login_expiry(...)` ("re-login in 5d 12h"), in the secondary colour.
Both use the existing note row type. No new visual element. VoiceOver text says both.
Reason: with bars on, a rejected slot would look healthy while rotation leaves it, and the expiry warning would never be seen.
Test, RED first: panel rows and spoken text for both states; absent when the fields are empty.

**D11. No fork request with a token follows a redirect (F15 against upstream 701).**
`request_limit_resets` builds its request with upstream's `bearer_request` and opens it with `open_no_redirect`. The same holds for every other fork request that carries a token; the implementer lists each one found.
Reason: upstream closed redirects on every token request in 1.7.0. The fork's resets read uses plain `urlopen`, so a redirect would carry the token to another address.
Test, RED first: a redirect answer on the resets URL counts as a failed read, and no request reaches the redirect target.

**D12. The dashboard child runs with `-P` (F1 against upstream 688).**
Both forms of the dashboard command use `python -P -m claude_swap watch`.
Test, RED first: `-P` directly after the interpreter in both forms.

**D13. `list --fresh` beside upstream's flags (F6).**
`--fresh` and `--usable-first` both exist and work together. `reserve` and `_row_eligible` take both `fresh` and `struck_ok`. Upstream's struck guard runs first; `fresh` bypasses only "not due yet".
Test: the fork's 36 tests stay green. New, RED first: `--fresh --usable-first --json` gives fresh readings in usable-first order; `fresh` never re-measures a struck row that upstream's rule holds back.

**D14. The `may_act` gate covers every switch path of 1.7.0 (F18).**
Upstream added switch paths (the `active-stale` departure, the engine restart). Each path that can switch from the in-process engine passes the fork's gate at the last point before the write and under its locks (lessons entry of 2026-11-11).
Test, RED first: under external rotation the `active-stale` path does not switch. The implementer lists every caller of the engine's perform step and the gate that covers it.

**D15. Stored menu bar settings survive every save.**
`MenuBarSettings` keeps the fork's seven fields (`show_usage_bars`, `show_names_only`, `show_codex`, `title_codex`, `codex_alias`, `external_rotation_label`, `external_rotation_summary`) beside upstream's five. Upstream's save is atomic at mode 0600 and is used as is.
Test, RED first: a save through the command line path (`_set_menubar_auto_switch`) keeps all seven keys and their values.

**D16. The proactive refresh stays deleted.**
Upstream 644 removed the refresh of an idle slot before its usage request. In `oauth.py` the fork side of one hunk carries the old block. It must not come back. Upstream's six tests for 644 pin this.

**Accepted from upstream with no fork change** (each changes what the owner sees; section 12 handles the install side):
1. `cswap run` shares chat history by default (555). The install writes `run.shareHistory false` first.
2. A saved login over about 2 KB is kept in the tool's own credentials file, not the Keychain (701).
3. The engine handles a rate-limited active account itself, with new reasons `active-usage-stale`, `active-usage-refreshed`, `no-verified-target` and the trigger `active-stale` (588, 620).
4. The engine polls disabled accounts when no enabled one is due (549).
5. The active account is read from the live login, not the name in the config file (641, 642).
6. `cswap run` prints its notices on stderr (585). Section 13 names the effect on the renew helper.
7. The room rule for consume-first moves (504). The install writes `autoswitch.hysteresisPct 0`, which gives the old rule; section 9 pins it.

## 6. Tests the merge owes

### Part A. Pins written before the merge commit (green at af9b7ae, green after)

| # | Pin | Feature |
|---|---|---|
| A1 | The top-level menu holds "Open dashboard…" and its callback starts the launcher | F1 |
| A2 | A sync tick turns the launcher's stored error into one notification | F1 |
| A3 | In a test with no marker, the real resets read is blocked by the conftest safety net | F15 |
| A4 | In a test, the real second-usage binary is never found or started (the conftest safety net) | F14, F15 |
| A5 | Every caller contract of section 8 that already holds at af9b7ae (C1 to C7, I1, W1) | callers |
| A6 | Engine at the rotation job's settings with the margin set to 0, the install's value (section 9, E1 to E3). Green on both trees | rotation |

### Part B. Tests written RED first after the merge commit

D3 (the `?` half), D4, D5, D6, D7, D8, D9, D10, D11, D12, D13, D14, D15, and section 9 E4.

### Part C. Test ID audit

As in the last sync: collect test IDs on three trees (fork `main` plus part A, the tag alone, the merged result). Every tag ID is in the merge except tests the fork replaces on purpose, each named with its reason. Every fork ID is in the merge except tests changed on purpose, each named with its reason.

## 7. Stored data

Nothing in 1.7.0 migrates or rewrites a store file on import or on the first command. No schema version changes. Each file below is read in its 0.29.0 form.

| Data | What 1.7.0 does | What the merged build must keep |
|---|---|---|
| `sequence.json` | Read unchanged. Same key set | Aliases with capitals resolve (F5) |
| `settings.json` | Read unchanged. New optional sections. An optional hand-made `settings.local.json` overlays it | Nothing |
| `autoswitch_state.json` | Read unchanged. `leftTrigger` can be `active-stale` | Nothing |
| `cache/usage.json` | Read unchanged (schema 2) | `lastGood.limit_resets` carried by every writer, `adopt` included (F15); `post429FloorUntil` (F6) |
| `cache/limit_resets_attempts.json`, `menubar_codex_launches.json` | Unknown to upstream, left alone | Read and written as at `main` |
| `menubar_settings.json` | Upstream's save writes its dataclass only | D15 |
| `credentials/.creds-N-<addr>.enc` | Same name and format. New: a login too long for the keychain tool's input line is written here at the slot's next save and the keychain item is deleted. Read order is file first, as before | Nothing. Both local scripts read the file first |
| Keychain items | Same service and account names | Nothing |
| Log file | Becomes mode 0600 on first use | Nothing |
| New files | `cache/subscription_plans.json`, `menubar_worker.json`, and on use `login.command`, `history-conflicts/`, `signin/`, `desktop/`, `cache/tokens_ledger.json` | Nothing |
| Session profiles | With sharing on, the first `cswap run N` links the profile's history to `~/.claude` and moves the profile's own history there. One-way | Nothing in code. The install writes the setting first |
| Menu bar launchd job | Same label. The first plain `cswap menubar` rewrites the plist to run `cswap menubar --foreground`, mode 0600, and restarts the job | Nothing |
| Legacy keychain migrations | Recorded as applied on this install. Cannot fire | Nothing |

Moving back to 0.29.0 after 1.7.0 has run: section 12, "Way back".

## 8. The three local callers

None of them is changed by this work. Each row is pinned by a test in the new file `tests/test_external_callers_contract.py` (synthetic fleet, the suite's keychain and network fakes). The test names say which caller depends on the row, so a future sync that breaks one says so.

| # | Caller | Contract |
|---|---|---|
| C1 | rotation job | `cswap auto --once --json --model Fable --strategy consume-first --threshold 99.9` parses; with `--dry-run` too. 99.9 is inside the allowed range |
| C2 | rotation job | The same with `--model ""`: the empty value clears the configured model |
| C3 | rotation job | Exit codes of `auto --once`: 0 switched, 1 error, 2 no action, 3 blocked |
| C4 | rotation job | One JSON object per stdout line. `poll` carries `active.number`, `active.email`, `headroomPct` for every managed account (null when unknown), `windowsPct[N]` with the keys `7d` and the model name, and `5h` only when the account reports a five-hour window. The keys of `headroomPct` are strings, `active.number` is an integer, the quarantine `number` is a string. `switch` carries `from.number`, `to.number`, `to.email`, `trigger`, `dryRun`. `no-switch` carries `reason`, `detail`. The quarantine event is `account-quarantined` with `number`, `email`, `reason`. The engine also prints these shapes, and the rotation job takes each (read in its source on 2026-12-22): a poll with no managed live login has `active` null and an empty `headroomPct`; `windowsPct` is left out when no account's headroom is known, and otherwise holds exactly the accounts whose headroom is known; a switch's `from` is null when no login was live, and its `number` is null when the account left is one the tool does not manage (never in a dry run) |
| C5 | rotation job | `cswap switch N --json`: one object with `switched`, `from`, `to.number`, `to.email`, `warnings`. A live session profile gives a warning that contains `live session` |
| C6 | rotation job | `cswap disable N`, `cswap enable N` set and clear `accounts[N].disabled` in `sequence.json` |
| C7 | renew helper | `cswap run N -- auth login --email X` parses and splits its arguments at `--` |
| I1 | renew helper | Every name it imports exists and accepts the call it makes: `macos_keychain.get_password(service, account)`, `keychain_account_name()` with no argument, `KEYCHAIN_ERRORS`; `paths.get_backup_root`, `get_default_global_config_path`; `session.session_dir_for(root, num, email)`, `keychain_service_name`, `read_session_identity`, `is_session_stale`, `stale_marker_for`, `STALE_MARKER`, `read_session_credentials(d)`, `session_identity_drifted(d, email, org)`; `locking.FileLock(path, timeout=...)` with `acquire` and `release`; `models.Platform`; `oauth.credential_fingerprint`; `process_detection.is_pid_alive`; `usage_store.AUTH_DEAD_STRIKES == 1`, `SCHEMA_VERSION == 2`, `UsageStore._matches(row, ident)`; `switcher.ClaudeAccountSwitcher()` with `_get_sequence_data`, `backup_dir`, `lock_file`, `_usage_store.path`, `.entries(ident)`, `._lock()`, `_store._backup_enc_path(num, email)`, `_store._read_account_credentials(num, email, failed)`, `write_account_credentials(num, email, creds)` |
| W1 | usage widget | `cswap list --json` and `cswap list --json --fresh` give `schemaVersion` 1, `activeAccountNumber`, and per account `number`, `email`, `active`, `usageStatus`, `usage` always, `alias` when one is set, `usageFetchedAt` on a row with usage, `lastGoodUsage` and `lastGoodFetchedAt` on a row whose usage is null, `usageError` on an unavailable row; inside `usage` the windows `fiveHour`, `sevenDay`, `scoped`, `spend` with `pct`, `resetsAt`. Each `scoped` window has a `name`. A weekly window (`sevenDay`, each `scoped`) whose pace can be computed also has `expectedPct` (a number), from which the widget draws the pace tick, and `aheadOfPace` (a Boolean), which it speaks as "ahead of pace"; `fiveHour` never has them. A five-hour window the endpoint does not report is left out of `usage`, never printed as null or as 0 (the owner's accounts report none, and the widget then draws no session row); the code leaves out any window that is not reported, and only the five-hour case is pinned. `spend` also has `used` and `limit` (numbers) and `currency`. A command refused with a handled error (a store it cannot read, for one) prints one object with `error.type` and `error.message`, which the widget shows. This is every key the widget's mapper reads (checked at its commit c7b879c on 2026-12-21) |

The exact command lines are the rotation job's own, so the model name in C1 is part of the contract.

## 9. Rotation behaviour

The rotation job passes line 99.9 and strategy consume-first, and the usage endpoint reports whole numbers. The owner's policy, in order: keep the orchestrating model available, spend each account to 100% with the soonest-expiring quota first, switch with no input.

Upstream 504 added a room rule: a consume-first move below the line needs `hysteresisPct` points of room on every window of the target (default 10), and an escape from a full account prefers targets with that room before the soonest reset. At the default, up to 10 points of soonest-expiring quota on each account can stay unused. That is against the policy.

Decision: no engine change in the fork. The install writes `autoswitch.hysteresisPct 0`. Read in the 1.7.0 engine (`autoswitch.py` candidate ranking), a margin of 0 reduces each of the three affected branches to the old rule:

| # | Case at line 99.9, consume-first, margin 0 | Expected |
|---|---|---|
| E1 | Active below the line. A peer at 99% on its tightest window resets sooner | The engine moves to the peer (opportunistic consume-first) |
| E2 | Active at 100%. Peer A at 95% resets tomorrow, peer B at 20% resets in five days | The engine lands on A (soonest reset, any room) |
| E3 | Active at 100%. Every peer at 100% | Blocked, exit 3 |
| E4 | The same fleet as E1 and E2 with the default margin 10 | Upstream's rule: no move in E1, B in E2. This proves the setting is what restores the old rule |

E1 to E3 are written before the merge (part A). They set the margin to 0 themselves and are green at af9b7ae, where the margin does not enter a consume-first move, and green after the merge. E4 is RED first after the merge. If a test shows that a margin of 0 does not give the old rule in some branch, stop and report: the decision above is then open again.

Accepted engine changes (no pin beyond upstream's own tests): the rate-limited active account path, polling of disabled accounts, the active account from the live login.

## 10. Gates before the pull request

1. Suite counts on three trees: fork `main` plus part A, the tag alone, the merged result. The final tree is green on three runs in a row and once more on the committed tree.
2. The first full run of each new tree, and every run of the tag alone, goes through the guard: `sandbox-exec -f <guard profile>` in front of the test command. The guard refuses the keychain tool, `launchctl`, `open`, `osascript`, the installed tool, the real command line apps, outside network, and writes to the live store, the live login files, launchd jobs, keychains and installed tools. A test that fails only under the guard is a finding: it reaches a real resource. Report it; do not weaken the guard. Three tests are the known exception on both trees: they start `/bin/ps`, a setuid program, which macOS refuses to start inside any sandbox (`test_process_detection.py::TestProcessStartedAt::test_own_process_started_in_the_past`, `test_spawn.py::TestOnMacOS::test_ps_output_arrives_via_posix_spawn`, `test_spawn.py::TestOnMacOS::test_armed_fork_hook_stays_silent`). Measured on 2026-12-21: fork plus part A 4,264 passed and 5 skipped outside the guard; the tag alone 4,623 passed, 13 skipped and those 3 failed inside it.
3. The test ID audit (section 6, part C).
4. A dev environment of the worktree's own (`.venv` inside the worktree, editable install with the menu bar extra and the dev group), so the version the tests see is the tree's.
5. Each part B test is shown RED with its failure line before the fix.
6. Synthetic captures of the menu panels after the merge (the guarded capture script), for a look before the install: normal, rejected, login due, dead login, a held slot, the second usage block.
7. The lead runs the privacy search before every push and the real-data check of section 12 step 0 before the install. The implementer does neither.

## 11. Review

Tier C (locking, sync, stored sign-ins). Round 1 and the last round read the whole change. Stop rule: four quiet rounds in a row. Every valid serious finding gets a test that failed before its fix. Two fix-caused serious findings in a row in one area: that part of this specification is written again before another fix. The last upstream sync took seven rounds.

## 12. Install (needs the owner's word "install")

Not part of the pull request. Recorded here so the proof and the way back are specified before anything changes.

**Step 0, before the word, with no change to the live tool:** the real-data check. The merged build and the installed build each run `list --json` and `auto --once --json --dry-run` (both phases) inside the guard, with `HOME` set to a copy of the store that holds no credentials folder. Key sets, exit codes and event kinds are compared. The copy is deleted after.

**After the word, in this order:**
1. Not inside a renewal: no renewing marker, no sign-in deadline inside the next day.
2. Copy `~/.claude-swap-backup` aside, and the four saved logins with it, into an owner-only folder. Values are never printed.
3. With the installed 0.29.0 build: `cswap config set run.shareHistory false` and `cswap config set autoswitch.hysteresisPct 0`.
4. Stop the rotation agent. Confirm no tick is running.
5. Install the merged build from the fork's `main` checkout, from a shell with no profile variables set.
6. `cswap --version` says 1.7.0. `cswap list --json` reads four accounts.
7. Plain `cswap menubar` once. It rewrites the plist and restarts the menu bar on the new build.
8. Start the rotation agent.

**Proof:**
1. Two ticks of the rotation job exit 0 or 2, and its log shows four accounts.
2. The menu shows four accounts with bars, the second usage block, the Rotation line in Settings, no health row.
3. `cswap-renew --status` prints its table and a dry run of one slot works.
4. `cswap list --json --fresh` answers (the widget's call).
5. "Open dashboard…" opens the dashboard under the launchd service.
6. One installed copy, version 1.7.0, no app bundle in /Applications.

**Way back to 0.29.0:**
1. Stop the rotation agent. Reinstall from the fork at af9b7ae.
2. Run that build's `cswap menubar --install-service`. It writes the plist without `--foreground`, which 0.29.0 does not know, and puts it back in the launchd folder if "Start at login" was turned off.
3. Start the rotation agent.
4. Nothing else is needed: 0.29.0 reads the credentials files first and puts a login back in the Keychain at its next save; the settings written in step 3 above are known to 0.29.0; new files are ignored.

## 13. Out of scope and known limits

1. **The renew helper and a blank active login.** `cswap run` now starts the session profile when the default login is signed out (upstream 563) and prints its notices on stderr (585). The helper reads those notices on stdout only and guesses from the name in the config file. For an inactive slot, the usual renewal, the guess is right and nothing changes. For the active slot with a blank login, the sign-in lands in the session profile and the helper reports FAILED. Upstream then copies a renewed profile login into a struck slot's backup by itself (629, 643), but NOT while that slot is the active one (read on 2026-12-23: `_session_login_replaced` and `_save_session_login` both step aside for the active slot), so in this very case the new login stays in the session profile and the live login stays blank. The remedy: `cswap login N`, which writes the saved login and the live login (since 2026-12-23 also from the menu: `tasks/spec-relogin-from-menu.md`), or a sign-in inside the running app for the active account, which 1.7.0 adopts by itself (622). The helper change is its own piece of work with its own review.
2. Stale premises in the two scripts' comments (the engine never polls a disabled account; a refresh takes 10 s at most) are not changed here.
3. No pull request against upstream. Features go upstream as pull requests of their own.
4. The request log (upstream 573) does not record the fork's profile probe or resets request.
5. `claude.disableAccountDialog` is not set by this work. It is the owner's choice.
6. A later rebuild of the fork that keeps the version string 1.7.0 is not seen as a new build by plain `cswap menubar`. Restart the service by its launchd label after such a rebuild.

Known limits found by the review of this merge and not changed here. Each was read against the merged tree, the tag and the fork's `main` before it was deferred:

7. A recovered account that becomes active is polled at the ordinary interval although its floor after a rate limit runs longer. Inherited from the fork's `main`.
8. For one collection pass, a slot whose renewed session login was just adopted still shows "re-login needed". Upstream's own path; the next snapshot corrects it.
9. A five-hour window past its reset still draws as full and marks the panel exhausted. Inherited; D3 covers weekly windows only. The owner's accounts report no five-hour window.
10. A setup token saved over an existing account by `add-token --email` (no `--slot`) keeps the slot's stored uuid. With the header probe on, the slot can then show the earlier login's usage resets pill until that grant expires. It needs a setup-token slot, the header probe and a token of another account given under an existing address; none is part of the owner's install. The fix is a change of its own: where a token-only slot is recognised (the carry in `usage_store.py`, or the replace branch of `add-token`).
11. If the in-process engine's thread cannot start, the health row says "running". Upstream's own order in `_start_engine`; on the owner's install the engine never starts.
12. If the worker thread of a Refresh now press cannot start, the row stays busy until the menu closes. Inherited from the fork's `main`.
13. The TUI's auto screen runs an engine without the "may act" gate, as on the fork's `main`.
14. CLOSED on 2026-12-22 by the change specified in `tasks/spec-ci-portability.md` (its section 4). As it stood: Gaps that the last review round named after the review had met its stop rule. The code is right in each case; the next change to the file closes them. In `tests/test_external_callers_contract.py`: a successful list answer is not checked to carry no `error` object; an alias is not checked to be absent on an account that has none; an event of a kind a test does not ask for (a quarantine event in a live switch stream) is not type-checked; pace keys are not refused on `spend`; the widget fixture's live account is the last of the roster, so a wrong `activeAccountNumber` that always names the last account would pass there. In `menubar_panel.py` and `menubar_panel_view.py`: the two comments on urgent panel notes do not say that a highlighted row draws the note in the selection colour.
15. CLOSED on 2026-12-22 by the same change: the workflow is green on Linux and Windows, and the Windows run reaches its end. As it stood: The fork's own tests do not pass on Linux or Windows. The pull request of this merge was the first on which the repository's test workflow ran for the fork (no run is recorded before 2026-12-21). On Linux two tests fail; on Windows seven fail and the run stops early with an interrupt, so more may be hidden there. All eight distinct tests are the fork's own, were already on the fork's `main`, and none is upstream's. They assert macOS or POSIX facts: error number 61 as "connection refused", the store folder at its macOS place, a file mode of 0700, `SIGKILL`; and the second usage block ends its child with `os.killpg`, which Windows does not have. The macOS jobs of the workflow were given no runner in two attempts (a capacity notice of the hosting service), so the macOS evidence is the local suite. The owner's install is macOS. Making each fork test state its platform or pass on all three systems is a change of its own, and it comes before any fork feature goes upstream.

## 14. Sources

Research notes of 2026-12-21, outside the repository (they name local paths): `sync-1.7.0/research/01-stored-data-and-service.md`, `02-daemon-and-renew-contract.md`, `03-fork-features-and-overlap.md` in the sync's captures folder. Notes of the last sync: `sync-0.29.0/merge-notes.md`. Upstream: the release notes of 0.30.0 to 1.7.0, `docs/architecture.md`, `docs/auto-switch.md`, `docs/json-output.md`, `docs/menubar.md`, `docs/session-mode.md`, `CONTRIBUTING.md` at the tag.
