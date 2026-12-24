# Specification: the menu bar's notices show on macOS 27

Written 2026-12-24. Branch `fix/menubar-notices-show`, from `main` a76c054.

The owner asked for an account's re-login to run in the background and to be told its result ("the terminal should not really open (the terminal stuff should happen in the background)", then "build it"). A result that is told needs a notice that shows. On the owner's Mac none shows. This change comes first and is small; the background re-login is a change of its own after it.

## 1. Goal

Every notice the menu bar app posts is seen on macOS 27.

## 2. What is there today (measured on the owner's Mac, macOS 27.3, on 2026-12-24; pictures are outside the repository)

1. The app posts its notices with `rumps.notification`, at ten places in `src/claude_swap/menubar.py`, each with the title `claude-swap`, a subtitle and a message. Two of the ten are the fork's (a start that failed, of the dashboard or of a re-login; a rename that was not saved); eight are upstream's.
2. The library posts through the system's older notification interface, which the system's own headers mark as deprecated since macOS 11.
3. A notice posted that way from the Python the install runs on shows no banner, and the system's notification settings do not list that Python at all. So none of the ten notices is seen. A start that fails, for one, says nothing.
4. The same three texts posted through the system's script runner (`/usr/bin/osascript`, the statement `display notification`) show as a banner at once. The call took 0.15 seconds. The runner took the script on its standard input with nothing in its arguments, and a double quote and a backslash in the texts came through as they were. The runner reads its standard input as UTF-8, with a locale in its environment and with none, as a launchd job has: a long dash, an accented letter, a CJK character and an emoji each came back as their own code point.

## 3. Behaviour

### 3.1 One function

`notify(title, subtitle, message)` in the menu bar module posts one notice. All ten places call it, with the three texts they pass today. Nothing else about a notice changes: when it is posted, its words, and the order of two notices.

### 3.2 How a notice is posted, in this order

1. **Through the system's script runner.** The program is `/usr/bin/osascript`, named by one constant of the module. Its arguments hold nothing of the notice: the script goes to its standard input. The arguments of a running program can be read by other programs on the same Mac, and a notice can name an account. The script is one statement: `display notification <message> with title <title> subtitle <subtitle>`, each text as a string of the script's language (3.3). The call has a limit of 10 seconds. When the runner ends with status 0 the notice is posted, and nothing more is done.
2. **Through the library, as before**, when step 1 did not post: the constant names no runner, the runner is not there, it could not be started, it ran out of time, it ended with another status, or its result carries no status. Only a plain whole number is a status: anything else a result carries in its place (a text, a truth value) counts as none and is not written to the log. One line at the debug level says which; it holds none of the three texts. An error is named in it by the module's own rule for a log (`_class_name`): the name of its class only when a trusted module really holds that class under that name, and a neutral word for any other, since a class built at run time can carry any text as its name.
3. **Not at all**, when the library raises as well: one more line at the debug level, with the error named by the same rule. That line is written after the handling of the library's error has ended: a log handler that cannot write prints the error that is being handled at that moment, and the library's error can quote the notice. `notify` never raises into its caller, and a debug line that cannot be written stops neither step 2 nor the caller. It posts a notice once, with one exception that is meant: a runner that ran out of time may have posted before it hung, and step 2 is still taken, because a notice told twice is better than one not told.

### 3.3 A text as a string of the script

One pure function makes the string: a backslash becomes two, a double quote gets a backslash before it, the result stands in double quotes. A line break, a tab or another control character, or a run of them, becomes one space first (the rule the Re-login rows have for a name), so the statement stays one line and one statement whatever a text holds (an error's words, a name edited by hand). Every other character stands as it is, and the script is sent as UTF-8. A character that has no UTF-8 form (half of a surrogate pair) becomes a question mark, so that the notice is not lost.

### 3.4 Where it runs

On the thread of the caller, and it waits for the runner. Notices are few, the call is short (0.15 seconds measured), and a notice posted while its caller goes on could come after the next one. The runner is started the way the tool starts its other programs (`spawn.run`).

### 3.5 Tests never post a real notice

The suite turns the runner off for the app's tests (the constant names none), so every notice of a test takes step 2 and reaches the stand-in the tests already put in place of the library's function. The tests of the route itself give `notify` a stand-in runner.

## 4. Rules for the change

1. No words of a notice change, and no notice is added or taken away.
2. The dashboard, the menu and what the app does without a notice stay as they are.
3. `notify` puts a text of a notice into no argument of a program and into no line of a log. (Older warnings beside some of the notices log the same words; they are not this change's.)
4. Text the fork writes carries no em dash and no emoji. Synthetic fixtures only.
5. Tests first, each shown RED before its code. The pure parts (the string, the script, the order of the route with a stand-in runner) are tested where they hold on Linux, Windows and macOS.
6. A fix outside this change's own code is a change of its own (`tasks/lessons.md`, 2026-12-23).

## 5. Tests the change owes

1. The string of 3.3: plain text; a double quote; a backslash; a backslash before a quote; a line break, a tab and a control character each become one space, and a run of them becomes one space; characters outside ASCII stand; half of a surrogate pair becomes a question mark; the empty text.
2. The script: one statement, one line, the three texts in their places.
3. The runner's call: its arguments are the program alone; the script is its standard input, as UTF-8; the limit is passed.
4. The order of 3.2, each with a stand-in runner and a stand-in for the library: status 0 posts once and the library is not called; no runner named, a runner that is not there, one that cannot be started, one that runs out of time and one that ends with another status each call the library exactly once with the three texts; the library raising after a failed runner raises nothing.
5. The debug lines of 3.2 hold none of the three texts: also when the error that is named is of a class built at run time whose name is the script (raised by the runner's call, by the read of its status, or by the library), and when the name of the error's class cannot be read at all. `notify` writes exactly one record after a runner that did not post and exactly two when the library fails as well; another module's record beside them is not counted.
6. No place in the package calls the library's function but `notify` (a scan of the source, which also finds the function reached by its name through `getattr`).
7. In the app's tests the runner is off: a notice of the app reaches the tests' stand-in and starts no program.
8. Two notices posted one after the other arrive in that order.
9. A result of the runner whose status cannot be read: the library is called once and nothing is raised.
10. A log handler that raises: the library is still called once after a runner that did not post, and nothing is raised on either debug line.
11. For each way a named runner does not post, the runner was tried exactly once before the library. With no runner named it is not tried at all.
12. A status that is zero as a member of a subclass of the whole number type is no status.
13. A log that cannot be written, after the library raised an error that quotes the notice: nothing of the notice is printed to the error stream.

## 6. Review

Tier C, raised from B because a notice can name an account and the change starts a program. Round 1 and the last round read the whole change. Stop rule: four quiet rounds in a row. The pull request is a draft from the first push.

## 7. Install

With the change that follows it (the background re-login), on the owner's word. Proof for this change: a start that fails (a re-login of an account that was removed, made in a test copy of the roster or by the first real failure) shows a banner.

## 8. Out of scope

1. A button on a notice, and a click on one.
2. The app's own icon on the banner.
3. The wrapper app upstream installs on a Python that is no framework build.
4. Posting on another thread.

## 9. Limits known at the start

1. A banner posted through the script runner carries that runner's icon, and a click on it opens the system's script editor. The owner's rotation job posts its banners the same way.
2. When the system stops showing the runner's notices, step 2 is all that is left, and it shows nothing on macOS 27.3 today.
3. The caller waits for the runner (3.4), so a runner that hangs holds the menu for up to the limit of 10 seconds for each notice, and several notices of one tick add up.
