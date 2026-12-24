# Specification: an account's re-login runs in the background

Written 2026-12-24. Branch `feat/menubar-relogin-background`, on top of `fix/menubar-notices-show` (the notices that show; `tasks/spec-notices-that-show.md`).

The owner's words, after his first click on "Re-login account" had opened a Terminal window in which his helper renewed an account with no typing: "but the terminal should not really open (the terminal stuff should happen in the background) i think, don't you agree?", and then "build it".

## 1. Goal

A click on an account's row signs it in again with no Terminal window: the helper runs in the background, the browser window of the sign-in opens, and a notice says how it ended. The Terminal window stays for the cases that need typing, and as the way back when a background sign-in does not finish.

Nothing else changes: the rows and their order, the tool's own command and its Terminal window, the dashboard, and what the tool does when nobody clicks.

## 2. What is there today (read in the source at a76c054; notes with file and line are outside the repository)

1. A click on a row checks the roster, chooses the program (`relogin_command`: the helper named by `relogin_helper` when it is usable and the read at the click answers "no"; else the tool's own `cswap login N`) and opens a Terminal window through the launcher (specification `tasks/spec-relogin-from-menu.md`, 3.3 and 3.4).
2. The launcher has one flag for a start that is in flight. It is made for a start that takes a moment, not for a run that takes minutes.
3. The tool's own command prints a link and takes a pasted code: it needs a terminal.
4. A helper may need none. The owner's does not: it opens the browser itself, the sign-in ends through the browser's own answer, and its input is used only for a code the page may show in place of that answer. It refuses a second run of itself, for any account, but only after it has waited for locks of its own, which can take minutes. Its longest good run is about 23 minutes. It ends cleanly on the terminate signal within about 10 seconds; a kill leaves work of its own half done.
5. A helper's exit status does not say enough: a helper can end with 0 and have saved nothing, and can be interrupted after its sign-in already stands. Its output can name an account's address and holds the link of the sign-in.
6. The time a sign-in has left comes from the account's stored login. The app keeps stored logins of accounts that are not in use in a cache of its own for up to a minute, so a login another program wrote shows late unless that cache is dropped.
7. The app's background work comes back to the main thread through the sync tick. The menu is not rebuilt while it is open. Quitting waits for renames and pauses and for nothing else; what is left in the app's process group ends with it.

## 3. Behaviour

### 3.1 Where a click runs

After the roster check of the earlier specification (its 3.3 item 4), for the clicked account, in this order:

1. A background sign-in is running, for any account: the click is dropped, with no notice. The rows are greyed while one runs (3.5), so this is for a click that was already on its way.
2. The program is the tool's own command (chosen exactly as before this change: no helper is set, the helper is not usable, or the read at the click does not answer "no"): a Terminal window, as before this change.
3. The program is the helper, and the account's last background sign-in did not finish (3.7): the helper in a Terminal window, as before this change. The mark of 3.7 is taken off when the window's start succeeded.
4. The program is the helper, and "before" is read (3.2 item 3). The read is of the clicked account, and it can end in two ways that start nothing in the background:
   - it finds another account under the number, or none: nothing is started at all, and the click is told as the roster check tells it, with that check's words. No mark is set or taken off.
   - it fails: the helper in a Terminal window, as before this change, and no mark is set or taken off. What the app could not judge afterwards it does not run out of sight.
5. Otherwise: the helper in the background (3.2).

### 3.2 A background sign-in

1. The helper is started as `<helper> N`, on a worker thread, with:
   - no terminal, and nothing on its standard input (the null device);
   - its output and its errors thrown away (the null device). They can name an account and hold the sign-in's link, so the app keeps, logs and shows none of it;
   - a session of its own, so that it is no part of the app's process group and does not end with the app;
   - the app's own environment and working directory. A working directory that is gone refuses the start, as it does for the Terminal window.
2. One runs at a time, for the whole app. The helper is one program for every account, and a second one would be refused by it minutes later.
3. Right before the start the worker reads when the account's sign-in ends (the time the rows count from), from the store and past the app's own cache. That is the "before" of 3.4. One look at the roster gives both who holds the number and the login that is read: the read is of the account of the click (its number, address and organisation), and a number that holds another account by then is told apart from a read that fails (3.1 step 4). A login that carries no such time is read and has none: "before" is then not known. A read that fails (the keychain does not answer, the store cannot be read) is another thing: nothing is started in the background (3.1 step 4). A login can be stored in two places (a file, and the keychain); when a place that was asked fails, the read fails, also when the other place answered: the one that failed may hold the newer login. (For a stored login the file is asked first and wins, so the keychain is asked only when the file has nothing; for the login in use it is the keychain.) And when the login in use cannot be read for certain, the read fails for EVERY account, not only for the one in use: which account is in use is then not known, and a time read from the wrong place could not be compared with the one read at the end. One case is apart: where the tool is set up to take the account in use from the live config alone (`CLAUDE_SECURESTORAGE_CONFIG_DIR`), it does so here as everywhere, no live login is read for that question, and only the read of the account the config names can fail on the live login.
4. The run has a limit of 30 minutes. A sign-in in a browser takes a minute; a helper may first wait for locks of its own.
5. The worker waits for the helper itself to end (3.3 item 4 is the one exception). It reads nothing from it.
6. The run object alone says which account is being signed in, from the start of a run until its end was taken on the tick. The app keeps no second copy of that, so the row "Stop signing in" is never shown for a run that cannot be stopped yet.

### 3.3 Ending one early

The person can end a running sign-in with the row "Stop signing in" (3.5). The limit of 3.2 ends it the same way:

1. the terminate signal goes to the helper, so that it can end its own work in its own order;
2. the worker waits up to 20 seconds for it to end;
3. if it has not ended, the kill signal goes to the helper's process group, and the worker waits up to 20 seconds once more;
4. a helper that is still there after that is given up: the run ends as 3.4 says, and its line in the log has no status. Rows that say "signing in" for the life of the app would be worse.

A helper that has already ended by itself when the stop or the limit comes is not signalled, and its run ended by itself: the notice gives no reason. An error of the wait itself, other than its time running out, counts as "not ended yet": the next step follows, unless the helper's status is known by then; a helper that was waited for gets no further signal. A run that fails in a way nobody foresaw, once its helper was started, ends that helper as a stop does (items 1 to 4) before it is judged, so no helper is left unwatched while the next run can start; its notice gives no reason. The helper is ended first and the line about the failure is written after, so a log that cannot be written keeps nobody from ending the helper. That is one rule for the whole run: what has to be done comes first and the line about it after. A run whose worker could not be started gets its end before its line; the lines about a signal that could not be sent are written when the steps are over; and the steps are tried once, also when one of those lines cannot be written. An error of a signal call, whatever it is, does not end the wait. Two are no news and are passed over with no line: the system's answer that there is no such process, and on macOS its refusal for a group whose leader has ended and alone is left; both say, of a helper that runs as the app's own user, that it has already ended. (A helper that took another user's rights would get the same refusal while it lives; that is outside what a helper is here, and gets no line either.) Any other gets one warning in the log, by rule 10 of section 4.

A second "Stop signing in" while the first is at work does nothing.

### 3.4 How it ended

When the helper has ended (by itself, by 3.3, because it or its worker could not be started, or because its run failed in a way nobody foresaw), this is decided, in this order, from ONE look at the store, which gives who holds the number and, when that is the account of the click, when its sign-in ends ("after"):

1. The account is no longer in the roster under the number, address and organisation of the click: **the account moved**.
2. The store, read past the app's own cache, says when the account's sign-in ends ("after"), "after" is still ahead, and "before" was not known or "after" is later than "before": **signed in again**. This holds whatever the helper's exit status was, and also after 3.3: a sign-in the person had just approved stands.
3. Otherwise: **did not finish**, with one reason: it was stopped by the person; it ran out of time; the helper could not be started; or none of these.

The helper's exit status is written to the log at the info level, with the account's number and with nothing of the helper's output. It decides nothing.

### 3.5 The submenu while one runs

Idle, as before this change:

    1  Mon               needed
    ───────────────────────────
    2  Wed              19d 16h
    4  Fri              21d 11h
    3  Thu              27d 22h

While Mon's sign-in runs:

    1  Mon          signing in…        every account row is greyed
    ───────────────────────────
    2  Wed              19d 16h
    4  Fri              21d 11h
    3  Thu              27d 22h
    ───────────────────────────
    Stop signing in                    the one row that can be clicked

1. The account that is being signed in keeps the place it had when it was clicked: its index among the rows, counted from the top (the last place when fewer rows are left). That holds when its helper has saved the new login before it ended and a refresh has read it, when its old login runs out while the sign-in runs, and when another account's row changes its own place. It is due or not as it was at the click. This holds while the account holds the slot of the click: the helper was started for that number. An account that left the slot while its sign-in runs is shown as any other row, greyed like all of them, and no row says `signing in…`; the row "Stop signing in" stays. The account rows have one divider at the most, as when no sign-in runs: before the first row that is not due and follows one that is. A row that became due while the sign-in ran and stands below that divider gets no second one.
2. Its right column reads `signing in…` in place of its time, with the system's own ellipsis character, as "Open dashboard…" has it. It stands on the right edge all the times share. The stop that makes that edge is counted for the widest right text, as it is today.
3. Every account row is greyed while one runs, and none can be clicked: one state for all the rows, in the system's own colour for a menu item that is off, the account and the right column alike.
4. One row is added at the bottom, after a divider of its own: `Stop signing in`. It starts at the rows' left edge, has no right column and is a plain menu item. After it was clicked it is greyed until the sign-in has ended.
5. Spoken text: the running row says "<account>, signing in"; the other rows keep theirs.
6. The submenu is drawn with the menu, and the menu is rebuilt on the sync tick, which comes once a second, and never while it is open. So the state shows at the first rebuild after the click's start was made, and goes at the first rebuild after the tick that took the end of the sign-in: that tick looks for a rebuild before it takes the end, so the rows change one tick later. A menu that is opened inside those seconds still shows the rows of before. The row "Stop signing in" ends the run it was drawn for and no other: a click on one that was drawn for a run which is over by then does nothing.

### 3.6 What the person is told

One notice when the sign-in has ended, through `notify` (the notices that show), on the sync tick. The account is named as the rows name it at that tick: it is found in the snapshot by its address and organisation: in the slot of the click while it is still there (it is then named as the row of that slot names it at that tick, so with a name it was given since the click), else in the one other slot that holds it by then; and named with `account_identity` and "Show names only" as it is set, on one line, with each run of spaces as one space: the name stands in a sentence here. An account that the snapshot holds in no slot at that tick, or in more than one slot of which none is the click's, is named by the number of the click alone, and no address stands in the notice: `Account <N> is signed in again`, `The sign-in of account <N> did not finish`.

1. **Signed in again**: subtitle `<account> is signed in again`; message `The sign-in lasts <time>. You can close its browser window.` The time is `oauth.format_countdown` of "after", the rows' own form.
2. **Did not finish**: subtitle `The sign-in of <account> did not finish`; message, by the reason of 3.4: `It was stopped.`, `It took longer than 30 minutes.`, `The helper could not be started.` or nothing, each followed by `Click the account again to do it in a Terminal window.`
3. **The account moved**: subtitle `The sign-in of account <N> did not finish`; message `The account was removed or moved while it ran.`

No notice when the sign-in starts: the browser window that opens is the sign.

### 3.7 After it ended

1. **Signed in again**: the app drops its cache of stored logins and asks for a refresh at once, so the panel and the rows show the new time. A mark the account had (item 2) is taken off.
2. **Did not finish**: the account is marked. Its next click, when the program is the helper, opens the Terminal window (3.1 step 3), where the helper can take a pasted code and shows its own words. The mark lives in the app's memory and is gone when the app starts again.
3. **The account moved**: nothing is marked.
4. The rows can be clicked again at the first rebuild after the tick that told the result.
5. The mark of items 1 and 2 is set or taken off BEFORE the next run can start: a click that was already on its way either is dropped because the run is still held, or finds the mark.

### 3.8 Quitting, and starting again

1. Quitting does not wait for a running sign-in and does not end it. The helper has a session of its own and goes on; the store has its result, and no notice tells it.
2. An app that starts while a helper of an earlier app still runs does not know of it. A click then starts the helper again, and a helper that refuses a second run of itself makes that sign-in end as "did not finish".

### 3.9 The helper, as the documents say it

`relogin_helper` names a program that renews one account when called as `<program> N`. The menu runs it with no terminal: nothing to read on its input, and its output thrown away. It must do its work through the browser. When a sign-in does not finish that way, the next click on that account opens the helper in a Terminal window. The menu does not go by the helper's exit status: it reads from the store whether the account's sign-in now lasts longer.

## 4. Rules for the change

1. The Terminal path is unchanged: the launcher, its script for either job, the sweep. The dashboard's script and the re-login's script are byte for byte what they are.
2. Nothing of a helper's output is kept, logged or shown.
3. No notice and no log line of this change holds an address beyond what `account_identity` gives under "Show names only"; a log line names an account by its number.
4. The menu writes no login and signs nobody in. Every write is the helper's.
5. Nothing the tool does without a click changes: no new timer, no new read, no notice without a click. The worker of a run and the tick that tells its result are the click's own.
6. Each decision of this change is an ordered list with exact answers (3.1, 3.4), and its tests pin each answer exactly (`tasks/lessons.md`, 2026-12-23).
7. A fix outside this change's own code is a change of its own (`tasks/lessons.md`, 2026-12-23).
8. Text the fork writes carries no em dash and no emoji. Synthetic fixtures only.
9. Tests first, each shown RED before its code. Pure parts (where a click runs, how a run ended, the rows, the texts of the notices) are tested where they hold on Linux, Windows and macOS. What needs a child process is tested where the system can give a process a session of its own and a terminate signal, with the condition on the assertion that needs it. What needs AppKit goes in the macOS-only app tests.
10. A log line of the Re-login item says how something failed by the module's own rule for a log and never with an error's own words: an error is named through `_failure_name` (the name of its class only when a trusted module really holds that class under that name), and a status is printed only when it is exactly a whole number; the number of an error that could not start a helper is added only when its text is short (at most 20 characters), whatever the interpreter's own limit for writing a number out is. A class built at run time can carry any text as its name, and an error's words can quote what was read. Such a line is written after the handling of the error has ended, because a log handler that cannot write prints the error that is being handled at that moment. One line is not changed: a click that fails to start is told with the tool's own error's words by the Terminal launcher, in its warning and in its notice, as the dashboard's is; the launcher is shared, rule 1 keeps it as it is, and those words are for the person to read (a path, a place in a file).
11. Symmetry is the measure of the submenu: one left edge, one right edge of the right column, equal row heights. The picture of each state is looked at, light and dark, before it is shown.

## 5. Tests the change owes

1. Where a click runs (3.1): each of its steps, in order; a "before" that cannot be read sends the helper to the Terminal window, starts nothing in the background and changes no mark; a click while one runs is dropped with no notice; the tool's own command opens the Terminal window with a mark or without one; the mark sends the helper to the Terminal window once and is taken off when the start succeeded, and stays when the start failed.
2. The start (3.2): the helper's arguments; nothing on its input; its output and errors on the null device; a session of its own; the app's environment; a working directory that is gone refuses the start with no process started.
3. One at a time: a second start while one runs starts no process.
4. "Before" and "after" are read past the app's cache: with a cached login that is older than the stored one, the stored one is what is compared.
5. Ending early (3.3): the terminate signal goes to the helper alone; a helper that ends on it within the wait gets no kill; one that does not gets the kill on its group after the wait; a second stop does nothing.
6. The limit ends a run the same way, and gives its own reason.
7. How it ended (3.4), each row exactly: the account moved; "after" later than "before"; "after" later than "before" and already past; "before" unknown and "after" known; "after" equal to "before"; "after" unknown; and each of those with exit status 0, with another status, after a stop and after the limit. A helper that could not be started.
8. The exit status is logged with the account's number; nothing of the output is. Rule 10 of section 4 for every log line of the Re-login item: an error of a class built at run time and named after a secret leaves nothing of that name in any log record; a status that is not exactly a whole number is not printed; an error whose class cannot be named stops nothing.
9. The rows (3.5): the running row keeps its place and reads `signing in…`; every account row is off; the row "Stop signing in" is there only while one runs, after a divider of its own, and is off after its click; the spoken texts; one right edge with the longer right text.
10. The notices (3.6): the exact subtitle and message of each outcome and each reason; the account named with "Show names only" on and off; one notice for one run; none at the start.
11. After it ended (3.7): the cache is dropped and a refresh is asked for after "signed in again", and not after the others; the mark is set, used once and taken off as 3.1 and 3.7 say.
12. Quit while one runs: the app does not wait, and the helper is not signalled.
13. The Terminal path: the script of either job is byte for byte what it was; the launcher's tests pass unchanged.
14. A picture for a look before any install: the guarded capture script draws the submenu while one runs, light and dark, from the same row builder the menu uses.
15. One look (3.1 step 4, 3.2 item 3, 3.4): a number that holds another account when "before" is read starts nothing and tells the click as the roster check does; one that holds another account when "after" is read is "the account moved", whatever that other account's login says; a place of the login that fails makes the read fail, also when the other place answered.
16. The name in a notice (3.6): an account that changed its slot since the click is named by its name as the snapshot has it, with "Show names only" on and off; one the snapshot does not hold is named by its number, and no notice of any outcome holds its address then. An account that stands in the click's slot and in another one as well is named as the row of the click's slot names it at that tick, whichever of the two the snapshot lists first.
17. The run object says which account is being signed in from its start until its end was taken; a stop that comes as soon as the running state can be seen ends the run.
18. A helper that ended by itself when the stop or the limit came is not signalled and has no reason; an error of a signal call does not end the wait; a helper that is still there after both waits is given up, with no status in the log; a worker that could not be started ends through the ordered decision of 3.4.
19. The running row keeps its index when its old login runs out while it runs, and when another row changes its place.
20. The worker thread that the run object makes by default cannot keep the app's process alive.
21. The tests' own machinery for real processes, as one rule (written again after round 2: two rounds in a row found a way for a FAILED test to leave something behind). A real run has three kinds of process: a stand-in helper that the test's process starts; a child that a stand-in helper starts; and, in the test of quitting, a stand-in app that the test starts and whose helper has a session of its own on purpose.
    - THE PROMISE. After a test, whether it passed or failed at any point of its body: no process of the three kinds is alive; every process that the test's own process started has been waited for; no thread of the test is alive. A test that would break the promise fails with a message that says which part. One order is kept on purpose: when a thread of the test is still alive after its long bound, teardown fails there and looks at no process, because that thread may still be the one that waits for it; the stand-ins then end through the stop file and their own short life.
    - NO SIGNAL BY A NUMBER FROM THE TEST. A helper is ended by its run object, on the thread that alone waits for it; what is left after that thread is over is ended through its `Popen` (kill, then wait). The test's own thread sends no signal to a process or a group by its number. And no test code, on any thread, sends one by a number that it KEPT from an earlier moment: a stand-in for the signal function passes the signal on at once, as the code under test asked for it, or does not send it at all. What has to be ended later is ended through the stop file, or through its `Popen`, which looks first.
    - EVERY STAND-IN CAN BE TOLD TO END THROUGH THE TEST'S OWN FOLDER. Each stand-in program (helper, child, the app's helper) ends by itself when a stop file appears in the test's folder, and has a short life of its own besides. Teardown writes that file first. So a process the test cannot reach by its `Popen` (a helper's child, a helper in a session of its own) ends too, and no number is needed. Two stand-ins do not look for the file, on purpose: the ones that exist to show that a signal is what ends a helper. Each is a helper that the test's run object or `Popen` reaches, and has its short life.
    - A STAND-IN SETS WHAT IT DOES ON THE TERMINATE SIGNAL BEFORE IT STARTS A CHILD, so a stop that comes at any moment leaves no child that nobody ends.
    - "ENDED" IS ASKED OF A LOCK, never of a signal to a number: each stand-in holds a lock on a file of the test's folder for as long as it lives. One that the test itself starts takes its lock as its first step, and the test's `Popen` covers it until then; one that another stand-in starts is given a lock that was taken before its start, so it is never there without one. Teardown waits, with a long bound, until every such lock is free. (One test asks its OWN child, not yet waited for, with signal 0, as its premise: that number is still the child's.)
    - EVERY PATH WAITS. A `finally` that ends a process waits for it as well.
    - THE MACHINERY'S OWN TESTS: a test body that fails right after the start (before the helper has set what it does on the signal, held there by a gate of the test's own and not by a sleep), one that fails while a child lives, and one that fails in the test of quitting, each leave nothing; a test that expects a failure names the failure it expects; a test of an ordering holds whatever the scheduler does (gates, no sleeps). A test can end in two ways, and the machinery's own tests take both: an error raised through the machinery, and, as under the test runner, a body that failed and then a plain return into the teardown. On the second way a run that the test left is told as well ("the test left a run going"), after it was ended: one that is still going on, and one that has ended but whose end the test did not take; the test runner shows that beside the test's own failure. The order at a thread that is still alive is shown with a thread that already has a helper (a stand-in for the process that notes every call on it and the thread that made it), and with the proof that the test's thread called nothing on it meanwhile. A test of the machinery that cannot be made safe and plain by these rules is taken out: the promise is pinned by the plain cases, and a test that needs machinery of its own is a risk and no proof.
    - A BOUND IN A TEST. Whatever must come is waited for with the long bound: a note, the end of a run, the end of a process after a kill, its status. A short bound stands only where the test wants a wait of the code under test to run out (the wait after the terminate signal for a helper that ignores it), and nothing that must come is asked inside it. Whether something did NOT happen (no signal was sent, no stop was asked for) is asked of a state that says so, never of a short sleep. And no assertion depends on a short bound NOT running out: teardown gives a run the long bound to end its helper, so a SIGNAL goes out through the `Popen` of a helper from the test's thread only when the long bounds ran out, when the test started that process itself, or when the test made its run give the helper up on purpose (the test of a helper that is given up, with its own short bound). Teardown calls kill and wait on every process it recorded, once every thread of the test is over; a `Popen` whose process was already waited for sends nothing.
    - ALSO: the stand-in helper starts from an interpreter whose path holds a space, with a test of that in the suite; output and errors on the null device are checked on every system.
22. A run that fails in a way nobody foresaw, once its helper was started, ends that helper as a stop does before it is judged, and no second run starts while that helper is being ended; an error of the wait that is not its time running out is followed by the next step (3.3).
23. The row "Stop signing in" ends the run it was drawn for and no other: one drawn for a run that is over does nothing to the run that came after it (3.5 item 6).
24. The mark is set or taken off before the next run can start: a click that comes between the end of a run and its mark is dropped, or finds the mark (3.7 item 5).
25. With the login in use not readable for certain, the read of ANY account fails, so its click opens the Terminal window and nothing runs out of sight (3.2 item 3).

## 6. Review

Tier C: it starts a sign-in and runs a program named by a setting. Round 1 and the last round read the whole change. Stop rule: four quiet rounds in a row. The pull request is a draft from the first push.

## 7. Install on the owner's Mac (needs the owner's word, after he has seen the pictures)

1. As the last install: stop the menu bar job, install the build from the fork's `main` checkout between two ticks of the rotation job, start the job. `relogin_helper` is already set.
2. Proof: a click on an account opens the browser window of the sign-in and no Terminal window; the submenu shows the running state; after the owner's sign-in a banner says "signed in again" and the row shows the new time; "Stop signing in" ends a run and the next click on that account opens the Terminal window; the rotation job's ticks stay at exit 0 or 2; one installed copy.

## 8. Out of scope

1. A box in the app to paste a code.
2. A button on a notice, or a click on one.
3. Closing the browser window of the sign-in.
4. Holding back a switch of accounts while a sign-in runs (as with the Terminal window today).
5. Telling the result of a sign-in that ended after the app was quit.
6. A background run of the tool's own command.

## 9. Limits known at the start

1. When the page of the sign-in shows a code, the background sign-in cannot take it. The helper then waits out its own time unless the person chooses "Stop signing in"; the next click opens the Terminal window, which can take the code.
2. The state of a run shows when the menu is next opened; a menu that is open when a run starts or ends keeps what it showed.
3. A helper that is killed (3.3 step 3) can leave its own work half done; a helper that ends on the terminate signal does not.
4. A switch of the account in use while a sign-in runs is the helper's to deal with, as it is in the Terminal window.
5. The store's own reader (older code, with many callers, the views' refresh among them) writes a warning with the error's own words when a login cannot be read, and such words can hold a file's path with the account's address in it. A click's read can write that line as every refresh can. The same log holds each account's address in the store's own lines at the info level. Changing the reader's lines is a change of its own (rule 7).
6. The helper is called with the account's number, and it looks at the roster itself. An exchange of two accounts' numbers after the look of 3.2 item 3 and before the helper's own look signs in the account that holds the number by then, as in the Terminal window (the earlier specification's limit).
7. A helper that the kill signal did not end within the second wait is given up (3.3 item 4): it may still run, and the next click starts the helper again.
8. The one look reads the roster and then the login, and takes no lock of the store, so that it can run beside a refresh. A stored login is filed by its number and address. Two accounts of ONE address (two organisations) whose numbers are exchanged between those two reads of one look give the other's time. No such exchange happens without a person's command at that instant.
9. The look at the end follows the same rules as the look at the start (3.2 item 3). When the keychain does not answer at that moment (after one failed call the tool takes its reads as not certain for about a minute), a sign-in that worked is told as "did not finish" and the account is marked: the row shows the new time once the views' own cache of stored logins has run out (up to about a minute; that cache is dropped at once only after "signed in again") and the keychain answers again, and the next click opens the Terminal window. The other way round, a sign-in told as done that is not, never comes of it.
10. Who is in use is decided by the tool's older rule (`_active_slot`). With the live config and the live login naming different accounts, a login that carries no account id, and a stored login that cannot be read, that rule can name the wrong account, and one look then takes that account's time. Older code; a change of its own.
