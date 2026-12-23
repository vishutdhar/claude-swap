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

One row for each account that can be signed in again. Two kinds cannot, and `cswap login` refuses both: an API key, and an account that was added from a token and has only a placeholder address. Those are left out. So is a slot whose number is not in the form the tool writes, plain digits with no leading zero (a roster edited by hand): the command names an account by its number, a word in that place would be read as a name, and `02` is another text than the `2` the tool writes and the rows are ordered by. With no such account the submenu holds one greyed row, "No account to sign in", as the sibling submenus do for an empty roster.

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
4. **One divider** separates the rows that are due (dead, passed, or within `oauth.LOGIN_DUE_WITHIN_S`) from the rest, and only when both groups have a row. A row is due by the rule that gives its panel a re-login note or a dead login's note (for a blanked login the panel's words are "no credentials" and the row's are `needed`). The panels and the submenu each read the clock as their part of the menu is built, some milliseconds apart (section 9 item 6).
5. **Colour: the system's own.** The account in the menu's text colour. The time of a due row in the same colour, the time of any other row in the secondary colour. No red: red stays the panel's sign for a dead login.
6. A row is a plain menu item with the system's highlight and no custom view. The right column is made with the text of the item itself (an attributed title with a right-aligned stop), not with a picture. When that title cannot be made, or cannot be set on a row, the row keeps its plain title (the account, two spaces, the time). When setting the title back to the plain one fails as well, the row is made again as a new plain item. Every row is given its spoken text on every path; a row whose spoken text the system refuses keeps the system's own reading of its title. A failure in one row never stops the rows after it or the rest of the menu from being built.
7. **Spoken text:** the account as above, then "re-login in <time>", "re-login needed", or nothing: the panel's own words.

The times are as old as the last rebuild of the menu, as every submenu's content is; no rebuild happens while the menu is open.

### 3.3 A click

A click on a row starts that account's re-login in a new Terminal window.

1. **The command.** By default the tool's own: `<this install's cswap> login N`, found the way the dashboard's command is found (the launching console script, absolute; never a name left to PATH).
2. **An own helper.** The setting `relogin_helper` (new, section 3.5) may name a program that renews one account when called as `<program> N`. When it is set and usable, a click runs it in place of the tool's command, with one exception:
3. **The live account when it is signed out** (the account in use, with no credentials in the live login) always gets the tool's own command. Only that command writes the live login, so only it brings a signed-out session back; a helper that renews saved logins cannot. The helper runs only when a read at the click answers "no": the account is not the signed-out live one. When the read answers "yes", cannot tell, or fails, the click runs the tool's own command: it is right for every account. With no helper set there is nothing to choose, and the live login is not read.

   The read is made from the store at the click, on the worker thread, as the roster is (item 4): the drawn menu can be a refresh behind, and a login is blanked exactly when a sign-in ends. It asks what `cswap login N` itself asks, which takes the account in use from the name in the live config. For slot N, in this order:

   1. The slot's roster record has no organisation field: cannot tell. Only the tool's migration can compare such a record, and the migration writes.
   2. The live config is there and cannot be read or parsed: the read fails, for every account. (A config whose presence cannot be established counts as absent: section 9 item 7.)
   3. The live config names no account, or an account that the tool's own search for a slot (`_find_account_slot`, by address and organisation) does not find in this slot: no. The live login is not read.
   4. The live config names the slot's address and organisation, the config and the slot both carry an account id, and the two differ: cannot tell. Whether the sign-in then writes the live login depends on the id the sign-in returns. The live login is not read.
   5. Otherwise the live config names the slot, and the live login decides. Cannot tell when the tool's reader of the live login reports that the keychain did not answer, also when a login file stood in for it (the file can be behind the keychain). One failure that reader does not report: after a clean read that found no login it looks for a managed API key, and a failed lookup is taken as "no key". That can only turn a "no" into a "yes" or a "cannot tell", and both run the tool's own command. Yes when the login holds no access token: that is the snapshot's own rule for "no credentials", and a login with a refresh token alone counts as that. No when it holds an access token, and for an API key.

   The menu's views take the account in use from the login itself first. This read goes by the name on purpose, because a blank login says nothing of whose it is: a slot whose stored login is the same blank text (a wiped backup, a state the store supports), or whose ids a blank login still carries, is not the live account for that reason. The read writes nothing to the store, the keychain or the configuration, and asks nothing of the network. It takes no lock (section 9 item 8). What the tool's own readers log when they fail (a config that cannot be parsed, a keychain that does not answer) they log here too; any other failure of the read is recorded at the debug level with its class alone, since a message could quote what was read, and raises no warning: the tool's own command then runs, and nothing is wrong with the click.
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
5. Its file name has its own prefix, and the sweep of stale scripts knows both prefixes. The sweep takes a name of exactly the launcher's form and no other: the prefix, a process number as the launcher writes it (plain digits with no leading zero), a dot, a middle part that is not empty and holds no dot, and `.command`. Names of any other form are left alone (`<prefix>4242.command`, `<prefix>4242..command`, `<prefix>4242.my.notes.command`, `<prefix>04242.x.command`).

A failure to open the window becomes a notification on the next tick, titled "Could not open the re-login", as the dashboard's failure does under its own title. Each failed start is told once, in the order the starts failed for each kind of window: two re-logins that both fail before one tick give two notifications in that order. A tick tells the dashboard's failures first and the re-login's after them. A failure in the moment before the app quits is in the log and is not told: the quit waits for no launcher (section 9 item 9).

### 3.5 The setting

`MenuBarSettings.relogin_helper`: text, empty by default. An absolute path to a program.

- It is usable when it is an absolute path to an existing regular file that the user may execute. Checked at each click, not once at the start.
- Set but not usable: a click that would run it runs the tool's own command, and the log gets one warning that names the value and the reason (not at every click: once per value and reason; another value, or another reason for the same value, warns again). A click that never runs the helper (3.3 item 3) does not check it and warns of nothing.
- A value of the wrong type in the file is read as empty by the settings loader, with no warning of its own, as for every other field.
- It survives every save of the settings, as the fork's other fields do.
- It is written by hand in `menubar_settings.json`, as the two external rotation fields are; the README says how, in the same place.
- No command line option, no item in the Settings submenu.

Nothing in the repository names the owner's helper. On the owner's install the setting names it (section 7).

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
14. The sweep leaves the malformed names of 3.4 item 5 alone, for both prefixes, with the process gone.
15. A row whose title cannot be set keeps its plain title and its spoken text, and the rows after it and the rest of the menu are built.
16. Two failed starts before one tick: two notifications in order, then none.
17. A slot whose number is not digits has no row, and no command is built for such a number. A stored name with a tab and a line break gives a one-line account text.
18. The warning: two different unusable values give two warnings, each naming its value and its reason; a repeat of either gives none; a file that is not executable and a link that leads nowhere each give theirs.
19. A paused account keeps its row. The due limit to the second (one second under, exactly on, one second over). No account in use, and an API key in use: no account is taken for the signed-out live one. The greyed row of an empty submenu cannot be clicked. The capture script fails when the picture cannot be written, and the picture holds the rows' text (it differs from the same panel without it).
20. No test: the rule this item pinned is out of this change (section 9 item 3).
21. The live account is judged by the slot the live config names (3.3 item 3): the config names account 1, the live login is blank, account 1 has another saved login and account 2 alone holds a stored login of the same blank text. Account 1 is the signed-out live account and account 2 is not; with a helper set, a click on 1 runs the tool's own command.
22. A row whose title cannot be set and cannot be set back (3.2 item 6): the row is made again as a plain item with its plain title, its spoken text and its click, and the rows after it and the rest of the menu are built.
23. A slot whose number has a leading zero (`02`) has no row, and no command is built for it.
24. The click asks about the slot that was clicked: with account 1 the signed-out live account and a helper set, a click on healthy account 2 runs the helper for 2; with account 2 the signed-out live account, a click on 2 runs the tool's own command and a click on 1 runs the helper. A fixture whose test says the row shows a time gives its login that time.
25. For an answer of "signed out" or "cannot tell" the helper is not checked at all (3.5): the check is not called, and that is more than its result going unused.
26. After a refused number the launcher is free at once: a later valid click starts its window, and the message of the refusal comes exactly once over two ticks.
27. The picture differs when only the times are taken out of the rows, so the right column is proven drawn.
28. The read of 3.3 item 3 has three answers, and each state of its list is pinned to its exact answer: "no" runs the helper and "cannot tell" does not, so a test never takes the two as one. The state of step 4 (two account ids that differ) is cannot tell, and a sign-in that returns no account id then writes the live login.
29. Two slots with one address and one account id in two organisations, a blank live login, and a live config that names the second organisation: only the second slot is the signed-out live account.
30. For an account the live config does not name, and for the state of step 4, the live login is not read: a reader that fails the test when it is called.
31. A live login with a refresh token and no access token, for the account the live config names: yes.
32. The refused number (item 26) with the launcher's worker run after the start has returned, as it runs in the app: no message before the first tick, the message on the first tick, none on the second.
33. A row whose spoken text is refused keeps its whole title, the account and the time, on each path: with its columns, with its plain title, and made again.
34. The times the app tests expect are counted from one fixed clock, so a slow run cannot move them.
35. The sweep leaves alone a name whose process number has a leading zero, for both prefixes, with the process gone.
36. The slot stores no account id and the live config carries one, with the address and organisation of the slot and a blank live login: yes, and a sign-in that returns the id the live config carries, or none, then writes the live login.
37. The order of the read's steps: a live config that names an account with no slot answers no, with no read of the live login; a record with no organisation field together with a live config that cannot be parsed answers cannot tell, because the record is judged first.
38. With accounts in the menu and a snapshot older than the rebuild, the moment the menu hands to the row builder is the rebuild's and not the snapshot's.
39. On each path of item 33 the refusal of the spoken text is shown to have happened, before the title is checked.
40. For a record with no organisation field the live config is not read at all: a reader that fails the test when it is called for that slot.
41. In the test of item 38 the accounts carry a reading time that is clearly old, and the moment handed to the row builder is still the rebuild's.
42. The test of item 38, whose refresh succeeds and logs a line for each account, writes to no file outside its own temporary folder: the log is kept out of every file from before the app opens (section 9 item 5 says what stays).
43. The slot stores no account id, the live config carries one, and the sign-in returns none: yes before it, and the live login is written.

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
5. Preventing two re-logins at once from the menu (3.3 item 6).

## 9. Found in review and left, with the reason

1. A slot exchange in the moment between the click's check and the command's start (3.3 item 4). The command carries the slot number alone, and the tool's command checks who signed in before it writes.
2. Upstream's search for an account's slot (`_find_account_slot`, in upstream since before 1.7.0 and called all through `switcher.py` and `transfer.py`) compares the organisation as it is stored. A record with a null organisation is taken as "no organisation" by the click's check (the fork's own rule, shared with the rename) and is then not found by that search, so the sign-in of such an account ends with "the account moved". The tool's migration writes an empty text, never null, and the owner's roster holds no such record (its shape was read on 2026-12-23: four records, each with a value). An item for upstream; not changed here.
3. The snapshot the menu and the dashboard keep is reconciled with the one before it: a read that has no reading of its own keeps showing the usage reading that was already there, its state included (except a dead state that the new read no longer reports, which is never kept). That step can keep an older healthy reading over a read that says the login is dead ("re-login needed" or "no credentials") when that read has no reading of its own: the account's stored reading is gone, or the usage store could not be read at that moment. Until the next read with a reading, the panel then shows the older bars in place of the dead state, and the account's Re-login row goes by its sign-in time alone: a time while that is still ahead, nothing when none is known, and `needed` as before when it has passed. The row is still there and its click works. In normal use the stored reading keeps its time when a login dies (`usage_store.with_sentinel`), so the fault needs that second event. The click does not depend on it: every input of its decision is read at the click (3.3). A first fix inside this change let a late pass of the dashboard, which runs two refresh lanes that may overlap, put the dead state over a newer healthy reading, so it was taken out again. A right fix orders the refresh passes by their start inside the snapshot source; it changes a rule the dashboard shares and is a change of its own.
4. A roster with one address and organisation in two slots. The tool does not write one in normal use: a sign-in for an account that has a slot goes to that slot. Two `cswap add` commands for one new account that overlap can leave one, since the add makes its check and its write with no lock across both, and so can an edit by hand. The tool's own search takes the first of the two, so the read at the click answers "no" for the second and a click on it runs a helper that is set, where step 4 of 3.3 item 3 read by its words alone would say cannot tell. `cswap login` for the second slot refuses ("removed or moved"), so no command brings that slot's live login back and no login is written to the wrong slot. The read keeps the tool's own search: it is the search the sign-in itself uses.
5. In the tests, a test that builds a real switcher leaves that switcher's log file on the logger the whole tool shares, and a test that runs later on the same worker writes its log lines into that earlier test's temporary folder. The app fixture of `tests/test_menubar_app.py` logs one warning while the app opens, so every test of that file that opens the app does this, the older ones and this change's alike, and a test that makes the app warn of more (an unusable helper) writes those lines there as well. Nothing reaches the real store. The test whose refresh succeeds keeps its log out of every file (section 5 item 42). A cure for the whole suite puts the shared logger's handlers back after every test; that changes the ground under every test and is a change of its own.
6. One rebuild of the menu reads the clock more than once: for the labels, for the panels and for the submenu, some milliseconds apart. An account whose sign-in is within that moment of a step (the seven days, a full hour or minute, the end) can read one step apart between its panel and its row until the next rebuild. One clock for the whole drawing means handing a moment into the panels' builders, which are outside this change; it is a change of its own.
7. The tool's reader of a config asks first whether the file is there, and a lookup that fails (an error of the disk) reads as "not there", for the read at the click as for every caller of that reader. The read then answers "no", as step 2 of 3.3 item 3 has it for a config that counts as absent; a config that is there and cannot be read makes the read fail. It needs a failing disk.
8. The read at the click takes no lock. A switch writes the target's login and then the live config; a click in the moment between the two sees the old name with the new login and answers "no". When the switch completes, that was right for the state after it. When the switch fails at its second write and rolls back, the click has run a helper for the account that is still the signed-out live one, and the next click reads the true state. A lock would make the read write and would hold a click behind a switch.
9. A failed start in the moment before the app quits is in the log and is not told. The quit waits for renames and pauses, which write, and for no launcher; the dashboard's failed start has been lost the same way since that item shipped.
