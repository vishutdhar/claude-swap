# Menu bar app (macOS): how it runs

Reference for `cswap menubar`. Installing it and everyday use are in the [README](../README.md#menu-bar-macos).

## Lifecycle

`cswap menubar` hands the menu bar to launchd and returns: it keeps running after you close the terminal, comes back at login and is restarted if it crashes. Running the command again only tells you it is already up. *Quit* in the menu stops it until the next login. *Settings → Start at login* turns the login start off, after which `cswap menubar` runs it for the current session only. `cswap menubar --uninstall-service` removes it altogether, and `cswap menubar --foreground` runs it attached to the terminal instead, for debugging.

```bash
cswap menubar --service-status      # running? pid? starts at login? auto-switch on?
cswap menubar --install-service     # register the login start again and restart it now
cswap menubar --uninstall-service   # stop it and remove the LaunchAgent
cswap menubar --foreground          # run attached to this terminal, for debugging
```

## Auto-switch

Enable *Settings → Auto-switch accounts* to run the same engine as [`cswap auto`](../README.md#automatic-switching) in the background; it shares the `autoswitch.*` settings, so the menu bar and CLI stay in sync. Off until you turn it on: `cswap menubar --auto-switch` turns it on from the terminal (`--no-auto-switch` off), and both that command and `--service-status` say which it is. The menu's first row says whether auto-switch is running, off, or stopped (click it to restart) and when usage was last refreshed; the title carries a ⚠ while a stopped engine waits for that click.

Open Claude Code sessions can pause after a switch until you answer Claude Code's account prompt; [Running alongside Claude Code](auto-switch.md#running-alongside-claude-code) has the setting that lets them carry on.

## Re-login account

The submenu has a row for each account that `cswap login` can renew. On the right it shows the time the sign-in still lasts where that is known, and `needed` when the sign-in is over or the login is dead, with or without a known time. It shows nothing only when no time is known and the login is not dead. The most urgent comes first, and a divider separates the accounts that are due (the login is dead, or the sign-in is over or ends within seven days) from the rest. The times are counted when the menu is built, after a refresh or a changed setting; they do not run on while it is open. An API key and an account added from a token without an address of its own have no sign-in and are left out. So is a slot whose number is not one the tool writes, such as `02` in an account list edited by hand.

A click opens a Terminal window that runs `cswap login N` for that account. The window waits for Return at the end, after success too. With a program of your own set (below), a click runs that program in the background and opens no Terminal window. If another account has taken the slot since the menu was drawn, or none is there, nothing starts and a notification says so. Before it starts your program in the background, the menu reads how long the account's sign-in still lasts and looks at the slot once more with that read: when it finds another account there, or none, nothing starts either, and the notification is the same.

`relogin_helper` in `menubar_settings.json` can name a program of your own that renews an account when called as `<program> N`. It must be the absolute path of a file you may execute; a click then runs it in place of `cswap login N`. Three cases keep `cswap login N` in its Terminal window, each checked at the click and not taken from the drawn menu: a path that is not usable (the log says why); the account in use while its live login is signed out, because only `cswap login` writes the live login as well as the saved one; and an account for which that cannot be told at that moment (its live login cannot be read, for example), because it could be the signed-out one. The account in use is the one the live config names, as it is for `cswap login`: `.claude.json`, or the older `.config.json` where that one is still in use. Write the setting while the menu bar is not running: a running one keeps its settings in memory and saves them over the file at the next change.

The program runs with no terminal: there is nothing to read on its input, and its output is thrown away. It must do its work through the browser. It has the menu bar's environment and working directory, and a session of its own, so it goes on when the menu bar quits.

A running menu bar app does one background sign-in at a time. While it runs, the account's row says `signing in…`, every account's row is greyed, and *Stop signing in* at the bottom of the submenu ends it: the program gets the terminate signal, so that it can end its work in order, and 20 seconds later, if it still runs, it is killed together with its process group. A sign-in that takes longer than 30 minutes is ended the same way.

A notification says how it ended. The menu does not go by the program's exit status: it reads from the store whether the account's sign-in now lasts longer than before. For the account in use it reads the live login, as the time in its row does. When the sign-in did not finish, the next click on that account runs the program in a Terminal window, where it can ask for a code and its messages can be read; once that window has opened, the click after it runs in the background again, and until one has, each click tries the window. A click also opens that window when the read of how long the sign-in still lasts fails (the Keychain does not answer, for example), because the menu could not tell afterwards how it ended. A login that can be read and carries no such time is no failure: the program runs in the background, and the account is signed in again when its login has a time afterwards that is still ahead.

## Notifications

The menu bar posts its notifications through macOS's own script runner, `/usr/bin/osascript`. A banner therefore carries that runner's icon, and a click on it opens Script Editor. When the runner cannot post, the older way is used: the menu bar posts the notification itself.

## The wrapper app

`cswap menubar` runs from a small wrapper app, `/Applications/claude-swap Menubar.app`, that it builds (and refreshes after upgrades) on every start. The wrapper gives it the bundle identifier `com.claude-swap.menubar`, which menu bar managers (Dimble, Ice, Bartender, SaneBar) need to list, hide and order the icon. If `/Applications` is not writable the bundle lands in the data directory with a one-line warning; there, the first time a manager hides anything the icon goes down with it. Set `CLAUDE_SWAP_NO_BUNDLE=1` to run in the plain interpreter instead.

## Files

The plist lives at `~/Library/LaunchAgents/com.cswap.menubar.plist` while Start at login is on and in the data directory while it is off; logs go to `~/Library/Logs/com.cswap.menubar.{log,err}`.

## Upgrades

`cswap upgrade` restarts a running menu bar when the build changed; after an upgrade made some other way, the next `cswap menubar` notices the old build and restarts it.

## Environment

The service follows the `CLAUDE_CONFIG_DIR`, `CLAUDE_SECURESTORAGE_CONFIG_DIR` and `XDG_DATA_HOME` of the shell that set it up, and `--install-service` from a shell in another profile says what moved.

## Login Items & Extensions

If you switched it off under System Settings → General → Login Items & Extensions → Allow in the Background, `cswap menubar` still starts it when you ask, but says that macOS will not start it at login until you turn that back on.
