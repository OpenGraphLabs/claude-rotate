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
- shows each account's 5-hour and 7-day usage as bars in `claude-rotate account list`.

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
`claude-rotate account login SLOT` again and open the link in a private window. Signing a slot in
to a different account clears the limits and usage recorded for the old one.

### Day to day

- **Which account am I on?** The `[claude-rotate] account ...` line at the top of every session,
  or `claude-rotate account list` from another terminal.
- **How much of each account is used?** `claude-rotate account list` draws it once your status
  line feeds the wrapper; see [Usage bars](#usage-bars).
- **An account is marked limited but I know it has reset.** `claude-rotate account reset NAME`
  clears the record. The wrapper only trusts the reset time printed in the limit message; when
  it cannot parse one it waits `cooldown_minutes` (default 60) before trying that account again.
- **Add a third account.** `claude-rotate account add NAME`. Accounts rotate in the order added;
  edit `order` in `~/.claude-accounts/config.json` to change it.
- **Sign in again** (token expired, switched email): `claude-rotate account login NAME`.
- **Run plain `claude` without rotation.** `command claude ...` bypasses the alias.
- **Resume a session that was moved.** `claude --resume <id>` works on every account because
  transcripts are shared. The wrapper starts it on whichever account is free.
- **`claude auth`, `claude mcp`, `claude doctor`, ...** Subcommands are not sessions; the wrapper
  runs them on your main login exactly as typed. Add MCP servers there and every account gets
  them. To run one against another account: `CLAUDE_CONFIG_DIR=~/.claude-accounts/accounts/NAME
  command claude auth status`.
- **Remove an account.** Sign it out first if you want the keychain entry gone
  (`CLAUDE_CONFIG_DIR=~/.claude-accounts/accounts/NAME command claude auth logout`), then delete
  `~/.claude-accounts/accounts/NAME` and remove it from `order` in `config.json`.

## Usage bars

`claude-rotate account list` draws each account's 5-hour and 7-day usage:

```
default          you@company.com                      limited until 11-03 02:00
                 5h  ░░░░░░░░░░░░░░░░░░░░    0%
                 7d  ████████████████████  100%  resets 11-03 02:00 · limit hit 11-02 20:14
personal         you@gmail.com                        available
                 5h  ███████░░░░░░░░░░░░░   35%  resets 11-02 23:00 · read 11-02 22:31
                 7d  ███░░░░░░░░░░░░░░░░░   14%  resets 11-07 10:00 · read 11-02 22:31
team             you@team.com                         available · fable limited until 11-05 02:00
                 5h     ░░░░░░░░░░░░░░░░░░░░    0%
                 7d     ██████████░░░░░░░░░░   51%  resets 11-05 02:00 · read 11-02 22:31
                 fable  ████████████████████  100%  resets 11-05 02:00 · limit hit 11-02 18:58
```

Claude Code hands these numbers (`rate_limits.five_hour` / `seven_day`: percent used and reset
time) only to the [statusLine](https://code.claude.com/docs/en/statusline) command, so
that command has to pass them on. The wrapper does not set `statusLine` itself, because
`--settings` would replace yours.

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

What the bars mean:

- A reading belongs to the account in `CLAUDE_ROTATE_ACCOUNT`, which the wrapper sets for the
  session. Sessions started with `command claude` are not recorded.
- Only interactive sessions draw a status line, and Claude Code redraws it as the conversation
  changes. An account nobody has used since shows its last reading and when it was taken
  (`read ...`).
- A window with no reading, or whose reading has reset, shows 0 %. Claude Code passes a window
  only while the API reports one; Claude's usage data gives a 5-hour window that has not started
  as 0 % with no reset time.
- A window the account's recorded limit names ("You've hit your weekly limit", "... 5-hour
  limit", "... session limit") shows 100 % until that limit ends (`limit hit ...`).
- A model with its own limit ("You've hit your Fable limit", "You've reached your Fable limit")
  gets a full bar under the windows until that limit ends. The account stays available: the 7-day
  bar counts every model, so it can sit well below 100 % while one model is used up.
- Several sessions on one account each report what they last heard from the API, so the highest
  reading of a window wins until the window resets.
- Bars turn yellow at 70 % and red at 90 % on a terminal; set `NO_COLOR` to turn colour off.

## Command reference

```
claude-rotate [claude args...]                  run claude on the first account that is not limited
claude-rotate account add NAME [--email E] [--no-login]
claude-rotate account login NAME [--email E]    sign in (again) on an existing account
claude-rotate account list                      accounts, recorded limits and usage bars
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
skills are one set. Claude Code stores the OAuth token in the OS keychain under a name derived
from the config dir, so each directory gets its own login. On every launch the wrapper copies
MCP servers and per-project trust from the main login into the account's `.claude.json`, so a
resumed session does not stop at the trust dialog.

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
A session moved to the background (`claude --bg`, or sent there from the terminal) keeps the
wrapper's hooks, so its limit stops the wrapper's own `claude` while the background process keeps
the conversation, and Claude Code refuses to resume a session that is still running. The wrapper
therefore stops that background session first (`claude agents --json`, then `claude stop <id>`)
and resumes it in its own terminal.
The resumed session is the parent, not the subagent that hit a limit. Interrupted background
work may need to be restarted by that parent; rotation does not preserve live child processes.
Every account launch gets a different run id so a late hook cannot stop the new account's run.
If no alternative is free, the limit is still recorded and Claude is left running.

Files:

```
~/.claude-accounts/
  config.json     order, cooldown_minutes, model_cooldown_hours, model_fallbacks,
                  continue_prompt, model_switch_prompt
  state.json      per-account limited_until + the limit message
  usage.json      per-account 5h/7d usage readings from the status line
  fallbacks.json  per-session: the model a session was moved off when it fell back
  accounts/<n>/   CLAUDE_CONFIG_DIR of each extra account
  runs/           per-launch session and limit evidence while a wrapper is running
  events.jsonl    session start, limit source, selection, resume/skip and model-return diagnostics
  hook-errors.log hook exceptions, if any
```

Environment variables: `CLAUDE_ROTATE_HOME` (default `~/.claude-accounts`),
`CLAUDE_ROTATE_SHARED_DIR` (default `~/.claude`), `CLAUDE_ROTATE_CLAUDE_BIN`.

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

## Development

```sh
python3 -m unittest discover -s tests -v
```

The tests run the wrapper against `tests/mock_claude.py` in temporary directories and never touch
`~/.claude` or `~/.claude-accounts`.

## License

MIT
