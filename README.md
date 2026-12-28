# claude-rotate

Run [Claude Code](https://docs.claude.com/en/docs/claude-code) on several Claude accounts and move
the running session to the next account when the current one hits its usage limit.

Claude Code signs in to one account at a time and stops with
`You've hit your weekly limit · resets Oct 6 at 2am (Asia/Seoul)` when that account's quota is
used up. There is no built-in way to switch accounts from the command line, let alone to carry
the conversation over. `claude-rotate` is a single-file Python wrapper that:

- keeps each extra account in its own `CLAUDE_CONFIG_DIR` while sharing settings, `CLAUDE.md`,
  skills, plugins, memory and session transcripts with your main login;
- starts `claude` on the first account that is not limited;
- notices usage limits through main/subagent error hooks, transcript errors, or the stopped
  terminal banner (including the banner that has no corresponding API error),
  records when that account resets, and relaunches `claude --resume <session>` on the next free
  account with a short "continue where you left off" prompt;
- does the same for `claude -p` (print mode) runs after they exit;
- shows each account's 5-hour, 7-day and per-model (Fable) usage as bars in
  `claude-rotate account list`.

Works on macOS and Linux with Python 3.9+ and Claude Code 2.1.x. Only use accounts you are
entitled to use under Anthropic's terms.

## Quick start

Five steps, about two minutes. Assumes `claude` is installed and signed in to your main account.

1. **Install the wrapper.**

   ```sh
   mkdir -p ~/.local/bin
   curl -fsSLo ~/.local/bin/claude-rotate \
     https://raw.githubusercontent.com/OpenGraphLabs/claude-rotate/main/claude-rotate
   chmod +x ~/.local/bin/claude-rotate
   claude-rotate account list       # should print your main login as "default"
   ```

   If the last command says `command not found`, add `export PATH="$HOME/.local/bin:$PATH"` to
   your shell rc file and open a new terminal.

2. **Add a second account.** Pick any short name; it only labels the account locally.

   ```sh
   claude-rotate account add personal
   ```

   This creates `~/.claude-accounts/accounts/personal` and runs `claude auth login` for it. Your
   browser opens the claude.ai login page. Sign in as the *second* account. If the browser is
   already signed in to the first one, copy the login link into a private window instead.

3. **Check both accounts are listed.**

   ```sh
   claude-rotate account list
   ```

   ```
   default          you@company.com                      available
   personal         you@gmail.com                        available
   ```

4. **Make `claude` use the wrapper.** Add to `~/.zshrc` or `~/.bashrc` and open a new terminal:

   ```sh
   alias claude=claude-rotate
   ```

5. **Work as usual.** Run `claude` in any project. The first line of output names the account in
   use. When that account hits its limit, the session is stopped and resumed on the next one:

   ```
   [claude-rotate] account default (you@company.com)
   ...
   [claude-rotate] default hit its usage limit (free again around 10-06 02:00)
   [claude-rotate] resuming session 1f3c6d2a-... on personal
   [claude-rotate] account personal (you@gmail.com)
   ```

   Claude continues the turn it was in the middle of. Nothing else changes: same project, same
   settings, same memory, same transcript.

`account list` marks a slot `same login as NAME` when two slots are signed in to one account, which
happens when the browser was still signed in to the first one. Such a slot adds no quota; run
`claude-rotate account login SLOT` again and open the link in a private window.

A slot is only a config directory: `/login` or `/logout` inside any session signs in again the slot
that session runs on. claude-rotate keeps the account each slot should hold (set by `account add`
and `account login`) and warns at every launch and in `account list` when a slot holds another one:

```
[claude-rotate] warning: default is signed in to you@gmail.com, not you@company.com. A /login or
/logout inside a session changes the slot it runs on; run `claude-rotate account login default` to
sign default in to the account it should hold.
```

Limits and usage belong to the account, not the slot. Each launch is stamped with the slot's
account (`CLAUDE_ROTATE_LOGIN`); a session that outlives its slot's sign-in keeps its credentials, so
what it reports is filed under the slot that now holds its account, or dropped. What was recorded
for a slot's previous account no longer counts for it.

### Day to day

- **Which account am I on?** The `[claude-rotate] account ...` line at the top of every session,
  or `claude-rotate account list` from another terminal.
- **How much of each account is used?** `claude-rotate account list`; see
  [Usage bars](#usage-bars).
- **An account is marked limited but I know it has reset.** `claude-rotate account reset NAME`
  clears the record. The wrapper only trusts the reset time printed in the limit message; when
  it cannot parse one it waits `cooldown_minutes` (default 60) before trying that account again.
- **Add a third account.** `claude-rotate account add NAME`. Accounts rotate in the order added;
  edit `order` in `~/.claude-accounts/config.json` to change it.
- **Sign in again** (token expired, switched email): `claude-rotate account login NAME`.
- **Run plain `claude` without rotation.** `command claude ...` bypasses the alias.
- **Resume a session that was moved.** `claude --resume <id>` works on every account because
  transcripts are shared. The wrapper starts it on whichever account is free, without Claude
  Code's "This session belongs to another account" question (see
  [Session owners](#session-owners)).
- **A session came back under a new id.** Claude Code offered only "Copy to ... and continue" when
  it moved, so the wrapper took the copy; the original keeps the old id on the account it came
  from. `owner_dialog_answered` in `events.jsonl` names the choice.
- **`claude auth`, `claude mcp`, `claude doctor`, ...** Subcommands are not sessions; the wrapper
  runs them on your main login exactly as typed. Add MCP servers there and every account gets
  them. To run one against another account: `CLAUDE_CONFIG_DIR=~/.claude-accounts/accounts/NAME
  command claude auth status`.
- **Remove an account.** Sign it out first if you want the keychain entry gone
  (`CLAUDE_CONFIG_DIR=~/.claude-accounts/accounts/NAME command claude auth logout`), then delete
  `~/.claude-accounts/accounts/NAME` and remove it from `order` in `config.json`.

## Usage bars

`claude-rotate account list` draws each account's 5-hour and 7-day usage, and a bar for each model
with an allowance of its own:

```
[claude-rotate] asking Claude Code for the usage of default, personal
default          you@company.com                      available · fable limited until 12-22 02:00
                 5h     ░░░░░░░░░░░░░░░░░░░░    0%
                 7d     █████████████░░░░░░░   64%  resets 12-22 02:00 · read 12-20 21:42
                 fable  ████████████████████  100%  resets 12-22 02:00 · read 12-20 21:42
personal         you@gmail.com                        available
                 5h     ███████░░░░░░░░░░░░░   35%  resets 12-20 23:00 · read 12-20 22:31
                 7d     ███░░░░░░░░░░░░░░░░░   14%  resets 12-25 10:00 · read 12-20 22:31
                 fable  ██░░░░░░░░░░░░░░░░░░   10%  resets 12-25 10:00 · read 12-20 21:42
```

The numbers come from two places:

- **Claude Code's `/usage` answer.** It is the only source of the per-model numbers (a weekly
  Fable allowance is a share of the 7-day one, so Fable can be used up at 50 % of the week).
  Claude Code saves the answer in each slot's `.claude.json`. When a slot's saved answer is older
  than ten minutes, `account list` has Claude Code fetch it again with
  `claude -p /usage --no-session-persistence ...`, all slots at once (about 15 s). `/usage` is a
  local command: no model call, no quota spent, no session left behind. `account list --cached`
  skips this. The saved answer is undocumented Claude Code state (seen in 2.1.353); if a release
  stops saving it, the bars fall back to the status line's numbers.
- **The status line.** Claude Code hands the 5-hour and 7-day numbers (`rate_limits.five_hour` /
  `seven_day`) to the [statusLine](https://code.claude.com/docs/en/statusline) command as the
  conversation goes on, so that command has to pass them on. The wrapper does not set `statusLine`
  itself, because `--settings` would replace yours.

  - **No status line yet.** In `~/.claude/settings.json`:

    ```json
    "statusLine": {"type": "command", "command": "claude-rotate account statusline"}
    ```

    The status line then reads `5h 35% · 7d 14%`.

  - **Your own status line script.** Give it the same payload and ignore the output:

    ```sh
    payload=$(cat)
    printf '%s' "$payload" | claude-rotate account statusline >/dev/null 2>&1
    # ... the rest of your script reads "$payload"
    ```

The `/usage` answer also updates the recorded limits, so the wrapper starts new sessions on an
account where the model is free without hitting the limit first: a model or window at 100 % is
limited until it resets, and an answer with room left ends a limit recorded before it.

**Every recorded limit is checked.** When a limit is recorded after an account's last `/usage`
answer, the hook that recorded it, or the next status line of any session, has Claude Code fetch a
new answer for that account in a detached process (about 15 s, once per account every ten minutes).
A limit the answer disproves is dropped. That covers a session reporting a limit for a login its
slot no longer holds, whichever way it got there: a session started before the slot signed in
again, one launched by an older wrapper, or a background session. `CLAUDE_ROTATE_CHECK_LIMITS=0`
turns the check off; each check is logged as `limits_checked` in `events.jsonl`.

**A limit that ends early is found when it matters.** A limit can end before the time it was
recorded with: a reset is granted, the plan changes. Only `/usage` shows that. So where a recorded
limit is about to cost something, the wrapper first has Claude Code fetch `/usage` again for the
limited accounts whose answer is older than ten minutes, waits for the answer, and decides on what
it says:

- at a launch, when no account is free, or none has the model free that a resumed session wants
  back (up to 30 s; the terminal says `asking Claude Code for the usage of ...`);
- at a limit a hook reports, when no other account is free, or the session would have to go to a
  fallback model (up to 20 s inside the hook, 30 s after a `claude -p` run). A subagent's limit
  that is only recorded does not wait, and neither does the terminal banner, whose signal comes
  from the wrapper's own terminal loop.

The asking is the same detached check as above, so an account is asked at most once in ten
minutes and any number of sessions wait for one answer. The wait is for the answer, which Claude
Code saves a second or two after it is asked (it then takes up to a minute to exit), and it ends
at once when a check finishes without one. Each wait is logged as `limits_rechecked`.

What the bars mean:

- A status-line reading belongs to the account in `CLAUDE_ROTATE_ACCOUNT`, which the wrapper sets
  for the session. Sessions started with `command claude` are not recorded.
- Only interactive sessions draw a status line. An account nobody has used since shows its last
  reading and when it was taken (`read ...`).
- A window with no reading, or whose reading has reset, shows 0 %. Claude Code passes a window
  only while the API reports one; Claude's usage data gives a 5-hour window that has not started
  as 0 % with no reset time.
- A window the account's recorded limit names ("You've hit your weekly limit", "... 5-hour
  limit", "... session limit") shows 100 % until that limit ends (`limit hit ...`).
- A model with its own limit ("You've hit your Fable limit", "You've reached your Fable limit")
  shows 100 % until that limit ends. The account stays available: the 7-day bar counts every
  model, so it can sit well below 100 % while one model is used up.
- Several sessions on one account each report what they last heard from the API, so the highest
  reading of a window wins until the window resets. A `/usage` answer taken after that reading
  replaces it, also with a lower number: the usage went down, because a reset was granted.
- A session started before its slot signed in to another account keeps reporting the old
  account; its readings are filed under that account (see [Quick start](#quick-start)). As a second
  check, while the slot's `/usage` answer names a running window, a status-line reading of another
  window is dropped. A session with no trusted account stamp (started by an older wrapper, or run
  in the background) may be on any login, so its readings are not recorded at all.
- When Claude Code saves no new `/usage` answer, `account list` says so; if that keeps happening, a
  Claude Code release has changed how it keeps `/usage` and claude-rotate needs updating.
- Bars turn yellow at 70 % and red at 90 % on a terminal; set `NO_COLOR` to turn colour off.

## Command reference

```
claude-rotate [claude args...]                  run claude on the first account that is not limited
claude-rotate account add NAME [--email E] [--no-login]
claude-rotate account login NAME [--email E]    sign in (again) on an existing account
claude-rotate account list [--cached]           accounts, limits and usage bars (--cached: no /usage)
claude-rotate account reset [NAME]              forget recorded limits
claude-rotate account statusline                statusLine command: record and print session usage
claude-rotate account help
```

Every `claude` flag passes through (`-p`, `--model`, `--resume`, `--dangerously-skip-permissions`,
...). The wrapper finds the real binary as the first `claude` on `PATH` that is not itself, so the
alias does not loop; set `CLAUDE_ROTATE_CLAUDE_BIN` to use a specific binary. If you quit an
interactive session yourself after the limit message, the wrapper does not relaunch; it just
remembers the limit for next time.

## How it works

**Accounts.** `default` is your normal login with no `CLAUDE_CONFIG_DIR`. Every other account is
a directory `~/.claude-accounts/accounts/<name>` used as `CLAUDE_CONFIG_DIR`. Only the
account-private entries live there (`.claude.json` with the sign-in reference, backups, caches,
telemetry); everything else is a symlink into `~/.claude`, so sessions, memory, settings and
skills are one set. Links are made at launch and again from the status line, so an entry that
first appears in `~/.claude` while a session runs is linked within seconds. If a session got there
first and wrote its own copy, that copy is merged into the one in `~/.claude`: where both hold a
file that differs, the newer one stays and the older goes to
`~/.claude-accounts/merged/<account>/<time>/`. Claude Code stores the OAuth token in the OS
keychain under a name derived from the config dir, so each directory gets its own login. On every
launch the wrapper copies
MCP servers and per-project trust from the main login into the account's `.claude.json`, so a
resumed session does not stop at the trust dialog.

<a id="session-owners"></a>**Session owners.** Claude Code (2.1.341 and later) writes the login
that started a session into its transcript (`session-owner`) and can stop a resume by another
login at "This session belongs to another account" (Exit / Change login / Copy to ... and
continue, sometimes also "Continue, and don't ask again for ..."). It does not ask every time,
and the conditions are not documented. Two things keep a moved session going:

- Before every launch the wrapper writes, into the slot's `.claude.json`, what Claude Code itself
  saves for "Continue, and don't ask again": `approvedAccountMoves["login:<account>:<org>>login:
  <account>:<org>"]` for every other slot's login, and those logins in `knownAccounts`, so the
  dialog can name the owner. The main login's `~/.claude.json` gets them too.
- If the dialog comes up anyway, the PTY proxy answers it: "Continue, and don't ask again ..."
  when offered (same session), otherwise "Copy to <this login> and continue" (a copy with a new
  id; the original stays as it was). Keys are sent only while the dialog sits idle on screen, and
  Enter only after the menu has moved its marker in answer to an arrow key, so a transcript that
  merely shows the dialog is never answered. When that fails, the dialog is left to you and
  `owner_dialog_left` is logged.

A `claude -p` resume cannot show the dialog. Where Claude Code would ask, it stops instead and
names the ways on: choosing "Continue, and don't ask again" once (the saved answer above),
`--allow-account-switch` (same session) or `--fork-session` (a copy). The wrapper adds neither
flag.

**Detection.** Three hooks are passed with `--settings` (your own `--settings` is merged, your
`settings.json` is untouched). `SessionStart` records the parent session id and transcript path.
`StopFailure` with matcher `rate_limit`, or a `SubagentStop` whose transcript ends in a rate-limit
error, saves the error before asking the wrapper to stop Claude when another account is free.
Saved hook evidence is sufficient to rotate even when the main transcript has no error.
After exit, the last transcript message remains a secondary source of evidence for print runs
whose hooks did not finish. The reset time is parsed from the message; when absent,
`cooldown_minutes` (default 60) applies.

Interactive sessions with a TTY on both stdin and stdout run through a PTY. The wrapper forwards
input, output and terminal resizing and watches for this stopped banner:

```text
⚠ Usage limit reached · limit resets 3:50pm · clau.de/wrap-up
```

This handles Claude's UI-only limit notice without requiring an API error. Detection requires
the warning icon, exact stopped wording, reset field and help link together. UTF-8, color codes,
OSC hyperlinks and fragmented writes are handled. Ordinary mentions of usage limits, the
`wrapping up` banner and the banner offering continued use with credits do not trigger a switch.
A match is acted on once Claude has been idle for 2 s (or after 30 s), and is ignored when a
message in the session transcript contains the banner text, i.e. when Claude, a tool or you
printed it rather than Claude's own UI.
The terminal is restored on exit and suspension. Piped/print runs retain the direct process path.
Changing Claude's banner wording can require updating this detector; it is not a general screen
reader. A parent session id from `SessionStart` is required before stopping an interactive run.

Model-specific errors (such as a Fable limit) mark only that model as limited, with
`model_cooldown_hours` (default 24) when no reset time is given. New sessions prefer accounts
without a recorded model limit. A subsequent successful model response clears an older model
limit. Terminal banners without a model name are treated as account-wide limits.

A session that hits a model limit keeps its model and moves to the next account where that model
is free. Only when the model is used up on every account does a fallback listed in
`model_fallbacks` (default `{"fable": "claude-opus-5-5"}`) apply: the session is resumed with
`--model <fallback>` and `model_switch_prompt`, replacing any `--model` you passed, on the same
account, or on the next account where the fallback is free when it is limited here too. A model
with no fallback then stays where it is. An account move after an account-wide limit (for example
a weekly limit) follows the same order, using the session's own model from its latest reply:
first an account where that model is free, then the fallback. A move that keeps the model replaces
a `--model` that names another family, such as one left by an earlier fallback. A subagent's limit
on a model that has a fallback is recorded but does not restart the parent, whose own model is a
separate choice.

A session that fell back does not stay on the fallback. The wrapper notes the model it was moved
off in `fallbacks.json` and puts the session back on it as soon as an account has that model free
again, at either of two moments:

- when you launch it again with `claude-rotate --resume <session id>`: the wrapper starts it on
  an account where the model is free and adds `--model <that model>`;
- when the session next hits a limit: it moves to an account where its own model is free before
  any account where only the fallback is.

A session that keeps running without a limit stays on the fallback until one of the two happens;
the wrapper does not interrupt a working session. `--continue` and a bare `--resume` do not name
the session, so only the second moment applies to them. A subagent's limit never sends its parent
back. The note is dropped when the session answers on any model other than the fallback (its own
again, or your `/model`), when you launch it with `--model`, and after 30 days.

**Relaunch.** The original arguments are kept except anything that chooses a conversation
(`-c`, `--resume`, `--session-id`, `--worktree`, positional prompt, ...), then
`--resume <session> -- <continue_prompt>` is appended.
A session Claude Code runs in the background (`claude --bg`, or sent there from the terminal) is
not the wrapper's: Claude Code marks it `CLAUDE_CODE_SESSION_KIND=bg` and starts it from the
account's background daemon, whose environment, claude-rotate's run id included, is that of
whichever session started the daemon. Its hooks therefore record the limits it hits (checked
against `/usage` like any other) and never stop a wrapper or change which session a wrapper
resumes. A limited background session waits, as it would without claude-rotate; attach to it with
`claude attach <id>`, or resume it in a new wrapper. If the session a wrapper resumes is still
running in the background, the wrapper stops it first (`claude agents --json`, then
`claude stop <id>`), since Claude Code refuses to resume a running session.
The resumed session is the parent, not the subagent that hit a limit. Interrupted background
work may need to be restarted by that parent; rotation does not preserve live child processes.
Every account launch gets a different run id so a late hook cannot stop the new account's run.
If no alternative is free, the limit is still recorded and Claude is left running. Such a session
is not watched: it moves the next time its hooks report the limit (when you send a message, or
Claude Code retries) and an account is free by then. The terminal banner is read once per launch.

Files:

```
~/.claude-accounts/
  config.json     order, cooldown_minutes, model_cooldown_hours, model_fallbacks,
                  continue_prompt, model_switch_prompt
  state.json      per-account limited_until + the limit message, the login they belong to and
                  the last /usage answer applied
  usage.json      per-account 5h/7d usage readings from the status line and their login
  logins.json     the account each slot should hold (account add / login), checked at launch
  fallbacks.json  per-session: the model a session was moved off when it fell back
  accounts/<n>/   CLAUDE_CONFIG_DIR of each extra account
  runs/           per-launch session and limit evidence while a wrapper is running
  events.jsonl    session start, limit source, selection, resume/skip, model-return, merge and
                  limit-check diagnostics
  verify/         when each account's limits were last sent to /usage for a check
  merged/         the older side of each file that differed when an account's copy was merged
  hook-errors.log hook exceptions, if any
```

Environment variables: `CLAUDE_ROTATE_HOME` (default `~/.claude-accounts`),
`CLAUDE_ROTATE_SHARED_DIR` (default `~/.claude`), `CLAUDE_ROTATE_CLAUDE_BIN`,
`CLAUDE_ROTATE_CHECK_LIMITS` (`0`: do not check recorded limits against `/usage`).

## Limits

- `claude --bare` skips `--settings` hooks, so an interactive session started that way is not
  moved while it runs; print-mode runs are still moved after they exit.
- Rotation is per wrapper process. Several sessions running at once each move on their own; the
  recorded limit in `state.json` is shared so later launches start on a free account.
- Ctrl-C, Ctrl-\ and Ctrl-Z go to `claude`; the wrapper survives them.
- An external SIGTERM/SIGHUP is forwarded and never causes an automatic relaunch.
- Detection diagnostics do not contain prompts or captured terminal output. The PTY detector
  keeps only a bounded in-memory text tail; it does not save a terminal recording.
- Not tested on Windows (uses `fcntl` and POSIX signals).
- Skipping the session-owner question depends on undocumented Claude Code keys
  (`approvedAccountMoves`, `knownAccounts`, seen in 2.1.358) and on the dialog's wording and menu
  drawing; a change there brings the question back until claude-rotate is updated.
- Per-model usage and the limit check depend on undocumented Claude Code behaviour:
  `claude -p /usage` answering without a model call and saving `cachedUsageUtilization` in
  `.claude.json` (seen in 2.1.353). `account list` reports when no new answer was saved; until one
  is, recorded limits stand until they end, as they did before the check.
- Claude Code may also pick up a slot's new sign-in inside a running session. If it does, the
  launch stamp names the old account; the `/usage` window check drops those readings, and the limit
  check drops a limit filed under the wrong account.

## Development

```sh
python3 -m unittest discover -s tests -v
```

The tests run the wrapper against `tests/mock_claude.py` in temporary directories and never touch
`~/.claude` or `~/.claude-accounts`.

## License

MIT
