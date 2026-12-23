# Specification: start an account's re-login from the menu

Written 2026-12-23. Branch `feat/menubar-renew-signin`, from `main` 3f85f4e. The owner's words, with a picture of the menu that showed the note "re-login in 6d 14h" under an account: "why not have UI that i can click here to execute relogin from the menu bar ?", and then "build it".

## 1. Goal

A sign-in lasts about four weeks. When it runs out, the account stops working until a person signs in again in a browser. Today the menu says when that will be ("re-login in 6d 14h") and the person must then remember a command and open a terminal for it.

After this change the menu itself starts the re-login of one account: two clicks open a Terminal window in which the sign-in runs. The browser step stays the person's own.

Nothing else changes: the account panels, the note in them, the other menu items and what the tool does when nobody clicks the new item.

## 2. What is there today (read in the source at 3f85f4e; notes with file and line are outside the repository)

1. The tool can sign in an existing account again in place: `cswap login N`. It prints a link, takes a pasted code, checks that the address and organisation are that account's, writes the saved login, also writes the live login when that account is the live one, and lifts a dead mark. It needs a terminal that can carry the code.
2. The menu already opens a Terminal window for one command: "Open dashboard…" writes a one-use script into the store folder, which removes itself, pins five environment names, and waits for Return after a failure; a failure to open becomes a notification on the next tick; stale scripts of dead menu bar processes are swept. Its texts and its file name prefix are the dashboard's own.
3. The time a sign-in has left is in every account row of the menu's snapshot (index 8, seconds since the epoch, or none), for all accounts and not only within a week. `oauth.format_countdown` writes it as "6d 14h". The note in the panel uses `oauth.LOGIN_DUE_WITHIN_S` (7 days) and says "re-login needed" past the time.
4. A dead login is a row whose reading is one of `json_output.DEAD_LOGIN_SENTINELS`: "re-login needed", or "no credentials" for a login that was blanked.
5. The top-level order of the menu is pinned by one literal list in the tests, and "Rename account" must follow "Pause / resume account" directly.
6. The menu bar's settings are a dataclass; a key that is not a field does not survive a save. Two fields already name something outside the repository (the external rotation agent's label and summary), are empty by default and are held to a strict form when read.

## 3. Behaviour

### 3.1 The item and its place

A new top-level item, **Re-login account**, with a submenu. It stands in the group of account items, after "Rename account" and before "Remove account":

    Add account
    Pause / resume account
    Rename account
    Re-login account
    Remove account

Reason for the wording: the panel says "re-login in 6d 14h" and "re-login needed", and the group's items all read "<verb> account". One word for one thing.

The item is there in normal mode and under external rotation alike.

### 3.2 The rows of the submenu

One row for each account that can be signed in again. Two kinds cannot, and `cswap login` refuses both: an API key, and an account that was added from a token and has only a placeholder address. Those are left out. So is a slot whose number is not plain digits (a roster edited by hand): the command names an account by its number, and a word in that place would be read as a name. With no such account the submenu holds one greyed row, "No account to sign in", as the sibling submenus do for an empty roster.

A row has two parts on one line:

    1  Mon              6d 14h
    ──────────────────────────
    2  Wed             20d 15h
    4  Fri             22d 10h
    3  Thu              25d 4h

1. **Left: the account**, as the account rows and panels name it: the slot number, then `account_identity(email, alias, names_only=<the setting>)`. With "Show names only" on, an alias stands alone; off, the address follows in parentheses. The account's text is one line: a tab, a line break or another control character in a stored name (possible only in a roster edited by hand; the tool's own rename strips them) becomes a space, so the one tab of the row is the one before the time.
2. **Right: the time left**, right-aligned, so that all rows share one right edge, in digits of equal width:
   - a known time in the future: `oauth.format_countdown` of it ("6d 14h", "5h 12m", "45m");
   - a time that has passed, or a dead login: `needed` (the panel's own word for that state);
   - no time known and the login not dead: nothing.
3. **Order: the most urgent first.** Dead logins and passed times, then known times ascending, then rows with no time; equal rows by slot number.
4. **One divider** separates the rows that are due (dead, passed, or within `oauth.LOGIN_DUE_WITHIN_S`) from the rest, and only when both groups have a row. A row is due exactly when its panel carries a re-login note or a dead login's note (for a blanked login the panel's words are "no credentials" and the row's are `needed`).
5. **Colour: the system's own.** The account in the menu's text colour. The time of a due row in the same colour, the time of any other row in the secondary colour. No red: red stays the panel's sign for a dead login.
6. A row is a plain menu item with the system's highlight and no custom view. The right column is made with the text of the item itself (an attributed title with a right-aligned stop), not with a picture. When that title cannot be made, or cannot be set on a row, the row keeps its plain title (the account, two spaces, the time). Every row carries its spoken text on either path, and a failure in one row never stops the menu from being built.
7. **Spoken text:** the account as above, then "re-login in <time>", "re-login needed", or nothing: the panel's own words.

The times are as old as the last rebuild of the menu, as every submenu's content is; no rebuild happens while the menu is open.

### 3.3 A click

A click on a row starts that account's re-login in a new Terminal window.

1. **The command.** By default the tool's own: `<this install's cswap> login N`, found the way the dashboard's command is found (the launching console script, absolute; never a name left to PATH).
2. **An own helper.** The setting `relogin_helper` (new, section 3.5) may name a program that renews one account when called as `<program> N`. When it is set and usable, a click runs it in place of the tool's command, with one exception:
3. **The live account when it is signed out** (the account in use, with no credentials in the live login) always gets the tool's own command. Only that command writes the live login, so only it brings a signed-out session back; a helper that renews saved logins cannot. This state is read from the store at the click, on the worker thread, as the roster is (item 4): the drawn menu can be a refresh behind, and a login is blanked exactly when a sign-in ends. The helper runs only when that read shows that the account is not the signed-out live one. When the read fails or cannot tell, the click runs the tool's own command: it is right for every account. It cannot tell when the keychain does not answer (also when a login file stood in for it: the file can be behind the keychain), and for a roster record with no organisation field, which only the tool's migration can compare, and the migration writes. The read itself writes nothing and asks nothing of the network. With no helper set there is nothing to choose, and the live login is not read.
4. Before anything starts the account must still be in the roster under that number, address and organisation (the row was built at the last rebuild; the rename item pins the same three). If it is not, nothing starts, and the next tick says so in a notification. The re-login does not follow an account to another slot, as a rename does: the command names the slot, and the person chose the row by its number. A limit that stays: between this check and the start of the command in the window a moment later, another command can still exchange two slots. The command then asks for the slot's new holder; the tool's command stores nothing unless the person signs in as that holder, so no login is written to the wrong account.
5. Every decision of a click (who holds the slot, which program runs) is made from state read at the click. The drawn menu decides one thing only: which rows there are.
6. A click while an earlier click's window is still being opened is dropped, as the dashboard's is. A second re-login while one runs is not prevented by the menu: an own helper refuses it itself, and the tool's command stores nothing when the login it reads back is not the account's.

### 3.4 The Terminal window

The window is opened by the mechanism of "Open dashboard…", generalised so that a second job can use it; the dashboard's own texts, file name and behaviour stay exactly as they are (its tests stay green unchanged, or change only in the names of helpers they call).

For a re-login the one-use script:

1. removes itself first and pins the same five environment names, as the dashboard's does;
2. prints one line that says what the window is for: `cswap: re-login of account N`;
3. runs the command;
4. then waits for Return ("Press Return to close this window.") after every exit of the command, success included, so that the result stays readable whatever the Terminal profile does with a finished window; after a failure it first prints `cswap: the re-login exited with status S.` Only an interrupt that ends the shell itself ends the window without the wait.
5. Its file name has its own prefix, and the sweep of stale scripts knows both prefixes. The sweep takes a name of exactly the launcher's form and no other: the prefix, the digits of a process number, a dot, a middle part that is not empty and holds no dot, and `.command`. Names of any other form are left alone (`<prefix>4242.command`, `<prefix>4242..command`, `<prefix>4242.my.notes.command`).

A failure to open the window becomes a notification on the next tick, titled "Could not open the re-login", as the dashboard's failure does under its own title. Each failed start is told once: two starts that both fail before one tick give two notifications, in the order they failed.

### 3.5 The setting

`MenuBarSettings.relogin_helper`: text, empty by default. An absolute path to a program.

- It is usable when it is an absolute path to an existing regular file that the user may execute. Checked at each click, not once at the start.
- Set but not usable: a click that would run it runs the tool's own command, and the log gets one warning that names the value and the reason (not at every click: once per value and reason; another value, or another reason for the same value, warns again). A click that never runs the helper (3.3 item 3) does not check it and warns of nothing.
- A value of the wrong type in the file is read as empty by the settings loader, with no warning of its own, as for every other field.
- It survives every save of the settings, as the fork's other fields do.
- It is written by hand in `menubar_settings.json`, as the two external rotation fields are; the README says how, in the same place.
- No command line option, no item in the Settings submenu.

Nothing in the repository names the owner's helper. On the owner's install the setting names it (section 7).

### 3.6 A dead login is never hidden by an older reading

The rows and the panel show a dead login from the snapshot the menu keeps. That snapshot is reconciled with the one before it: a read that has no reading of its own keeps showing the reading the menu already had. Until this change that rule also carried an older healthy reading over a read that says the login is dead ("re-login needed" or "no credentials") when that read had no reading of its own (the account's stored reading was gone). The row then showed a time, and the panel no note, for a login that needed a new sign-in.

After this change such a read is shown as it is when the menu did not show that dead state yet: the dead state, and nothing of the older reading. A dead login that the menu already showed keeps the reading it was shown with (that rule is older than this change and has its own test). The mirror case (a dead state that the new read no longer reports) was already handled so. A read that is behind a newer reading (it has an older time of its own) still gives way to the newer reading, dead or not: that is a late worker, and the newer reading is the truth.

## 4. Rules for the change

1. The dashboard's behaviour does not change. The launcher is generalised by giving it the job's own texts and prefix, not by a second copy of its code.
2. No program name reaches a shell unquoted, and the account number in the command is the roster's own digits. The script is built by the same builder that quotes the dashboard's command.
3. Nothing the tool does without a click changes: no new timer, no new read, no notification without a click.
4. Text the fork writes carries no em dash and no emoji. Synthetic fixtures only.
5. Tests first, each shown RED before its code. Pure helpers (the rows' order and texts, the choice of command, the script's text, the sweep) are tested where they hold on Linux, Windows and macOS; a condition on a system goes on the assertion that needs the capability (see `tasks/lessons.md`, 2026-12-22). What needs AppKit goes in the macOS-only app tests.
6. Signed-in state is never written by the menu: the menu only opens a window. Every write is the command's.

## 5. Tests the change owes

1. The top-level order in both modes with the new item in its place (the literal list).
2. The rows: the account's naming with "Show names only" on and off; each kind of time (days and hours, hours and minutes, minutes, passed, dead with a time, dead without, none known); an API key and an account with a placeholder address left out; the empty submenu.
3. The order and the divider: each of the three groups, ties by number, the divider only between two non-empty groups.
4. The colours of the right column for a due row and another, and one shared right edge (the stop is one value for all rows of a submenu and is wide enough for the widest account and the widest time).
5. The command: default; helper set and usable; each way a helper is not usable (relative, missing, a folder, not executable) with its one warning; the signed-out live account with a helper set; an account that left the roster.
6. The script's exact text for a re-login (the line that names the account, the command quoted, the pause after success and after failure, the status line), and that the dashboard's script text is byte for byte what it was.
7. The sweep with both prefixes and with a stranger's name.
8. The notification after a failure to open, once, on the next tick, with its own title; none after success.
9. The setting: default empty; survives a save through the app and through the command line path; a value of the wrong type falls back to empty.
10. The spoken text of a row of each kind.
11. The ground under 3.3 item 3, pinned where the tool's own sign-in tests are: with the live login blanked and the live config still naming the account, `login_account` for that account writes the saved login AND the live login. (Read in the source on 2026-12-23: `_store_sign_in` takes the account for the live one by the config's name, and the live rewrite follows. If the test shows otherwise, item 3 is open again: stop and report.)
12. A picture for a look before any install: the guarded capture script draws the submenu's rows from the same row builder the menu uses (light and dark; a roster with a due account, three others, one dead, one with no time), since a real submenu cannot be drawn without the running app.

13. The state at the click (3.3 item 3), with a helper set: the menu's snapshot shows the live account signed in and the store shows its live login blanked: the tool's own command runs. The reverse (the snapshot shows it signed out, the store shows it signed in again, or another account in use): the helper runs. A read that fails: the tool's own command.
14. The sweep leaves the three malformed names of 3.4 item 5 alone, for both prefixes, with the process gone.
15. A row whose title cannot be set keeps its plain title and its spoken text, and the rows after it and the rest of the menu are built.
16. Two failed starts before one tick: two notifications in order, then none.
17. A slot whose number is not digits has no row, and no command is built for such a number. A stored name with a tab and a line break gives a one-line account text.
18. The warning: two different unusable values give two warnings, each naming its value and its reason; a repeat of either gives none; a file that is not executable and a link that leads nowhere each give theirs.
19. A paused account keeps its row. The due limit to the second (one second under, exactly on, one second over). No account in use, and an API key in use: no account is taken for the signed-out live one. The greyed row of an empty submenu cannot be clicked. The capture script fails when the picture cannot be written, and the picture holds the rows' text (it differs from the same panel without it).
20. The reconcile rule of 3.6: a healthy reading, then a read with a dead state and no reading of its own, shows the dead state (both dead states); the case with an older time of its own still shows the newer reading; the mirror case stays as it was.

## 6. Review

Tier C: it starts a sign-in and it runs a program named by a setting. Round 1 and the last round read the whole change. Stop rule: four quiet rounds in a row; small findings of a confirm round are fixed and confirmed again while their count falls. The pull request is a draft from the first push, so the workflow's result on all three systems is read before each round.

## 7. Install on the owner's Mac (needs the owner's word, after he has seen the pictures)

1. Install the build from the fork's `main` checkout with pipx (`--force`; the record is a new one since 2026-12-22).
2. Stop the menu bar job. Write `relogin_helper` into `menubar_settings.json` (the owner's renew helper, by its absolute path), keeping every other key. Start the job. The order matters: the old build would drop the key at its next save, and the running app writes its own copy over a hand edit.
3. The version string stays 1.7.0, so plain `cswap menubar` does not see a new build: the job is stopped and started by its launchd label.
4. Proof: the item is in its place; the submenu shows four accounts with their times and one divider after the due one; a click on an account that is not the live one opens a Terminal window that runs the helper for that number (the owner's own sign-in in the browser completes it); the rotation job's ticks stay at exit 0 or 2; one installed copy.

## 8. Out of scope

1. A notification with a button some days before a deadline. The installed notification library can carry a button, but through an interface the system has retired; whether macOS 27 still shows it needs a live test of its own.
2. A click target on the panel's note. The whole panel is one target (it switches accounts).
3. Any change to the owner's helper. Its case of the live account with a blank login is covered by 3.3 item 3.
4. A remedy text for the "no credentials" state in the row's tooltip (upstream's table of notes has none).
5. Preventing two re-logins at once from the menu (3.3 item 5).

## 9. Found in review and left, with the reason

1. A slot exchange in the moment between the click's check and the command's start (3.3 item 4). The command carries the slot number alone, and the tool's command checks who signed in before it writes.
2. Upstream's search for an account's slot (`_find_account_slot`, in upstream since before 1.7.0, ten callers) compares the organisation as it is stored. A record with a null organisation is taken as "no organisation" by the click's check (the fork's own rule, shared with the rename) and is then not found by that search, so the sign-in of such an account ends with "the account moved". The tool's migration writes an empty text, never null, and the owner's roster holds no such record (its shape was read on 2026-12-23: four records, each with a value). An item for upstream; not changed here.
