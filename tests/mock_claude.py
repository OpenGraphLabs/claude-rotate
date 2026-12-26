#!/usr/bin/env python3
"""A stand-in for `claude` used by the tests.

Reads the --settings hooks the wrapper passes, runs SessionStart, writes a transcript, and when the
account it runs on is listed in MOCK_LIMITED ends the turn with the usage-limit error (running the
StopFailure hook, then waiting to be stopped unless --print); a run with `--model MOCK_FREE_MODEL`
is never limited. Every invocation is appended to MOCK_LOG as one JSON line. A new session takes
the id in MOCK_SESSION_ID, as `--continue` picks a session the command line does not name. With
MOCK_REPLY_AS_ASKED a reply names the model `--model` asked for.

Background sessions live in the JSON list at MOCK_AGENTS: `agents --json` prints it, `stop <id>`
removes an entry, and `--resume` of a listed background session is refused as Claude Code refuses
it. With MOCK_AGENT_KIND a limited session lists itself there with that kind: "background", as a
session moved to the background does, or "interactive".

A resumed interactive session on an account listed in MOCK_OWNER_DIALOG first stops at "This session
belongs to another account", drawn as Claude Code draws it, and takes arrow keys and Enter; the
option picked is appended to MOCK_OWNER_CHOICE, and "Copy to ..." continues under a new session id.
MOCK_OWNER_DIALOG_CONTINUE adds "Continue, and don't ask again for ..."; with MOCK_OWNER_DIALOG_DEAF
the dialog ignores keys, as text that only shows it would.

`auth login` signs the account in as MOCK_LOGIN_EMAIL. `-p /usage` saves the utilization that
MOCK_USAGE (JSON: email -> utilization) holds for the signed-in email as cachedUsageUtilization, as
Claude Code does with its /usage answer.
"""
import json
import os
import fcntl
import select
import signal
import struct
import subprocess
import sys
import time
import termios
import tty
import uuid
from datetime import datetime, timezone
from pathlib import Path


def hooks(settings, event):
    for group in (settings.get("hooks") or {}).get(event, []):
        for h in group.get("hooks", []):
            yield h["command"]


def run_hooks(settings, event, payload):
    for cmd in hooks(settings, event):
        subprocess.run(cmd, shell=True, input=json.dumps(payload), text=True, check=False)


def read_agents():
    path = os.environ.get("MOCK_AGENTS")
    return json.loads(Path(path).read_text()) if path and Path(path).exists() else []


def write_agents(agents):
    Path(os.environ["MOCK_AGENTS"]).write_text(json.dumps(agents))


def owner_dialog():
    """Draw the dialog, take keys until Enter; return the option picked (None if it timed out)."""
    path = Path(os.environ.get("CLAUDE_CONFIG_DIR", "")) / ".claude.json"
    email = ((json.loads(path.read_text()) if path.exists() else {}).get("oauthAccount") or {}).get(
        "emailAddress") or "nobody@example.com"
    options = ["Exit Claude Code", "Change login"]
    if os.environ.get("MOCK_OWNER_DIALOG_CONTINUE"):
        options.append("Continue, and don't ask again for another account")
    options.append(f"Copy to {email} and continue")
    at = 1

    def row(i):
        return (f" \x1b[38;2;177;185;249m❯ \x1b[4G{options[i]}\x1b[m" if i == at
                else f"   {options[i]}")

    out = ("\r\r\n \x1b[38;2;255;193;7;1mThis session belongs to another account\x1b[m\r\r\n\r\n"
           " Started as \x1b[15Ganother account\r\r\n"
           f" Logged in as \x1b[15G{email}\r\r\n\r\n"
           + "".join(row(i) + "\r\r\n" for i in range(len(options)))
           + "\r\n \x1b[38;2;168;168;168menter to confirm · \x1b[21Gesc to exit\x1b[m\r\r\n")
    os.write(1, out.encode())
    fd, saved = 0, termios.tcgetattr(0)
    tty.setraw(fd)
    try:
        deadline = time.time() + float(os.environ.get("MOCK_WAIT", "10"))
        while time.time() < deadline:
            if not select.select([fd], [], [], 0.1)[0]:
                continue
            keys = os.read(fd, 64)
            if os.environ.get("MOCK_OWNER_DIALOG_DEAF"):
                continue
            for key in keys.replace(b"\x1b[A", b"U").replace(b"\x1b[B", b"D"):
                key = bytes([key])
                if key == b"\r":
                    return options[at]
                if key in (b"U", b"D"):
                    old, at = at, max(0, min(len(options) - 1, at + (1 if key == b"D" else -1)))
                    # Only the two rows that change are drawn again, as Claude Code does.
                    first, second = sorted((old, at))
                    os.write(1, f"\x1b[3A\r{row(first)}\r\r\n{row(second)}\x1b[2G".encode())
        return None
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def main(argv):
    if argv == ["agents", "--json"]:
        print(json.dumps(read_agents()))
        return 0
    if argv[:2] == ["auth", "login"]:
        path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json"
        data = json.loads(path.read_text()) if path.exists() else {}
        email = os.environ["MOCK_LOGIN_EMAIL"]
        data["oauthAccount"] = {"emailAddress": email, "accountUuid": f"uuid-{email}"}
        path.write_text(json.dumps(data))
        return 0
    settings, resume, printing, model = {}, None, False, None
    i = 0
    while i < len(argv):
        if argv[i] == "--settings":
            settings = json.loads(argv[i + 1]); i += 2; continue
        if argv[i] == "--resume":
            resume = argv[i + 1]; i += 2; continue
        if argv[i] == "--model":
            model = argv[i + 1]; i += 2; continue
        if argv[i] in ("-p", "--print"):
            printing = True
        if argv[i] == "--":
            break
        i += 1
    account = os.environ.get("CLAUDE_ROTATE_ACCOUNT", "no-wrapper")
    with open(os.environ["MOCK_LOG"], "a") as f:
        f.write(json.dumps({"argv": argv, "account": account, "cwd": os.getcwd(),
                            "run": os.environ.get("CLAUDE_ROTATE_RUN"),
                            "login": os.environ.get("CLAUDE_ROTATE_LOGIN"),
                            "tty": sys.stdin.isatty(),
                            "size": list(fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8))
                            if sys.stdin.isatty() else None}) + "\n")
    if argv[:2] == ["-p", "/usage"]:
        path = Path(os.environ["CLAUDE_CONFIG_DIR"]) / ".claude.json"
        data = json.loads(path.read_text())
        oauth = data.get("oauthAccount") or {}
        answers = json.loads(os.environ.get("MOCK_USAGE") or "{}")
        if oauth.get("emailAddress") in answers:
            data["cachedUsageUtilization"] = {
                "fetchedAtMs": time.time() * 1000, "accountUuid": oauth.get("accountUuid"),
                "utilization": answers[oauth["emailAddress"]]}
            path.write_text(json.dumps(data))
        return 0
    if argv[:1] == ["stop"]:
        write_agents([a for a in read_agents() if a["id"] != argv[1]])
        print(f"stopped {argv[1]}")
        return 0
    if resume and any(a["sessionId"] == resume and a["kind"] == "background" for a in read_agents()):
        print(f"Error: That session is running in the background ({resume[:8]}).", file=sys.stderr)
        return 1

    session_id = resume or os.environ.get("MOCK_SESSION_ID") or str(uuid.uuid4())
    if (resume and sys.stdin.isatty()
            and account in os.environ.get("MOCK_OWNER_DIALOG", "").split(",")):
        choice = owner_dialog()
        with open(os.environ["MOCK_OWNER_CHOICE"], "a") as f:
            f.write(json.dumps({"account": account, "choice": choice}) + "\n")
        if not choice or not choice.startswith(("Copy to", "Continue")):
            return 4
        if choice.startswith("Copy to"):
            session_id = str(uuid.uuid4())
    transcript = Path(os.environ["MOCK_TRANSCRIPTS"]) / f"{session_id}.jsonl"
    run_hooks(settings, "SessionStart", {
        "hook_event_name": "SessionStart", "session_id": session_id,
        "transcript_path": str(transcript), "cwd": os.getcwd(),
    })
    limited = (account in os.environ.get("MOCK_LIMITED", "").split(",")
               and not (model and model == os.environ.get("MOCK_FREE_MODEL")))
    with open(transcript, "a") as f:
        f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n")
        if os.environ.get("MOCK_QUOTE_BANNER"):
            # A reply that quotes the banner: the terminal shows it, the transcript records it.
            f.write(json.dumps({
                "type": "assistant", "timestamp": datetime.now(timezone.utc).isoformat(),
                "message": {"role": "assistant", "model": "claude-opus-5-5",
                            "content": [{"type": "text", "text": os.environ["MOCK_BANNER"]}]},
            }, ensure_ascii=False) + "\n")
        reply_model = os.environ.get("MOCK_REPLY_MODEL") or (
            model if os.environ.get("MOCK_REPLY_AS_ASKED") else None)
        if reply_model:
            f.write(json.dumps({
                "type": "assistant", "timestamp": datetime.now(timezone.utc).isoformat(),
                "message": {"role": "assistant", "model": reply_model,
                            "content": [{"type": "text", "text": "earlier reply"}]},
            }) + "\n")
        if limited and not os.environ.get("MOCK_NO_TRANSCRIPT_ERROR"):
            f.write(json.dumps({
                "type": "assistant", "isApiErrorMessage": True, "error": "rate_limit",
                "message": {"role": "assistant",
                            "content": [{"type": "text", "text": os.environ["MOCK_LIMIT_TEXT"]}]},
            }) + "\n")
        else:
            f.write(json.dumps({"type": "assistant", "message": {
                "role": "assistant", "content": [{"type": "text", "text": "done"}]}}) + "\n")
    if os.environ.get("MOCK_CLOSE_TTY"):
        # A session on its way out: the terminal is closed a moment before the process is gone.
        print("mock closing", flush=True)
        for fd in (0, 1, 2):
            os.close(fd)
        time.sleep(float(os.environ.get("MOCK_WAIT", "1")))
        os._exit(0)
    if limited:
        if os.environ.get("MOCK_AGENT_KIND"):
            write_agents(read_agents() + [{"id": session_id[:8], "sessionId": session_id,
                                           "kind": os.environ["MOCK_AGENT_KIND"]}])
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        signal.signal(signal.SIGINT, lambda *_: sys.exit(130))
        if os.environ.get("MOCK_REPORT_RESIZE"):
            def resized(*_):
                rows, cols, _, _ = struct.unpack("HHHH", fcntl.ioctl(0, termios.TIOCGWINSZ, b"\0" * 8))
                print(f"RESIZED {rows}x{cols}", flush=True)
            signal.signal(signal.SIGWINCH, resized)
            print("mock ready", flush=True)
        if os.environ.get("MOCK_SUBAGENT_LIMIT"):
            agent = transcript.with_name("agent.jsonl")
            agent.write_text(json.dumps({
                "type": "assistant", "isSidechain": True, "isApiErrorMessage": True,
                "error": "rate_limit", "message": {"content": [
                    {"type": "text", "text": os.environ["MOCK_LIMIT_TEXT"]}]},
            }) + "\n")
            run_hooks(settings, "SubagentStop", {
                "hook_event_name": "SubagentStop", "session_id": session_id,
                "agent_id": "agent", "agent_transcript_path": str(agent),
            })
        elif not os.environ.get("MOCK_NO_STOP_HOOK"):
            run_hooks(settings, "StopFailure", {
                "hook_event_name": "StopFailure", "error": "rate_limit", "session_id": session_id,
                "transcript_path": str(transcript), "last_assistant_message": os.environ["MOCK_LIMIT_TEXT"],
                "error_details": "429 Too Many Requests",
            })
        if os.environ.get("MOCK_BANNER"):
            data = os.environ["MOCK_BANNER"].encode()
            if os.environ.get("MOCK_FRAGMENT_BANNER"):
                for byte in data:
                    os.write(1, bytes([byte]))
                    time.sleep(0.001)
            else:
                os.write(1, data)
        if os.environ.get("MOCK_SUSPEND"):
            os.kill(os.getpid(), signal.SIGSTOP)
            print("mock resumed", flush=True)
        if not printing:
            # An interactive session keeps running until the wrapper stops it.
            deadline = time.time() + float(os.environ.get("MOCK_WAIT", "20"))
            while time.time() < deadline:
                time.sleep(0.1)
            return 3
    print("mock finished", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
