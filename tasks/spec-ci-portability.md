# Specification: the fork's tests pass the test workflow on every system, and the contract gaps are closed

Written 2026-12-22. Branch `test/ci-portability`, from `main` ccf7377 (the merge of upstream v1.7.0). It closes items 14 and 15 of section 13 of `tasks/spec-upstream-1.7.0.md`.

## 1. Goal

1. The repository's test workflow (`.github/workflows/ci.yml`: Linux on Python 3.12 to 3.15, Windows on 3.12, macOS on 3.12 and 3.15) is green on every job that is given a runner, on the pull request of this branch and on `main` after it lands.
2. On Windows the run reaches its end. Today it stops early with a `KeyboardInterrupt`, so the seven failures it shows are not the whole list.
3. Nothing a test checked on macOS before is checked less now.
4. The five gaps in the caller contract tests and the one comment that the last review round of the merge named (item 14) are closed.

The installed tool is not touched by this work. No behaviour changes on macOS.

## 2. What is known (measured on 2026-12-21 and 2026-12-22)

The workflow ran for the fork for the first time on the pull request of the merge. Logs of the failed steps are outside the repository, in the captures folder of the merge (`sync-1.7.0/ci/`).

| System | Result at ccf7377 |
|---|---|
| Linux, each of four Python versions | 2 failed, 5,707 passed, 27 skipped |
| Windows | 7 failed, 2,116 passed, 135 skipped, then `KeyboardInterrupt` and the run stops |
| macOS, Python 3.15 | 5,724 passed, 12 skipped, 0 failed (the two AppKit test files are skipped there: the workflow installs no `menubar` extra) |
| macOS, Python 3.12 | no runner was assigned in three attempts; no test ran |

The eight distinct failing tests are all the fork's own. Their causes, as read from the logs:

| # | Test | Fails on | What it assumes |
|---|---|---|---|
| 1 | `test_menubar.py::test_real_status_bearing_errors_carry_only_their_number` | Linux | That error number 61 is "connection refused". That is macOS's number; on Linux 61 is another error, so `OSError(61, ...)` builds no `ConnectionRefusedError` |
| 2 | `test_autoswitch.py::TestAbandonedSwitchContract::test_check_closing_during_the_adoption_lock_wait_keeps_only_the_adoption` | Linux, Windows | The store folder at its macOS place (`.claude-swap-backup`), and `/` between path parts |
| 3 to 5 | `test_codex_usage.py`: `test_newest_rollout_reading_newest_timestamp_across_files`, `test_newest_rollout_reading_looks_back_seven_days_and_reads_five_files`, `test_oversized_rollout_number_does_not_hide_valid_readings` | Windows | Not yet known: the reading comes back as none there |
| 6 | `test_codex_usage.py::test_close_kills_the_childs_group_itself_when_the_worker_is_stuck` | Windows | `signal.SIGKILL`, which Windows does not have |
| 7 | `test_locking.py::TestFileLock::test_holds_path_follows_the_file_at_the_path` | Windows | That an open file can be replaced (WinError 32) |
| 8 | `test_menubar.py::test_create_dashboard_script_is_owner_only_executable` | Windows | A file mode of 0700 |

After the first push (f917c40) the workflow gave: Linux green on all four versions; Windows to its end with 5,441 passed, 296 skipped and 1 failed. So the interrupt was the liveness probe described below. The one failure left is `test_usage_store.py::TestLimitResetsAttemptsAcrossReadersAndProcesses::test_holds_during_atomic_replace_sees_complete_entry`, and reading it showed a fault that is not the test's alone (decision D1 in section 3a).

The likely cause of the interrupt, to be proven by the workflow and not assumed: `os.kill(pid, 0)`. On POSIX that asks whether a process exists. On Windows the same call sends a console interrupt to the process group `pid`. The fork has it in `menubar._pid_alive` (the sweep of stale dashboard scripts) and in a helper of `tests/test_codex_usage.py`. The tool's own portable probe is `process_detection.is_pid_alive`.

## 3. Rules

1. **A test asserts behaviour, not a platform's constant.** Where the value differs by system, the test takes it from the system or from the code under test: `errno.ECONNREFUSED`, the store folder the switcher itself reports, paths compared as paths.
2. **A behaviour that exists only on some systems is tested only there, and the test says so.** POSIX file modes, POSIX signals and process groups, replacing an open file, AppKit, launchd. The skip is as narrow as the behaviour: one test, or one assertion inside a test that otherwise runs. It names its reason in words. It asks for the capability where there is one to ask for (`hasattr(signal, "SIGKILL")`, `os.name == "posix"`), not for a system's name.
3. **Code or test: each failure is ruled.** If the fork's code is wrong on a system where that code can run in use, the code is fixed, and the failing test is its proof. If the code cannot run there in use (the menu bar, the launchd agent, the second usage block's child handling), the test is skipped there under rule 2. One exception, because it harms the run itself: **no code and no test ever sends a signal to find out whether a process exists.** A liveness probe that would signal on Windows uses the tool's portable probe there. On macOS and Linux its answers stay exactly as they are (among them: unknown counts as alive in `menubar._pid_alive`).
4. **Nothing is weakened on macOS.** No test that ran on macOS before is skipped there. The local suite does not lose a passing test: 6,068 passed at ccf7377, inside the guard, on Python 3.15 with the `menubar` extra.
5. **No fix by deletion.** A failing test is not removed and an assertion is not dropped to make a job green. An assertion may be made conditional under rule 2.
6. **The workflow file is not changed.** In particular no job is removed and no test selection is added per system (its own comment says why).
7. **No new feature and no refactor.** A production change is made only under rule 3, is as small as the rule needs, and is listed with its ruling.
8. Text the fork writes carries no em dash and no emoji. Synthetic fixtures only.

## 3a. Decision D1: a read that Windows refuses for a moment

The fork's attempts file (`LimitResetsAttempts`) is replaced by a rename and read without the lock. On Windows a read that arrives while the file is being replaced, or while a scanner has it open, is refused. The fork's reader took a refused read for an empty file: a reservation then looks lost, and inside `reserve` the other accounts' stamps would be written away. Upstream has a helper for exactly this, `fsutil.read_text_with_retry`, and the fork's reader now uses it.

The helper does not work on a real Windows, by what the interpreter's source says: it retries only when the error carries a Windows error number (5, 32 or 33), and a refused `open` carries none. `open` goes through the C runtime there, which reports `EACCES` alone; only calls such as `os.replace` carry the Windows number. Every test of the helper sets the number by hand, so none shows it.

Decision: the helper is corrected in the fork, on Windows only: a refused `open` (`EACCES` with no Windows error number) counts as a passing refusal and is retried on the helper's own schedule. macOS and Linux do not change (the helper leaves POSIX untouched, and still does). The correction lives in upstream's own function because the cause is there; it is small, and it is to go upstream as a change of its own.

Proof, on the runner and not by a stand-in alone: one test that runs only on Windows makes a real refusal (it holds the file open with no sharing), shows the shape of the error a plain read then gets, and shows that the helper's read succeeds once the holder lets go. The stress test of the attempts file keeps its assertions; where a reader can be refused its writer rests a few milliseconds between two replaces, and on POSIX its loop is unchanged. On every system the test fails if its writer thread ends before the last read.

The runner has answered (2026-12-22, at 285224a): the Windows-only test ran and passed, so a refused `open` on a real Windows is a `PermissionError` with `EACCES` and no Windows error number, and the corrected helper reads past it.

Accepted cost of the decision, on Windows only and only when one of the tool's own files refuses every open for good (a broken install): each read of that file now spends the helper's whole schedule, about 0.75 s, before it gives up. A switch reads the live config three times (2.3 s in all, one read under the switch locks) and then fails, as it did before without the wait. An attempts file that can be neither read nor replaced costs each account's worker that wait under the store's locks; the usage answer still comes, and only the optional resets request is left out, as before. A passing refusal, which is what the helper exists for, costs milliseconds. These two cases are named when the correction goes upstream.

## 4. Item 14: the contract gaps (tests only, `tests/test_external_callers_contract.py`)

1. A successful `list --json` and `list --json --fresh` answer carries no `error` object (the widget refuses the whole answer when it sees one).
2. An account that has no alias has no `alias` key; the alias of one account is never printed on another.
3. Every event of a kind that contract row C4 names is type-checked wherever it appears in a stream a test reads, also when the test did not ask for that kind (a quarantine event in a live switch stream).
4. The pace keys are refused on `spend` as they are on `fiveHour`.
5. In the widget fixture the live account is neither the first nor the last of the roster, so `activeAccountNumber` cannot be told from the schema's number or from the last roster number.
6. The two comments on urgent panel notes (`menubar_panel.py`, `menubar_panel_view.py`) say that a highlighted row draws the note in the selection colour. Comments only.

Each new or stronger assertion is shown to fail on a scratch break of what it names.

## 5. Proof

1. Local, macOS, inside the guard, twice in a row: the full suite on Python 3.15 with the `menubar` extra. No fewer passed than 6,068 plus the new tests; the three known guard-only failures and no other.
2. The workflow on the pull request: every job that gets a runner is green. For Windows the summary line shows no interrupt, and its passed, skipped and failed counts add up to a full run.
3. For each of the eight tests and for each further failure the completed Windows run shows: the ruling (code or test), the action, and the job result that proves it.
4. A list of every skip this branch adds: test, condition, reason. Each is checked against rule 2.

Linux and Windows cannot be run on the developer's Mac. Their proof is the workflow, read after each push. The pull request is opened as a draft with the first push, so the workflow's result is read before the review ends.

## 6. Review

Tier C: the tests guard locking, switching under the external rotation gate and the caller contract. Round 1 and the last round read the whole change. Stop rule: four quiet rounds in a row.

## 7. Out of scope

1. Running the two AppKit test files in the workflow (it would need the `menubar` extra there, a change to the workflow file).
2. The other known limits of section 13 of the merge's specification (items 7 to 13).
3. Any change to what the installed tool does on macOS.

## 8. Found on the way and left, each outside this change's two items

Each is the tool's own code or tests, not the fork's tests' portability. They are named here so that they are not found twice, and most belong with what goes upstream.

1. The tool's own tests do not fully pin that the safety copy of a displaced live credential is made before the live credential is overwritten. Measured: a copy made right after the overwrite, inside the same try block, passes all of them, because the rollback puts the old login back and the tests read only the end. The code does it in the right order today. One test would close it: the copy exists when the live credential is written.
2. `tests/test_fsutil.py` has an upstream test of the retrying reader that requires exactly four reads where its last read is real; a scanner's refusal of that read on a real Windows would fail it.
3. `credentials.py` reads the live credential file with no retry (near line 814); one refusal on Windows makes the login unreadable for that call.
4. `UsageStore._read_rows` reads `usage.json` with no retry: the same weakness the attempts file had.
5. `codex_usage._rollout_files` can take no file on Windows (a folder's listing carries no link count there; `os.lstat` would). Only the macOS menu bar runs it.
6. `oauth._run_claude_version` looks first on PATH and then in the usual place under a name without `.exe`; on Windows that second lookup always misses, so a program that is not on PATH gets the fixed version number.
7. `process_detection._is_pid_alive_windows` answers "dead" for a process it may not open.
8. A live switch that leaves a login whose config names an account the tool does not manage reports that account with a null number and keeps only a safety copy of the login (upstream's own path; the rotation job takes the null; row C4 of the contract says so).
