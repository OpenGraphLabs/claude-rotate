"""Unit tests for the pure helpers plus end-to-end runs against tests/mock_claude.py.

Every test uses temporary directories through CLAUDE_ROTATE_HOME / CLAUDE_ROTATE_SHARED_DIR, so the
real ~/.claude and ~/.claude-accounts are never read or written.
"""
import importlib.util
import json
import os
import errno
import fcntl
import pty
import select
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
from datetime import datetime, timedelta
from unittest import mock
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "claude-rotate"
MOCK = ROOT / "tests" / "mock_claude.py"
LIMIT_TEXT = "You've hit your weekly limit · resets Oct 6 at 2am (Asia/Seoul)"
FABLE_TEXT = "You've reached your Fable limit. Run /usage-credits to continue or switch models with /model."
BANNER = "\r\n ⚠ \x1b[33mUsage limit reached\x1b[0m · limit resets 3:50pm · " \
         "\x1b]8;;https://clau.de/wrap-up\x1b\\clau.de/wrap-up\x1b]8;;\x1b\\\r\n"


OWNER_OPTIONS = ["Exit Claude Code", "Change login", "Copy to dev@example.com and continue"]


def owner_row(options, i, at):
    return f" \x1b[38;2;177;185;249m❯ \x1b[4G{options[i]}\x1b[m" if i == at else f"   {options[i]}"


def owner_screen(options=OWNER_OPTIONS, at=1):
    """The dialog as Claude Code 2.1.358 draws it (rows as in its trust dialog, words as on screen)."""
    return ("\r\r\n \x1b[38;2;255;193;7;1mThis session belongs to another account\x1b[m\r\r\n\r\n"
            " Started as \x1b[15Ganother account\r\r\n Logged in as \x1b[15Gdev@example.com\r\r\n\r\n"
            + "".join(owner_row(options, i, at) + "\r\r\n" for i in range(len(options)))
            + "\r\n \x1b[38;2;168;168;168menter to confirm · \x1b[21Gesc to exit\x1b[m\r\r\n").encode()


def owner_move(options, old, new):
    """What Claude Code draws when the marker moves: the two rows that change."""
    first, second = sorted((old, new))
    return (f"\x1b[3A\r{owner_row(options, first, new)}\r\r\n"
            f"{owner_row(options, second, new)}\x1b[2G").encode()


def load_module():
    spec = importlib.util.spec_from_loader(
        "claude_rotate", importlib.machinery.SourceFileLoader("claude_rotate", str(SCRIPT)))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Helpers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        os.environ["CLAUDE_ROTATE_HOME"] = f"{cls.tmp.name}/home"
        os.environ["CLAUDE_ROTATE_SHARED_DIR"] = f"{cls.tmp.name}/shared"
        cls.m = load_module()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_parse_reset_real_weekly_message(self):
        seoul = ZoneInfo("Asia/Seoul")
        now = datetime(2026, 10, 4, 16, 41, tzinfo=seoul).timestamp()
        ts = self.m.parse_reset(LIMIT_TEXT, now)
        self.assertEqual(datetime.fromtimestamp(ts, seoul), datetime(2026, 10, 6, 2, 0, tzinfo=seoul))

    def test_parse_reset_clock_only_rolls_to_tomorrow(self):
        ny = ZoneInfo("America/New_York")
        now = datetime(2026, 3, 1, 16, 0, tzinfo=ny).timestamp()
        ts = self.m.parse_reset("You've hit your limit · resets 3pm (America/New_York)", now)
        self.assertEqual(datetime.fromtimestamp(ts, ny), datetime(2026, 3, 2, 15, 0, tzinfo=ny))

    def test_parse_reset_iso_utc(self):
        ts = self.m.parse_reset("resets 2026-10-06 17:00 UTC", 0)
        self.assertEqual(datetime.fromtimestamp(ts, ZoneInfo("UTC")),
                         datetime(2026, 10, 6, 17, 0, tzinfo=ZoneInfo("UTC")))

    def test_parse_reset_unknown(self):
        self.assertIsNone(self.m.parse_reset("You've hit your limit", 0))
        self.assertIsNone(self.m.parse_reset("resets 5", 0))  # no am/pm and no minutes: ambiguous

    def test_split_args(self):
        parts = self.m.split_args(["-p", "--model", "opus", "--add-dir", "a", "b", "--model=x",
                                   "--resume", "--", "tail", "x"])
        self.assertEqual(parts, [
            ("-p", ["-p"]), ("--model", ["--model", "opus"]), ("--add-dir", ["--add-dir", "a", "b"]),
            ("--model", ["--model=x"]), ("--resume", ["--resume"]), ("--", ["--", "tail", "x"]),
        ])

    def test_resume_parts_drops_session_and_positionals(self):
        parts = self.m.split_args(["-c", "--model", "opus", "-p", "hello", "--", "old"])
        out = self.m.resume_parts(parts, "sid", "go on")
        self.assertEqual(out, [("--model", ["--model", "opus"]), ("-p", ["-p"]),
                              ("--resume", ["--resume", "sid"]), ("--", ["--", "go on"])])

    def test_hook_settings_merges_user_settings(self):
        parts = self.m.split_args(["--settings", '{"theme": "dark", "hooks": {"Stop": [{"hooks": []}]}}'])
        s = json.loads(self.m.hook_settings(parts))
        self.assertEqual(s["theme"], "dark")
        self.assertIn("Stop", s["hooks"])
        self.assertEqual(s["hooks"]["StopFailure"][0]["matcher"], "rate_limit")
        self.assertTrue(s["hooks"]["SessionStart"][0]["hooks"][0]["command"].endswith("__hook"))
        cmd = self.m.command_line(parts, "{}")
        self.assertEqual(cmd, ["--settings", "{}"])  # the user's own --settings token is replaced

    def test_limit_message(self):
        t = Path(self.tmp.name) / "t.jsonl"
        err = {"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit",
               "message": {"content": [{"type": "text", "text": LIMIT_TEXT}]}}
        ok = {"type": "assistant", "message": {"content": [{"type": "text", "text": "fine"}]}}
        side = {**err, "isSidechain": True}
        t.write_text("\n".join(json.dumps(e) for e in [ok, err, {"type": "summary"}]) + "\n")
        self.assertEqual(self.m.limit_message(t), LIMIT_TEXT)
        t.write_text("\n".join(json.dumps(e) for e in [err, ok, side]) + "\n")
        self.assertIsNone(self.m.limit_message(t))
        self.assertIsNone(self.m.limit_message(t.with_name("missing.jsonl")))

    def test_transcript_lines_keep_unicode_line_separators(self):
        # JSON leaves U+2028 unescaped and tool output contains it. str.splitlines() cut lines there
        # and a fragment such as "1" parsed as an int: 'int' object has no attribute 'get'.
        t = Path(self.tmp.name) / "sep.jsonl"
        reply = {"type": "assistant", "timestamp": "2026-10-25T05:40:00Z",
                 "message": {"model": "claude-opus-5-5",
                             "content": [{"type": "text", "text": "a\u20280\u2028b"}]}}
        err = {"type": "assistant", "isApiErrorMessage": True, "error": "rate_limit",
               "message": {"content": [{"type": "text", "text": "x\u20281\u2028" + LIMIT_TEXT}]}}
        t.write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in [reply, err]) + "\n")
        self.assertEqual(self.m.limit_message(t), "x\u20281\u2028" + LIMIT_TEXT)
        at = datetime(2026, 10, 25, 5, 40, tzinfo=ZoneInfo("UTC")).timestamp()
        self.assertEqual(self.m.scan_models(t, 0), ([], {"opus": at}))

    def test_resume_parts_switches_model(self):
        parts = self.m.split_args(["--model=fable", "-p", "hello"])
        out = self.m.resume_parts(parts, "sid", "go on", "claude-opus-5-5")
        self.assertEqual(out, [("-p", ["-p"]), ("--model", ["--model", "claude-opus-5-5"]),
                              ("--resume", ["--resume", "sid"]), ("--", ["--", "go on"])])

    def test_switch_for_moves_the_model_before_falling_back(self):
        cfg = {"order": ["default", "a", "b"], "model_fallbacks": {"fable": "claude-opus-5-5"}}
        for name in ("a", "b"):
            (self.m.ACCOUNTS / name).mkdir(parents=True, exist_ok=True)
        far = {"limited_until": 10**12}
        go = lambda state, model="fable", account="default", **kw: self.m.switch_for(
            cfg, state, account, 0, model, **kw)
        fable, both = {"models": {"fable": far}}, {"models": {"fable": far, "opus": far}}
        self.assertEqual(go({"default": fable}), ("a", None))
        self.assertEqual(go({"default": fable, "a": fable}), ("b", None))
        self.assertEqual(go({"default": fable, "a": far}), ("b", None))  # a: account-wide limit
        self.assertEqual(go({"default": fable, "b": fable}, account="b"), ("a", None))
        # Every account has used up Fable: only now the fallback, here first.
        self.assertEqual(go({"default": fable, "a": fable, "b": fable}), ("default", "claude-opus-5-5"))
        self.assertEqual(go({"default": fable, "a": far, "b": fable}), ("default", "claude-opus-5-5"))
        self.assertEqual(go({"default": both, "a": both, "b": fable}), ("b", "claude-opus-5-5"))
        self.assertIsNone(go({"default": both, "a": both, "b": both}))
        self.assertIsNone(go({"default": fable, "a": fable, "b": fable}, model_switch=False))
        self.assertEqual(go({}, "sonnet"), ("a", None))

    def test_switch_for_returns_a_session_to_its_own_model(self):
        cfg = {"order": ["default", "a", "b"], "model_fallbacks": {"fable": "claude-opus-5-5"}}
        for name in ("a", "b"):
            (self.m.ACCOUNTS / name).mkdir(parents=True, exist_ok=True)
        far, own = {"limited_until": 10**12}, "claude-fable-5-2"
        fable, opus = {"models": {"fable": far}}, {"models": {"opus": far}}
        both = {"models": {"fable": far, "opus": far}}
        go = lambda state, model=None, **kw: self.m.switch_for(
            cfg, state, "default", 0, model, current="claude-opus-5-5", own=own, **kw)
        # An account-wide limit: the next account with Fable free, not just the next one.
        self.assertEqual(go({"default": far, "a": fable}), ("b", own))
        # Fable still used up everywhere: the session moves and stays on Opus.
        self.assertEqual(go({"default": far, "a": fable, "b": fable}), ("a", None))
        # An Opus limit: back to Fable on this account when it is free here again, else elsewhere.
        self.assertEqual(go({"default": opus}, "opus"), ("default", own))
        self.assertEqual(go({"default": both, "a": fable}, "opus"), ("b", own))
        self.assertEqual(go({"default": both, "a": fable, "b": fable}, "opus"), ("a", None))
        # A Fable limit on a session noted as moved off Fable: the note is stale, the usual order.
        self.assertEqual(go({"default": fable}, "fable"), ("a", None))
        self.assertEqual(go({"default": far, "a": fable}, model_switch=False), ("a", None))

    def test_pick_first_prefers_an_account_with_the_wanted_model_free(self):
        cfg = {"order": ["default", "a"]}
        (self.m.ACCOUNTS / "a").mkdir(parents=True, exist_ok=True)
        far = {"limited_until": 10**12}
        state = {"default": {"models": {"fable": far}}, "a": {"models": {"opus": far}}}
        self.assertEqual(self.m.pick_first(cfg, state, 0), "default")
        self.assertEqual(self.m.pick_first(cfg, state, 0, "fable"), "a")
        self.assertEqual(self.m.pick_first(cfg, state, 0, "opus"), "default")
        self.assertEqual(self.m.pick_first(cfg, {"a": far}, 0, "fable"), "default")

    def test_fallback_note_lasts_until_the_session_answers_on_another_model(self):
        transcript, t0 = Path(self.tmp.name) / "noted.jsonl", time.time() - 1000
        reply = lambda model, at: json.dumps({
            "type": "assistant", "timestamp": datetime.fromtimestamp(at, ZoneInfo("UTC")).isoformat(),
            "message": {"model": model, "content": []}}) + "\n"
        transcript.write_text(reply("claude-fable-5-2", t0 - 100))
        self.assertIsNone(self.m.fallback_model("noted"))
        self.m.note_fallback("noted", "claude-fable-5-2", "claude-opus-5-5", str(transcript), t0)
        self.assertEqual(self.m.fallback_model("noted"), "claude-fable-5-2")  # no reply since
        with open(transcript, "a") as f:
            f.write(reply("claude-opus-5-5", t0 + 100))
        self.assertEqual(self.m.fallback_model("noted"), "claude-fable-5-2")
        with open(transcript, "a") as f:
            f.write(reply("claude-sonnet-5-5", t0 + 200))  # the user's /model
        self.assertIsNone(self.m.fallback_model("noted"))
        self.assertNotIn("noted", json.loads(self.m.FALLBACKS.read_text()))

    def test_fallback_note_is_forgotten_after_the_keep_days(self):
        day, now = 86400, time.time()
        self.m.note_fallback("aged", "claude-fable-5-2", "claude-opus-5-5", None, now - 29 * day)
        self.assertEqual(self.m.fallback_model("aged"), "claude-fable-5-2")
        self.m.note_fallback("aged", "claude-fable-5-2", "claude-opus-5-5", None, now - 31 * day)
        self.assertIsNone(self.m.fallback_model("aged"))  # on reading, with no other fallback since
        self.assertNotIn("aged", json.loads(self.m.FALLBACKS.read_text()))
        # Writing a note also clears out the ones that are too old.
        self.m.note_fallback("aged", "claude-fable-5-2", "claude-opus-5-5", None, now - 31 * day)
        self.m.note_fallback("fresh", "fable", "claude-opus-5-5", None, now)
        self.assertEqual(list(json.loads(self.m.FALLBACKS.read_text())), ["fresh"])
        # Dropping the note read a moment ago leaves one written since alone.
        self.m.drop_fallback("fresh", now - 5)
        self.assertEqual(self.m.fallback_model("fresh"), "fable")
        self.m.drop_fallback("fresh", now)
        self.assertIsNone(self.m.fallback_model("fresh"))

    def test_damaged_fallback_notes_count_as_absent(self):
        self.m.HOME.mkdir(parents=True, exist_ok=True)
        now = time.time()
        for text in ("", "{", "[]", "null", json.dumps({"s": "text", "t": {"model": "fable"}})):
            with self.subTest(text=text):
                self.m.FALLBACKS.write_text(text)
                self.assertIsNone(self.m.fallback_model("s"))
                self.m.drop_fallback("s")
                self.m.note_fallback("s", "claude-fable-5-2", "claude-opus-5-5", None, now)
                self.assertEqual(self.m.fallback_model("s"), "claude-fable-5-2")
                self.assertEqual(list(json.loads(self.m.FALLBACKS.read_text())), ["s"])
        self.m.FALLBACKS.unlink()

    def test_resumed_session(self):
        named = lambda args: self.m.resumed_session(self.m.split_args(args))
        self.assertEqual(named(["--effort", "high", "--resume", "abc", "-p"]), "abc")
        self.assertEqual(named(["-r", "abc"]), "abc")
        self.assertEqual(named(["--resume=abc"]), "abc")
        self.assertIsNone(named(["--resume", "--model", "opus"]))
        self.assertIsNone(named(["--continue"]))

    def test_stale_model_flag(self):
        stale = lambda args, family: self.m.stale_model_flag(self.m.split_args(args), family)
        self.assertTrue(stale(["--model", "claude-opus-5-5"], "fable"))
        self.assertTrue(stale(["--model=opus"], "fable"))
        self.assertFalse(stale(["--model", "claude-fable-5-2[1m]"], "fable"))
        self.assertFalse(stale(["-p"], "fable"))
        self.assertFalse(stale(["--model", "opus"], None))

    def test_scan_models_reads_subagent_transcripts(self):
        t = Path(self.tmp.name) / "parent.jsonl"
        agents = t.with_suffix("") / "subagents"
        agents.mkdir(parents=True)
        t.write_text(json.dumps({"type": "assistant", "timestamp": "2026-10-25T05:00:00Z",
                                 "message": {"model": "claude-opus-5-5", "content": []}}) + "\n")
        (agents / "agent-a.jsonl").write_text(json.dumps({
            "type": "assistant", "isSidechain": True, "isApiErrorMessage": True, "error": "rate_limit",
            "timestamp": "2026-10-25T05:01:00Z",
            "message": {"model": "<synthetic>", "content": [{"type": "text", "text": FABLE_TEXT}]},
        }) + "\n")
        limits, replied = self.m.scan_models(t, 0)
        self.assertEqual([(model, text) for model, text, _ in limits], [("fable", FABLE_TEXT)])
        self.assertEqual(list(replied), ["opus"])

    def test_note_models_clears_limit_after_a_later_reply(self):
        t = Path(self.tmp.name) / "later.jsonl"
        t.write_text(json.dumps({"type": "assistant", "timestamp": "2026-10-25T06:00:00Z",
                                 "message": {"model": "claude-fable-5-1", "content": []}}) + "\n")
        reply = datetime(2026, 10, 25, 6, 0, tzinfo=ZoneInfo("UTC")).timestamp()
        state = {"default": {"models": {"fable": {"limited_until": 10**12, "recorded_at": reply - 60}}}}
        self.m.note_models(state, "default", t, 0, {"model_cooldown_hours": 24})
        self.assertEqual(state["default"]["models"], {})

    def test_model_limits_steer_account_choice(self):
        cfg = {"order": ["default", "a", "b"]}
        for name in ("a", "b"):
            (self.m.ACCOUNTS / name).mkdir(parents=True, exist_ok=True)
        fable = {"models": {"fable": {"limited_until": 10**12}}}
        state = {"default": fable, "a": fable}
        self.assertEqual(self.m.pick_next(cfg, state, "default", 0, "fable"), "b")
        self.assertEqual(self.m.pick_next(cfg, state, "default", 0), "a")
        self.assertEqual(self.m.pick_first(cfg, state, 0), "b")

    def test_hook_from_wrapper_without_model_switch_keeps_session(self):
        # A wrapper started before model fallbacks cannot switch models; a stop request for a
        # Fable limit would end its session, so the hook only records the limit.
        for flag, stops in ((None, False), ("1", True)):
            with self.subTest(flag=flag):
                run = f"compat{flag}"
                self.m.write_json(self.m.RUNS / f"{run}.session.json", {"session_id": "s"})
                env = {k: v for k, v in os.environ.items() if k != "CLAUDE_ROTATE_MODEL_SWITCH"}
                if flag:
                    env["CLAUDE_ROTATE_MODEL_SWITCH"] = flag
                with mock.patch.dict(os.environ, env, clear=True):
                    self.m.signal_limit("default", run, FABLE_TEXT, "StopFailure")
                self.assertEqual((self.m.RUNS / f"{run}.stop").exists(), stops)
                self.assertTrue((self.m.RUNS / f"{run}.limit.json").exists())
                events = [json.loads(line) for line in
                          (self.m.HOME / "events.jsonl").read_text().splitlines()]
                old = [e for e in events if e["run"] == run and e["event"] == "old_wrapper"]
                self.assertEqual([e["withheld"] for e in old], [] if flag else ["claude-opus-5-5"])

    def test_hook_returns_a_session_only_for_a_wrapper_that_knows_the_note(self):
        # Opus is used up on default for a session the wrapper moved off Fable. A wrapper that
        # knows the note is asked to stop for the way back; an older one would not find that
        # target and would end the session, and a subagent's limit never sends its parent back.
        (self.m.ACCOUNTS / "a").mkdir(parents=True, exist_ok=True)
        cfg = {**self.m.DEFAULTS, "order": ["default", "a"]}
        far = {"limited_until": 10**12}
        text = "You've reached your Opus limit. Run /usage-credits to continue."
        for flag, source, target in (("1", "StopFailure", ("default", "claude-fable-5-2")),
                                     (None, "StopFailure", None),
                                     ("1", "SubagentStop", None)):
            with self.subTest(flag=flag, source=source):
                run = f"own{flag}{source}"
                self.m.write_json(self.m.RUNS / f"{run}.session.json", {"session_id": run})
                self.m.note_fallback(run, "claude-fable-5-2", "claude-opus-5-5", None, time.time())
                self.m.write_json(self.m.STATE, {"a": {"models": {"opus": far, "fable": far}}})
                env = {k: v for k, v in os.environ.items() if k != "CLAUDE_ROTATE_OWN_MODEL"}
                env["CLAUDE_ROTATE_MODEL_SWITCH"] = "1"
                if flag:
                    env["CLAUDE_ROTATE_OWN_MODEL"] = flag
                with mock.patch.dict(os.environ, env, clear=True), \
                        mock.patch.object(self.m, "load_config", lambda: cfg):
                    self.m.signal_limit("default", run, text, source)
                events = [json.loads(line) for line in
                          (self.m.HOME / "events.jsonl").read_text().splitlines()]
                seen = [(e["next_account"], e["next_model"]) for e in events
                        if e["run"] == run and e["event"] == "limit_detected"]
                self.assertEqual(seen, [target or (None, None)])
                self.assertEqual((self.m.RUNS / f"{run}.stop").exists(), bool(target))
                self.m.drop_fallback(run)
        self.m.STATE.unlink()

    def test_hook_ignores_evidence_from_an_earlier_launch(self):
        # Wrappers older than per-launch run ids reuse the run id and leave limit.json behind.
        run = "stale"
        evidence = self.m.RUNS / f"{run}.limit.json"
        self.m.write_json(evidence, {"message": LIMIT_TEXT})
        os.utime(evidence, (time.time() - 3600,) * 2)
        self.m.write_json(self.m.RUNS / f"{run}.session.json", {"session_id": "s"})
        with mock.patch.dict(os.environ, {"CLAUDE_ROTATE_MODEL_SWITCH": "1"}):
            self.m.signal_limit("default", run, FABLE_TEXT, "StopFailure")
        self.assertEqual(self.m.read_json(evidence, {})["message"], FABLE_TEXT)
        self.assertTrue((self.m.RUNS / f"{run}.stop").exists())
        # Within one launch the first signal still wins, and the ignored one is logged.
        (self.m.RUNS / f"{run}.stop").unlink()
        self.m.signal_limit("default", run, LIMIT_TEXT, "StopFailure")
        self.assertEqual(self.m.read_json(evidence, {})["message"], FABLE_TEXT)
        self.assertFalse((self.m.RUNS / f"{run}.stop").exists())
        events = [json.loads(line) for line in (self.m.HOME / "events.jsonl").read_text().splitlines()]
        self.assertEqual([e["reason"] for e in events if e["run"] == run and e["event"] == "limit_ignored"],
                         ["already_signalled"])

    def test_hook_signals_again_after_a_limit_that_found_no_free_account(self):
        (self.m.ACCOUNTS / "a").mkdir(parents=True, exist_ok=True)
        cfg = {**self.m.DEFAULTS, "order": ["default", "a"]}
        run = "waited"
        self.m.write_json(self.m.RUNS / f"{run}.session.json", {"session_id": "s"})
        self.m.write_json(self.m.STATE, {"a": {"limited_until": 10**12}})
        env = {"CLAUDE_ROTATE_MODEL_SWITCH": "1", "CLAUDE_ROTATE_CHECK_LIMITS": "0"}
        with mock.patch.dict(os.environ, env), mock.patch.object(self.m, "load_config", lambda: cfg):
            self.m.signal_limit("default", run, LIMIT_TEXT, "StopFailure")
            self.assertFalse((self.m.RUNS / f"{run}.stop").exists())
            self.assertFalse(self.m.read_json(self.m.RUNS / f"{run}.limit.json", {})["stop"])
            # The other account is free by the time the session meets its limit again.
            self.m.write_json(self.m.STATE, {})
            self.m.signal_limit("default", run, LIMIT_TEXT, "StopFailure")
        self.assertTrue((self.m.RUNS / f"{run}.stop").exists())
        self.assertTrue(self.m.read_json(self.m.RUNS / f"{run}.limit.json", {})["stop"])
        events = [json.loads(line) for line in (self.m.HOME / "events.jsonl").read_text().splitlines()]
        self.assertEqual([e["next_account"] for e in events
                          if e["run"] == run and e["event"] == "limit_detected"], [None, "a"])
        self.assertEqual([e for e in events if e["run"] == run and e["event"] == "limit_ignored"], [])
        self.m.STATE.unlink()

    def test_keeps_model_tells_a_move_that_needs_no_second_look(self):
        self.assertFalse(self.m.keeps_model(None, None))
        self.assertTrue(self.m.keeps_model(("a", None), None))
        self.assertFalse(self.m.keeps_model(("a", "claude-opus-5-5"), None))  # a fallback
        self.assertTrue(self.m.keeps_model(("a", "claude-fable-5-2"), "claude-fable-5-2"))
        self.assertFalse(self.m.keeps_model(("a", None), "claude-fable-5-2"))  # stays on the fallback

    def test_a_banner_leaves_a_hooks_evidence_alone(self):
        # The banner of a limit a hook already reported names no window: it must not replace the
        # record that a later /usage answer can end.
        (self.m.ACCOUNTS / "a").mkdir(parents=True, exist_ok=True)
        cfg = {**self.m.DEFAULTS, "order": ["default", "a"]}
        run = "bannered"
        self.m.write_json(self.m.RUNS / f"{run}.session.json", {"session_id": "s"})
        self.m.write_json(self.m.STATE, {"a": {"limited_until": 10**12}})
        env = {"CLAUDE_ROTATE_MODEL_SWITCH": "1", "CLAUDE_ROTATE_CHECK_LIMITS": "0"}
        with mock.patch.dict(os.environ, env), mock.patch.object(self.m, "load_config", lambda: cfg):
            self.m.signal_limit("default", run, LIMIT_TEXT, "StopFailure")
            self.m.signal_limit("default", run, "Usage limit reached · resets 3pm", "terminal_banner")
        self.assertEqual(self.m.read_json(self.m.STATE, {})["default"]["message"], LIMIT_TEXT)
        self.assertEqual(self.m.read_json(self.m.RUNS / f"{run}.limit.json", {})["source"], "StopFailure")
        events = [json.loads(line) for line in (self.m.HOME / "events.jsonl").read_text().splitlines()]
        self.assertEqual([(e["event"], e["source"]) for e in events if e["run"] == run],
                         [("limit_detected", "StopFailure"), ("limit_ignored", "terminal_banner")])
        self.m.STATE.unlink()

    def test_only_a_hook_that_could_move_the_session_waits_for_usage(self):
        (self.m.ACCOUNTS / "a").mkdir(parents=True, exist_ok=True)
        cfg = {**self.m.DEFAULTS, "order": ["default", "a"]}
        far = {"limited_until": 10**12}
        cases = (("StopFailure", LIMIT_TEXT, {"a": far}, ["a"]),            # no account free
                 ("StopFailure", FABLE_TEXT, {"a": {"models": {"fable": far}}}, ["a"]),  # a fallback
                 ("StopFailure", LIMIT_TEXT, {}, None),                      # a is free
                 ("terminal_banner", "Usage limit reached · resets 3pm", {"a": far}, None),
                 ("SubagentStop", FABLE_TEXT, {"a": {"models": {"fable": far}}}, None))
        for i, (source, text, state, asked) in enumerate(cases):
            with self.subTest(source=source, text=text):
                run = f"waits{i}"
                self.m.write_json(self.m.RUNS / f"{run}.session.json", {"session_id": "s"})
                self.m.write_json(self.m.STATE, state)
                with mock.patch.dict(os.environ, {"CLAUDE_ROTATE_MODEL_SWITCH": "1"}), \
                        mock.patch.object(self.m, "load_config", lambda: cfg), \
                        mock.patch.object(self.m, "verify_limits"), \
                        mock.patch.object(self.m, "recheck_limits") as recheck:
                    self.m.signal_limit("default", run, text, source)
                self.assertEqual([c.args[0] for c in recheck.call_args_list], [asked] if asked else [])
                events = [json.loads(line) for line in
                          (self.m.HOME / "events.jsonl").read_text().splitlines()]
                self.assertEqual(len([e for e in events if e["run"] == run
                                      and e["event"] == "limit_detected"]), 1)
        self.m.STATE.unlink()

    def test_account_move_switches_when_session_model_is_limited_there(self):
        cfg = {"order": ["default", "a"], "model_fallbacks": {"fable": "claude-opus-5-5"}}
        (self.m.ACCOUNTS / "a").mkdir(parents=True, exist_ok=True)
        far = {"limited_until": 10**12}
        state = {"a": {"models": {"fable": far}}}
        move = lambda current: self.m.switch_for(cfg, state, "default", 0, None, current=current)
        self.assertEqual(move("claude-fable-5-1"), ("a", "claude-opus-5-5"))
        self.assertEqual(move("claude-opus-5-5"), ("a", None))
        self.assertEqual(move(None), ("a", None))
        state["a"]["models"]["opus"] = far
        self.assertEqual(move("claude-fable-5-1"), ("a", None))
        # An account further on that has Fable free comes before switching to Opus.
        (self.m.ACCOUNTS / "b").mkdir(parents=True, exist_ok=True)
        cfg["order"].append("b")
        self.assertEqual(move("claude-fable-5-1"), ("b", None))

    def test_session_model_reads_latest_main_reply(self):
        t = Path(self.tmp.name) / "model.jsonl"
        reply = lambda model, **extra: {"type": "assistant", "message": {"model": model}, **extra}
        t.write_text("\n".join(json.dumps(e) for e in [
            reply("claude-opus-5-5"), reply("claude-fable-5-1"),
            reply("claude-sonnet-5-5", isSidechain=True), reply("<synthetic>", isApiErrorMessage=True),
        ]) + "\n")
        self.assertEqual(self.m.session_model(t), "claude-fable-5-1")
        self.assertIsNone(self.m.session_model(None))

    def test_pick_next_skips_limited(self):
        cfg = {"order": ["default", "a", "b"]}
        (self.m.ACCOUNTS / "a").mkdir(parents=True, exist_ok=True)
        (self.m.ACCOUNTS / "b").mkdir(parents=True, exist_ok=True)
        state = {"a": {"limited_until": 10**12}}
        self.assertEqual(self.m.pick_next(cfg, state, "default", 0), "b")
        self.assertEqual(self.m.pick_next(cfg, state, "b", 0), "default")
        self.assertIsNone(self.m.pick_next(cfg, {"default": {"limited_until": 10**12}, **state}, "b", 0))

    def test_merge_usage_keeps_highest_reading_per_window(self):
        windows = {}
        self.m.merge_usage(windows, {"seven_day": {"used_percentage": 35, "resets_at": 2000}}, 10)
        # Another session that last heard from the API earlier: same window, lower number.
        self.m.merge_usage(windows, {"seven_day": {"used_percentage": 20, "resets_at": 2000}}, 11)
        self.assertEqual(windows["seven_day"],
                         {"used_percentage": 35, "resets_at": 2000, "read_at": 10})
        self.m.merge_usage(windows, {"seven_day": {"used_percentage": 35, "resets_at": 2000}}, 12)
        self.assertEqual(windows["seven_day"]["read_at"], 12)
        # The window reset: the new, lower number replaces it; a reading of the old window does not.
        self.m.merge_usage(windows, {"seven_day": {"used_percentage": 3, "resets_at": 9000},
                                     "five_hour": {"used_percentage": 50, "resets_at": 3000}}, 13)
        self.m.merge_usage(windows, {"seven_day": {"used_percentage": 40, "resets_at": 2000},
                                     "five_hour": {"used_percentage": None}}, 14)
        self.assertEqual(windows, {
            "seven_day": {"used_percentage": 3, "resets_at": 9000, "read_at": 13},
            "five_hour": {"used_percentage": 50, "resets_at": 3000, "read_at": 13}})

    def test_usage_lines_show_empty_windows_as_zero(self):
        # The 5h reading has reset; the 7d one is live.
        lines = self.m.usage_lines({
            "five_hour": {"used_percentage": 35, "resets_at": 50, "read_at": 1},
            "seven_day": {"used_percentage": 64, "resets_at": 500, "read_at": 1}}, None, now=100)
        self.assertEqual(lines[0], "5h  " + "░" * 20 + "    0%")
        self.assertTrue(lines[1].startswith("7d  " + "█" * 13 + "░" * 7 + "   64%  resets "), lines[1])
        self.assertEqual(self.m.usage_lines({}, None, now=100),
                         ["5h  " + "░" * 20 + "    0%", "7d  " + "░" * 20 + "    0%"])

    def test_usage_lines_fill_the_window_a_limit_names(self):
        weekly = {"message": LIMIT_TEXT, "limited_until": 500, "recorded_at": 90}
        lines = self.m.usage_lines({}, weekly, now=100)
        self.assertEqual(lines[0], "5h  " + "░" * 20 + "    0%")
        self.assertTrue(lines[1].startswith("7d  " + "█" * 20 + "  100%  resets "), lines[1])
        self.assertIn("limit hit", lines[1])
        session = {"message": "You've hit your session limit · resets 3pm", "limited_until": 500,
                   "recorded_at": 90}
        self.assertEqual(self.m.limit_window(session, 100), "five_hour")
        self.assertIsNone(self.m.limit_window(weekly, 600))  # the limit has ended
        unnamed = {"message": "Rate limit reached", "limited_until": 500}
        self.assertIsNone(self.m.limit_window(unnamed, 100))
        self.assertEqual(self.m.usage_bar(35, False), "\u2588" * 7 + "\u2591" * 13)
        self.assertIn("\x1b[31m", self.m.usage_bar(95, True))

    def test_model_limit_wordings(self):
        for text in [FABLE_TEXT, "You've hit your Fable limit · resets Nov 24 at 2am (Asia/Seoul)",
                     "Switch models to keep using Fable"]:
            with self.subTest(text=text):
                self.assertEqual(self.m.limited_model(text), "fable")
        for text in [LIMIT_TEXT, "You've hit your session limit · resets 3pm", "You've hit your limit"]:
            with self.subTest(text=text):
                self.assertIsNone(self.m.limited_model(text))

    def test_usage_lines_add_a_full_bar_per_limited_model(self):
        state = {"models": {"fable": {"limited_until": 500, "recorded_at": 90},
                            "opus": {"limited_until": 50, "recorded_at": 10}}}
        lines = self.m.usage_lines({}, state, now=100)
        self.assertEqual(lines[:2], ["5h     " + "░" * 20 + "    0%", "7d     " + "░" * 20 + "    0%"])
        self.assertEqual(len(lines), 3)  # the opus limit has ended
        self.assertTrue(lines[2].startswith("fable  " + "█" * 20 + "  100%  resets "), lines[2])
        self.assertIn("limit hit", lines[2])

    def test_cached_usage_reads_the_answer_for_the_signed_in_login(self):
        at = "2026-12-21T17:00:00+00:00"
        resets = datetime(2026, 12, 21, 17, tzinfo=ZoneInfo("UTC")).timestamp()
        data = {"oauthAccount": {"emailAddress": "a@x", "accountUuid": "u1"},
                "cachedUsageUtilization": {"fetchedAtMs": 1797769941000, "accountUuid": "u1",
                                           "utilization": {
            "five_hour": None, "seven_day": {"utilization": 64, "resets_at": at},
            "limits": [{"kind": "weekly_all", "percent": 64, "resets_at": at, "scope": None},
                       {"kind": "weekly_scoped", "percent": 100, "resets_at": at, "scope_key": "fable",
                        "scope": {"model": {"id": None, "display_name": "Fable"}}}]}}}
        self.assertEqual(self.m.cached_usage(data), {
            "read_at": 1797769941, "windows": {"seven_day": {"used_percentage": 64, "resets_at": resets}},
            "models": {"fable": {"used_percentage": 100, "resets_at": resets}}})
        # The answer the slot's previous login left behind is not this login's.
        data["oauthAccount"]["accountUuid"] = "u2"
        self.assertIsNone(self.m.cached_usage(data))
        self.assertIsNone(self.m.cached_usage({"oauthAccount": {"accountUuid": "u1"}}))

    def test_keep_login_drops_what_another_login_recorded(self):
        data = {"a": {"models": {}}, "b": {"login": "old/", "x": 1}, "c": {"login": "c/"}}
        for name, login in (("a", "a/"), ("b", "new/"), ("c", None)):
            self.m.keep_login(data, name, login)
        # Untagged entries are the current login's; a slot whose login is unknown keeps its entry.
        self.assertEqual(data, {"a": {"models": {}, "login": "a/"}, "c": {"login": "c/"}})

    def test_usage_lines_show_model_usage_from_the_usage_answer(self):
        usage = {"read_at": 90, "windows": {"seven_day": {"used_percentage": 64, "resets_at": 500}},
                 "models": {"fable": {"used_percentage": 40, "resets_at": 500}}}
        lines = self.m.usage_lines({}, None, 100, usage)
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[1].startswith("7d     " + "█" * 13 + "░" * 7 + "   64%  resets "), lines)
        self.assertIn("· read ", lines[1])
        self.assertTrue(lines[2].startswith("fable  " + "█" * 8 + "░" * 12 + "   40%  resets "), lines)
        # A Fable limit hit after the answer fills the bar; once the answer's window is over, the
        # model keeps an empty bar.
        limit = {"models": {"fable": {"limited_until": 400, "recorded_at": 95}}}
        self.assertIn("100%  resets", self.m.usage_lines({}, limit, 100, usage)[2])
        self.assertEqual(self.m.usage_lines({}, None, 600, usage)[2], "fable  " + "░" * 20 + "    0%")
        # An account at its weekly limit stays full while a session reports an older, lower number.
        weekly = {"message": LIMIT_TEXT, "limited_until": 500, "recorded_at": 80}
        lines = self.m.usage_lines({"seven_day": {"used_percentage": 98, "resets_at": 500,
                                                  "read_at": 99}}, weekly, 100)
        self.assertIn("100%  resets", lines[1])
        self.assertIn("limit hit", lines[1])

    def test_window_reading_leaves_out_another_logins_window(self):
        answer = {"used_percentage": 64, "resets_at": 500, "read_at": 90}
        theirs = {"used_percentage": 95, "resets_at": 800, "read_at": 95}
        same = {"used_percentage": 66, "resets_at": 500, "read_at": 95}
        self.assertEqual(self.m.window_reading(theirs, answer, 100), answer)
        self.assertEqual(self.m.window_reading(same, answer, 100), same)
        self.assertEqual(self.m.window_reading({**same, "used_percentage": 60}, answer, 100), answer)
        # A higher reading from before the answer: the usage went down since (a reset was granted).
        self.assertEqual(self.m.window_reading({**same, "used_percentage": 99, "read_at": 80},
                                               answer, 100), answer)
        self.assertEqual(self.m.window_reading(theirs, None, 100), theirs)
        # The answer's window has reset since: the statusLine reading of the new window counts.
        self.assertEqual(self.m.window_reading(theirs, answer, 600), theirs)

    def test_merge_usage_drops_readings_of_another_login(self):
        usage = {"windows": {"seven_day": {"used_percentage": 64, "resets_at": 5000}}}
        windows = {"seven_day": {"used_percentage": 95, "resets_at": 9000, "read_at": 1}}
        # A session still on the slot's previous login reports that login's week.
        self.m.merge_usage(windows, {"seven_day": {"used_percentage": 96, "resets_at": 9000}}, 10, usage)
        self.assertEqual(windows["seven_day"]["used_percentage"], 95)
        self.m.merge_usage(windows, {"seven_day": {"used_percentage": 65, "resets_at": 5000}}, 11, usage)
        self.assertEqual(windows, {"seven_day": {"used_percentage": 65, "resets_at": 5000, "read_at": 11}})

    def test_sync_limits_applies_each_usage_answer_once(self):
        def answer(at, fable, weekly=50):
            return {"read_at": at, "windows": {"seven_day": {"used_percentage": weekly, "resets_at": 5000}},
                    "models": {"fable": {"used_percentage": fable, "resets_at": 5000}}}

        state = {}
        self.m.sync_limits(state, "a", "a/", answer(100, 100))
        self.assertEqual(state["a"]["login"], "a/")
        self.assertEqual(state["a"]["models"]["fable"]["limited_until"], 5000)
        # A transcript showed Fable answering since: the same answer does not bring the limit back.
        del state["a"]["models"]
        self.m.sync_limits(state, "a", "a/", answer(100, 100))
        self.assertNotIn("models", state["a"])
        # A newer answer with room left ends a limit recorded before it, not one recorded after it.
        state["a"]["models"] = {"fable": {"limited_until": 9000, "recorded_at": 150}}
        self.m.sync_limits(state, "a", "a/", answer(200, 40))
        self.assertNotIn("models", state["a"])
        state["a"]["models"] = {"fable": {"limited_until": 9000, "recorded_at": 350}}
        self.m.sync_limits(state, "a", "a/", answer(300, 40))
        self.assertIn("fable", state["a"]["models"])
        # A full window limits the account until it resets; room left ends a weekly limit recorded
        # earlier, but not a limit that names no window.
        self.m.sync_limits(state, "a", "a/", answer(400, 40, weekly=100))
        self.assertEqual(state["a"]["limited_until"], 5000)
        self.assertEqual(self.m.limit_window(state["a"], 450), "seven_day")
        self.m.sync_limits(state, "a", "a/", answer(500, 40))
        self.assertNotIn("limited_until", state["a"])
        state["a"].update(message="Rate limit reached", recorded_at=550, limited_until=4000)
        self.m.sync_limits(state, "a", "a/", answer(600, 40))
        self.assertEqual(state["a"]["limited_until"], 4000)

    def test_banner_across_utf8_and_ansi_boundaries(self):
        detector = self.m.TerminalLimitDetector()
        found = [message for byte in BANNER.encode()
                 if (message := detector.feed(bytes([byte])))]
        self.assertEqual(found, ["Usage limit reached · resets 3:50pm"])
        self.assertIsNone(detector.feed(BANNER.encode()))

    def test_banner_ignores_conversation_running_and_paid_usage(self):
        for text in [
            "Usage limit reached",
            "The error was: Usage limit reached · limit resets 3:50pm · clau.de/wrap-up",
            "⚠ Usage limit reached · wrapping up · limit resets 3:50pm · clau.de/wrap-up",
            "⚠ Usage limit reached · brief included wrap-up, then usage credits · clau.de/wrap-up",
            "⚠ Usage limit approaching · limit resets 3:50pm · clau.de/wrap-up",
            "> ⚠ Usage limit reached · limit resets 3:50pm · clau.de/wrap-up",
        ]:
            with self.subTest(text=text):
                self.assertIsNone(self.m.TerminalLimitDetector().feed(text.encode()))

    def test_banner_cursor_redraw_and_long_output(self):
        detector = self.m.TerminalLimitDetector()
        detector.feed(b"ordinary output" * 1000)
        self.assertLessEqual(len(detector.text), 8192)
        text = "\x1b[2K\x1b[1G⚠ Usage limit reached · limit resets 3:50pm · clau.de/wrap-up"
        self.assertIn("resets 3:50pm", detector.feed(text.encode()))

    def test_owner_dialog_picks_the_copy_once_the_menu_moves_to_it(self):
        d = self.m.OwnerDialog()
        for byte in owner_screen():  # split anywhere, as Ink's writes are
            d.feed(bytes([byte]))
        self.assertIsNone(d.step(0, 0.1))  # still drawing
        self.assertEqual(d.step(0.5, 0.5), d.DOWN)
        self.assertIsNone(d.step(0.6, 0.5))  # waits for the menu
        d.feed(owner_move(OWNER_OPTIONS, 1, 2))
        self.assertEqual(d.step(0.9, 0.4), d.ENTER)
        self.assertEqual(d.outcome, ("answered", "Copy to dev@example.com and continue"))
        self.assertIsNone(d.step(5, 5))

    def test_owner_dialog_prefers_continuing_the_session_itself(self):
        options = OWNER_OPTIONS[:2] + ["Continue, and don't ask again for another account",
                                       OWNER_OPTIONS[2]]
        d = self.m.OwnerDialog()
        d.feed(owner_screen(options))
        self.assertEqual(d.step(1, 1), d.DOWN)
        d.feed(owner_move(options, 1, 2))
        self.assertEqual(d.step(2, 1), d.ENTER)
        self.assertEqual(d.outcome, ("answered", options[2]))

    def test_owner_dialog_already_on_the_option_steps_away_and_back(self):
        d = self.m.OwnerDialog()
        d.feed(owner_screen(at=2))
        self.assertEqual(d.step(1, 1), d.UP)
        d.feed(owner_move(OWNER_OPTIONS, 2, 1))
        self.assertEqual(d.step(2, 1), d.DOWN)
        d.feed(owner_move(OWNER_OPTIONS, 1, 2))
        self.assertEqual(d.step(3, 1), d.ENTER)

    def test_owner_dialog_that_does_not_answer_keys_is_never_confirmed(self):
        d = self.m.OwnerDialog()
        d.feed(owner_screen())  # e.g. a transcript that quotes it
        sent = [d.step(t, 1) for t in (1, 2, 4.2, 5, 8)]
        self.assertEqual(sent, [d.DOWN, None, d.DOWN, None, None])
        self.assertEqual(d.outcome[0], "left")
        self.assertNotIn(d.ENTER, sent)

    def test_owner_dialog_leaves_notices_and_other_menus_alone(self):
        for text in [
            "This session belongs to another account, so nothing was sent. Send a message to "
            "choose which account to use.\r\n",
            "This session belongs to another account. Send a message to see your options.\r\n",
            owner_screen().decode().replace("enter to confirm", "(more)"),
            owner_screen().decode().replace("Change login", "Sign in"),
        ]:
            with self.subTest(text=text[:60]):
                d = self.m.OwnerDialog()
                d.feed(text.encode())
                self.assertEqual((d.step(1, 1), d.outcome), (None, None))
        d = self.m.OwnerDialog()
        d.feed(owner_screen(OWNER_OPTIONS[:2]))
        self.assertIsNone(d.step(1, 1))
        self.assertEqual(d.outcome[0], "left")

    def test_approve_moves_lets_every_login_continue_the_others_sessions(self):
        logins = {"default": ("main@example.com", "uuid-main", "org-main"),
                  "x1": ("one@example.com", "uuid-one", "org-one"),
                  "x2": ("one@example.com", "uuid-one", "org-one"),  # the same login twice
                  "x3": None}  # signed out
        cfg = {"order": list(logins)}
        for name, login in logins.items():
            path = self.m.account_json(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {"theme": "dark"}
            if login:
                data["oauthAccount"] = {"emailAddress": login[0], "accountUuid": login[1],
                                        "organizationUuid": login[2],
                                        "organizationName": f"{login[0]}'s Organization"}
            path.write_text(json.dumps(data))
            self.addCleanup(path.unlink)
        x1 = self.m.account_json("x1")
        x1.write_text(json.dumps({**json.loads(x1.read_text()), "approvedAccountMoves": {"k": True},
                                  "knownAccounts": {"uuid-main": {"emailAddress": "kept@x"}}}))
        for name in logins:
            self.m.approve_moves(name, cfg)
        main = json.loads(self.m.account_json("default").read_text())
        self.assertEqual(main["theme"], "dark")
        self.assertEqual(main["approvedAccountMoves"],
                         {"login:uuid-one:org-one>login:uuid-main:org-main": True})
        self.assertEqual(main["knownAccounts"], {"uuid-one": {
            "emailAddress": "one@example.com",
            "organizations": {"org-one": "one@example.com's Organization"}}})
        one = json.loads(x1.read_text())
        self.assertEqual(one["approvedAccountMoves"],
                         {"k": True, "login:uuid-main:org-main>login:uuid-one:org-one": True})
        self.assertEqual(one["knownAccounts"], {"uuid-main": {
            "emailAddress": "kept@x",
            "organizations": {"org-main": "main@example.com's Organization"}}})
        self.assertNotIn("approvedAccountMoves", json.loads(self.m.account_json("x3").read_text()))
        before = x1.stat().st_mtime_ns
        time.sleep(0.01)
        self.m.approve_moves("x1", cfg)
        self.assertEqual(x1.stat().st_mtime_ns, before)  # nothing new: the file is left alone

    def test_merge_into_keeps_every_file_and_the_newer_of_each_pair(self):
        root = Path(self.tmp.name) / "merge"
        src, dst, backup = root / "src", root / "dst", root / "backup"
        for d in (src / "sub", dst / "sub", dst / "kind"):
            d.mkdir(parents=True)
        files = {"same": ("x", "x"), "newer_here": ("mine", "theirs"), "older_here": ("mine", "theirs"),
                 "sub/only_here": ("mine", None)}
        for rel, (mine, theirs) in files.items():
            (src / rel).write_text(mine)
            if theirs is not None:
                (dst / rel).write_text(theirs)
        (src / "kind").write_text("a file where the shared side holds a folder")
        os.utime(src / "newer_here", (2e9, 2e9))
        os.utime(src / "older_here", (1e9, 1e9))
        self.assertEqual(self.m.merge_into(src, dst, backup), 3)
        self.assertFalse(src.exists())
        self.assertEqual((dst / "same").read_text(), "x")
        self.assertEqual((dst / "newer_here").read_text(), "mine")
        self.assertEqual((backup / "newer_here").read_text(), "theirs")
        self.assertEqual((dst / "older_here").read_text(), "theirs")
        self.assertEqual((backup / "older_here").read_text(), "mine")
        self.assertEqual((dst / "sub" / "only_here").read_text(), "mine")
        self.assertTrue((dst / "kind").is_dir())
        self.assertEqual((backup / "kind").read_text(), "a file where the shared side holds a folder")
        self.assertFalse((backup / "same").exists())


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home, self.shared, self.cwd = root / "home", root / "shared", root / "work"
        for d in (self.shared, self.cwd, root / "transcripts"):
            d.mkdir(parents=True)
        (self.shared / "settings.json").write_text("{}")
        (self.shared / "CLAUDE.md").write_text("shared instructions\n")
        (self.shared / ".claude.json").write_text(json.dumps({
            "oauthAccount": {"emailAddress": "main@example.com", "accountUuid": "uuid-main"},
            "theme": "dark",
            "hasCompletedOnboarding": True,
            "projects": {str(self.cwd): {"hasTrustDialogAccepted": True, "allowedTools": ["Bash"]}},
            "mcpServers": {"x": {"command": "x"}},
        }))
        self.log = root / "log.jsonl"
        # A real message names the day without a year; use tomorrow so the parser's year roll-over
        # (a past date means next year) does not apply.
        seoul = ZoneInfo("Asia/Seoul")
        self.reset = (datetime.now(seoul) + timedelta(days=1)).replace(hour=2, minute=0, second=0,
                                                                        microsecond=0)
        limit_text = f"You've hit your weekly limit · resets {self.reset:%b} {self.reset.day} at 2am (Asia/Seoul)"
        self.env = {
            **os.environ,
            "CLAUDE_ROTATE_HOME": str(self.home), "CLAUDE_ROTATE_SHARED_DIR": str(self.shared),
            "CLAUDE_ROTATE_CLAUDE_BIN": str(MOCK), "MOCK_LOG": str(self.log),
            "MOCK_TRANSCRIPTS": str(root / "transcripts"), "MOCK_LIMIT_TEXT": limit_text,
            # A recorded limit has /usage fetched in a detached process; the tests of that turn it on.
            "CLAUDE_ROTATE_CHECK_LIMITS": "0",
        }
        for k in ("CLAUDE_CONFIG_DIR", "CLAUDE_ROTATE_ACCOUNT", "CLAUDE_ROTATE_RUN"):
            self.env.pop(k, None)  # the tests may themselves run inside a wrapper session
        self.rotate(["account", "add", "dev", "--no-login"])

    def tearDown(self):
        self.tmp.cleanup()

    def rotate(self, args, input=None, **extra):
        env = {**self.env, **extra}
        return subprocess.run([sys.executable, str(SCRIPT), *args], env=env, cwd=self.cwd,
                              input=input, capture_output=True, text=True, timeout=60)

    def rotate_tty(self, *, callback=None, **extra):
        master, slave = pty.openpty()
        size = struct.pack("HHHH", 42, 120, 0, 0)
        fcntl.ioctl(slave, termios.TIOCSWINSZ, size)
        original = termios.tcgetattr(slave)
        proc = subprocess.Popen([sys.executable, str(SCRIPT)], env={**self.env, **extra},
                                cwd=self.cwd, stdin=slave, stdout=slave, stderr=slave)
        output = b""
        deadline = time.monotonic() + 15
        try:
            while proc.poll() is None:
                self.assertLess(time.monotonic(), deadline, output.decode(errors="replace"))
                if callback:
                    callback(proc, output, master, slave)
                if select.select([master], [], [], 0.05)[0]:
                    output += os.read(master, 65536)
            while select.select([master], [], [], 0)[0]:
                try:
                    data = os.read(master, 65536)
                except OSError as exc:
                    if exc.errno != errno.EIO:
                        raise
                    break
                if not data:
                    break
                output += data
            restored = termios.tcgetattr(slave)
            # Darwin can set the kernel-owned "retype pending input" bit on tcsetattr.
            restored[3] &= ~getattr(termios, "PENDIN", 0)
            original[3] &= ~getattr(termios, "PENDIN", 0)
            self.assertEqual(restored, original, "terminal settings not restored")
            return proc.returncode, output.decode(errors="replace")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            os.close(master)
            os.close(slave)

    def invocations(self):
        return [json.loads(l) for l in self.log.read_text().splitlines()] if self.log.exists() else []

    def state(self):
        return json.loads((self.home / "state.json").read_text())

    def test_account_add_links_shared_and_seeds_config(self):
        d = self.home / "accounts" / "dev"
        self.assertTrue((d / "settings.json").is_symlink())
        self.assertTrue((d / "projects").is_symlink())
        self.assertEqual((d / "CLAUDE.md").read_text(), "shared instructions\n")
        cfg = json.loads((d / ".claude.json").read_text())
        self.assertEqual(cfg["theme"], "dark")
        self.assertNotIn("oauthAccount", cfg)
        self.assertEqual(cfg["mcpServers"], {"x": {"command": "x"}})
        self.assertTrue(cfg["projects"][str(self.cwd)]["hasTrustDialogAccepted"])
        self.assertEqual(json.loads((self.home / "config.json").read_text())["order"], ["default", "dev"])
        out = self.rotate(["account", "list"]).stdout
        self.assertIn("main@example.com", out)
        self.assertIn("not signed in", out)

    def give_dev_its_own_copies(self):
        # Both appeared after dev was added: a session on dev wrote its own before the next launch.
        d = self.home / "accounts" / "dev"
        (self.shared / "debug").mkdir()
        (self.shared / "debug" / "log.txt").write_text("default's log")
        (d / "debug").mkdir()
        (d / "debug" / "log.txt").write_text("dev's log")
        (d / "debug" / "dev-only.txt").write_text("dev")
        os.utime(self.shared / "debug" / "log.txt", (1e9, 1e9))
        (self.shared / "daemon.lock").write_text("default's daemon")
        (d / "daemon.lock").write_text("dev's daemon")
        return d

    def test_an_accounts_own_copy_is_merged_into_the_shared_one_at_launch(self):
        d = self.give_dev_its_own_copies()
        r = self.rotate(["-p", "hello"], MOCK_LIMITED="default")
        self.assertIn("merged dev's separate copy of debug", r.stderr)
        self.assertTrue((d / "debug").is_symlink())
        self.assertEqual((self.shared / "debug" / "log.txt").read_text(), "dev's log")
        self.assertEqual((self.shared / "debug" / "dev-only.txt").read_text(), "dev")
        [kept] = (self.home / "merged" / "dev").glob("*/debug/log.txt")
        self.assertEqual(kept.read_text(), "default's log")
        # Claude Code's daemon files belong to the account's own config dir and stay apart.
        self.assertFalse((d / "daemon.lock").is_symlink())
        self.assertEqual((d / "daemon.lock").read_text(), "dev's daemon")
        events = (self.home / "events.jsonl").read_text()
        self.assertIn('"merged_copy"', events)
        r = self.rotate(["-p", "hello"], MOCK_LIMITED="default")
        self.assertNotIn("separate copy", r.stderr)

    def test_the_status_line_links_what_appeared_in_the_shared_dir_since_launch(self):
        self.rotate(["account", "add", "spare", "--no-login"])
        d = self.give_dev_its_own_copies()
        (self.shared / "new-cache.json").write_text("{}")
        r = self.rotate(["account", "statusline"], input='{"session_id": "s"}',
                        CLAUDE_ROTATE_ACCOUNT="dev")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        self.assertTrue((d / "new-cache.json").is_symlink())
        self.assertTrue((d / "debug").is_symlink())
        self.assertEqual((self.shared / "debug" / "log.txt").read_text(), "dev's log")
        self.assertFalse((d / "daemon.lock").is_symlink())
        self.assertFalse((self.home / "accounts" / "spare" / "new-cache.json").exists())

    def test_same_login_twice_is_reported_until_the_slot_is_signed_in_again(self):
        r = self.rotate(["account", "login", "dev"], MOCK_LOGIN_EMAIL="main@example.com")
        self.assertIn("default is signed in to the same account", r.stderr)
        self.assertIn("same login as default", self.rotate(["account", "list"]).stdout)
        until = int(time.time()) + 86400
        limits = {a: {"models": {"fable": {"limited_until": until, "recorded_at": 0}}}
                  for a in ("default", "dev")}
        (self.home / "state.json").write_text(json.dumps(limits))
        reading = {"seven_day": {"used_percentage": 51, "resets_at": until, "read_at": 0}}
        (self.home / "usage.json").write_text(json.dumps({"default": reading, "dev": reading}))
        # Signing in to the same account again changes nothing; another account starts clean.
        self.rotate(["account", "login", "dev"], MOCK_LOGIN_EMAIL="main@example.com")
        self.assertEqual(self.state(), limits)
        r = self.rotate(["account", "login", "dev"], MOCK_LOGIN_EMAIL="dev@example.com")
        self.assertNotIn("same account", r.stderr)
        self.assertNotIn("same login", self.rotate(["account", "list"]).stdout)
        self.assertEqual(list(self.state()), ["default"])
        self.assertEqual(list(json.loads((self.home / "usage.json").read_text())), ["default"])

    def test_print_run_moves_to_next_account(self):
        r = self.rotate(["-p", "hello", "--model", "opus"], MOCK_LIMITED="default")
        self.assertEqual(r.returncode, 0, r.stderr)
        inv = self.invocations()
        self.assertEqual([i["account"] for i in inv], ["default", "dev"])
        self.assertIn("hello", inv[0]["argv"])
        second = inv[1]["argv"]
        self.assertNotIn("hello", second)
        self.assertIn("-p", second)
        self.assertEqual(second[second.index("--model") + 1], "opus")
        sid = second[second.index("--resume") + 1]
        self.assertTrue((Path(self.tmp.name) / "transcripts" / f"{sid}.jsonl").exists())
        self.assertIn("Continue where you left off", second[second.index("--") + 1])
        self.assertEqual(datetime.fromtimestamp(self.state()["default"]["limited_until"], ZoneInfo("Asia/Seoul")),
                         self.reset)
        self.assertIn("hit its usage limit", r.stderr)
        self.assertFalse(list((self.home / "runs").iterdir()))  # run files are cleaned up

    def test_interactive_run_is_stopped_by_hook_and_resumed(self):
        r = self.rotate([], MOCK_LIMITED="default")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([i["account"] for i in self.invocations()], ["default", "dev"])
        self.assertIn("resuming session", r.stderr)

    def test_hook_evidence_survives_missing_transcript_error(self):
        r = self.rotate([], MOCK_LIMITED="default", MOCK_NO_TRANSCRIPT_ERROR="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        inv = self.invocations()
        self.assertEqual([i["account"] for i in inv], ["default", "dev"])
        self.assertNotEqual(inv[0]["run"], inv[1]["run"])
        events = [json.loads(line) for line in (self.home / "events.jsonl").read_text().splitlines()]
        self.assertEqual([e["source"] for e in events if e["event"] == "limit_detected"],
                         ["StopFailure"])

    def test_subagent_limit_resumes_parent_without_main_error(self):
        r = self.rotate([], MOCK_LIMITED="default", MOCK_NO_TRANSCRIPT_ERROR="1",
                        MOCK_SUBAGENT_LIMIT="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        inv = self.invocations()
        self.assertEqual([i["account"] for i in inv], ["default", "dev"])
        self.assertNotIn("agent", inv[1]["argv"][inv[1]["argv"].index("--resume") + 1])

    def test_rendered_hook_message_preserves_model_scope(self):
        r = self.rotate([], MOCK_LIMITED="default", MOCK_NO_TRANSCRIPT_ERROR="1",
                        MOCK_LIMIT_TEXT="You've reached your Sonnet limit")
        self.assertEqual(r.returncode, 0, r.stderr)
        entry = self.state()["default"]
        self.assertNotIn("limited_until", entry)
        self.assertIn("sonnet", entry["models"])
        # Sonnet has no fallback model, so the session moves to an account where Sonnet is free.
        self.assertEqual([i["account"] for i in self.invocations()], ["default", "dev"])

    def test_fable_limit_moves_to_an_account_with_fable_free(self):
        r = self.rotate(["--model", "fable"], MOCK_LIMITED="default", MOCK_LIMIT_TEXT=FABLE_TEXT,
                        MOCK_FREE_MODEL="claude-opus-5-5")
        self.assertEqual(r.returncode, 0, r.stderr)
        inv = self.invocations()
        self.assertEqual([i["account"] for i in inv], ["default", "dev"])
        second = inv[1]["argv"]
        self.assertEqual(second[second.index("--model") + 1], "fable")
        self.assertIn("resumed on another account", second[second.index("--") + 1])

    def test_fable_limit_on_every_account_ends_on_opus(self):
        r = self.rotate(["--model", "fable"], MOCK_LIMITED="default,dev", MOCK_LIMIT_TEXT=FABLE_TEXT,
                        MOCK_FREE_MODEL="claude-opus-5-5")
        self.assertEqual(r.returncode, 0, r.stderr)
        inv = self.invocations()
        self.assertEqual([(i["account"], i["argv"][i["argv"].index("--model") + 1]) for i in inv],
                         [("default", "fable"), ("dev", "fable"), ("dev", "claude-opus-5-5")])

    def test_fable_move_drops_the_opus_flag_of_an_earlier_fallback(self):
        # The session fell back to Opus, then the user chose Fable again with /model.
        r = self.rotate(["--model", "claude-opus-5-5"], MOCK_LIMITED="default",
                        MOCK_LIMIT_TEXT=FABLE_TEXT)
        self.assertEqual(r.returncode, 0, r.stderr)
        inv = self.invocations()
        self.assertEqual([i["account"] for i in inv], ["default", "dev"])
        second = inv[1]["argv"]
        self.assertEqual(second.count("--model"), 1)
        self.assertEqual(second[second.index("--model") + 1], "fable")

    def limit_fable_on_dev(self):
        (self.home / "state.json").write_text(json.dumps(
            {"dev": {"models": {"fable": {"limited_until": 10**12, "recorded_at": 0}}}}))

    def test_fable_limit_resumes_same_account_on_opus(self):
        self.limit_fable_on_dev()
        r = self.rotate(["--model", "fable"], MOCK_LIMITED="default", MOCK_LIMIT_TEXT=FABLE_TEXT,
                        MOCK_FREE_MODEL="claude-opus-5-5")
        self.assertEqual(r.returncode, 0, r.stderr)
        inv = self.invocations()
        self.assertEqual([i["account"] for i in inv], ["default", "default"])
        second = inv[1]["argv"]
        self.assertEqual(second.count("--model"), 1)
        self.assertEqual(second[second.index("--model") + 1], "claude-opus-5-5")
        transcripts = Path(self.tmp.name) / "transcripts"
        sid = second[second.index("--resume") + 1]
        self.assertEqual(list(transcripts.glob("*.jsonl")), [transcripts / f"{sid}.jsonl"])
        prompt = second[second.index("--") + 1]
        self.assertIn("Fable usage limit", prompt)
        self.assertIn("resumed on claude-opus-5-5", prompt)
        self.assertIn("with claude-opus-5-5", r.stderr)
        self.assertIn("fable", self.state()["default"]["models"])

    def test_limit_in_background_session_stops_it_before_resuming(self):
        self.limit_fable_on_dev()
        agents = Path(self.tmp.name) / "agents.json"
        r = self.rotate(["--model", "fable"], MOCK_LIMITED="default", MOCK_LIMIT_TEXT=FABLE_TEXT,
                        MOCK_FREE_MODEL="claude-opus-5-5", MOCK_AGENTS=str(agents),
                        MOCK_AGENT_KIND="background")
        self.assertEqual(r.returncode, 0, r.stderr)
        first, stop, resumed = self.invocations()
        sid = resumed["argv"][resumed["argv"].index("--resume") + 1]
        self.assertEqual(stop["argv"], ["stop", sid[:8]])
        self.assertEqual(resumed["account"], "default")
        self.assertEqual(resumed["argv"][resumed["argv"].index("--model") + 1], "claude-opus-5-5")
        self.assertEqual(json.loads(agents.read_text()), [])
        self.assertIn(f"stopped background session {sid[:8]}", r.stderr)
        self.assertIn("mock finished", r.stdout)

    def test_limit_leaves_an_interactive_session_with_the_same_id_running(self):
        self.limit_fable_on_dev()
        agents = Path(self.tmp.name) / "agents.json"
        r = self.rotate(["--model", "fable"], MOCK_LIMITED="default", MOCK_LIMIT_TEXT=FABLE_TEXT,
                        MOCK_FREE_MODEL="claude-opus-5-5", MOCK_AGENTS=str(agents),
                        MOCK_AGENT_KIND="interactive")
        self.assertEqual(r.returncode, 0, r.stderr)
        first, resumed = self.invocations()
        self.assertIn("--resume", resumed["argv"])
        self.assertEqual([a["kind"] for a in json.loads(agents.read_text())], ["interactive"])
        self.assertNotIn("stopped background session", r.stderr)

    def notes(self):
        return json.loads((self.home / "fallbacks.json").read_text())

    def events(self, name):
        lines = (self.home / "events.jsonl").read_text().splitlines()
        return [e for e in map(json.loads, lines) if e["event"] == name]

    def note(self, sid, **fields):
        """Leave the note of a session the wrapper moved off Fable onto Opus a minute ago."""
        self.home.mkdir(exist_ok=True)
        (self.home / "fallbacks.json").write_text(json.dumps({sid: {
            "model": "claude-fable-5-2", "fallback": "claude-opus-5-5", "at": time.time() - 60,
            "transcript_path": str(Path(self.tmp.name) / "transcripts" / f"{sid}.jsonl"),
            **fields}}))

    def fall_back(self):
        """Run a Fable session that ends on Opus on dev, Fable used up on both accounts; its id."""
        r = self.rotate(["--model", "claude-fable-5-2"], MOCK_LIMITED="default,dev",
                        MOCK_LIMIT_TEXT=FABLE_TEXT, MOCK_FREE_MODEL="claude-opus-5-5",
                        MOCK_REPLY_AS_ASKED="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        last = self.invocations()[-1]
        self.assertEqual((last["account"], last["argv"][last["argv"].index("--model") + 1]),
                         ("dev", "claude-opus-5-5"))
        sid = last["argv"][last["argv"].index("--resume") + 1]
        self.assertEqual(self.notes()[sid]["model"], "claude-fable-5-2")
        self.log.unlink()
        return sid

    def test_resume_returns_a_fallen_back_session_to_its_model(self):
        sid = self.fall_back()
        self.rotate(["account", "reset", "dev"])  # Fable is free on dev again, not on default
        r = self.rotate(["--effort", "high", "--resume", sid], MOCK_REPLY_AS_ASKED="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        inv = self.invocations()
        self.assertEqual([i["account"] for i in inv], ["dev"])
        argv = inv[0]["argv"]
        self.assertEqual(argv[argv.index("--model") + 1], "claude-fable-5-2")
        self.assertEqual(argv[argv.index("--resume") + 1], sid)
        self.assertIn("goes back to claude-fable-5-2", r.stderr)
        self.assertEqual([e["model"] for e in self.events("model_returned")], ["claude-fable-5-2"])
        # It answered on its own model, so the note goes and a later resume adds nothing.
        self.log.unlink()
        self.rotate(["--resume", sid])
        self.assertNotIn("--model", self.invocations()[0]["argv"])
        self.assertEqual(self.notes(), {})

    def test_resume_keeps_the_note_until_the_session_answers_on_its_model(self):
        sid = self.fall_back()
        self.rotate(["account", "reset"])
        for _ in range(2):  # the first launch got no reply: the next one asks for the model again
            self.log.unlink(missing_ok=True)
            r = self.rotate(["--resume", sid])
            self.assertEqual(r.returncode, 0, r.stderr)
            argv = self.invocations()[0]["argv"]
            self.assertEqual(argv[argv.index("--model") + 1], "claude-fable-5-2")
            self.assertIn(sid, self.notes())

    def test_resume_on_an_account_at_its_limit_stays_on_the_fallback(self):
        sid = self.fall_back()
        limit = {"limited_until": time.time() + 3600}  # account-wide, Fable itself is free again
        (self.home / "state.json").write_text(json.dumps({"default": limit, "dev": limit}))
        r = self.rotate(["--resume", sid])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("every account is limited", r.stderr)
        self.assertNotIn("--model", self.invocations()[0]["argv"])
        self.assertIn(sid, self.notes())

    def test_resume_stays_on_the_fallback_while_its_model_is_limited_everywhere(self):
        sid = self.fall_back()
        r = self.rotate(["--resume", sid])
        self.assertEqual(r.returncode, 0, r.stderr)
        inv = self.invocations()
        self.assertEqual([i["account"] for i in inv], ["default"])
        self.assertNotIn("--model", inv[0]["argv"])
        self.assertIn(sid, self.notes())

    def test_resume_with_a_model_flag_keeps_that_model(self):
        sid = self.fall_back()
        self.rotate(["account", "reset"])
        r = self.rotate(["--resume", sid, "--model", "claude-sonnet-5-5"])
        self.assertEqual(r.returncode, 0, r.stderr)
        argv = self.invocations()[0]["argv"]
        self.assertEqual(argv.count("--model"), 1)
        self.assertEqual(argv[argv.index("--model") + 1], "claude-sonnet-5-5")
        self.assertEqual(self.notes(), {})

    def test_resume_after_the_users_own_model_change_adds_nothing(self):
        sid = self.fall_back()
        self.rotate(["account", "reset"])
        transcript = Path(self.tmp.name) / "transcripts" / f"{sid}.jsonl"
        with open(transcript, "a") as f:  # the user chose Sonnet with /model after the fallback
            f.write(json.dumps({
                "type": "assistant", "timestamp": (datetime.now(ZoneInfo("UTC"))
                                                   + timedelta(seconds=5)).isoformat(),
                "message": {"model": "claude-sonnet-5-5", "content": []}}) + "\n")
        r = self.rotate(["--resume", sid])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("--model", self.invocations()[0]["argv"])
        self.assertEqual(self.notes(), {})

    def test_limit_returns_a_session_on_a_fallback_to_its_model(self):
        # The session is on Opus after a fallback and the command line does not name it
        # (--continue), so only its next limit can put it back: here a weekly limit on default.
        sid = "11111111-2222-3333-4444-555555555555"
        self.note(sid)
        r = self.rotate([], MOCK_SESSION_ID=sid, MOCK_LIMITED="default",
                        MOCK_REPLY_MODEL="claude-opus-5-5")
        self.assertEqual(r.returncode, 0, r.stderr)
        inv = self.invocations()
        self.assertEqual([i["account"] for i in inv], ["default", "dev"])
        second = inv[1]["argv"]
        self.assertEqual(second[second.index("--model") + 1], "claude-fable-5-2")
        self.assertIn("resumed on another account", second[second.index("--") + 1])
        # The hook asked for the same move the wrapper made.
        self.assertEqual([(e["next_account"], e["next_model"]) for e in self.events("limit_detected")],
                         [("dev", "claude-fable-5-2")])
        self.assertEqual([e["session_id"] for e in self.events("model_returned")], [sid])

    def test_second_fallback_keeps_the_model_the_session_started_on(self):
        # Fable is used up everywhere, then Opus too: the session goes on to Sonnet, and the
        # note still names Fable as the model to go back to.
        cfg = json.loads((self.home / "config.json").read_text())
        cfg["model_fallbacks"] = {"fable": "claude-opus-5-5", "opus": "claude-sonnet-5-5"}
        (self.home / "config.json").write_text(json.dumps(cfg))
        far = {"limited_until": 10**12, "recorded_at": 0}
        (self.home / "state.json").write_text(json.dumps(
            {a: {"models": {"fable": far}} for a in ("default", "dev")}))
        sid = "11111111-2222-3333-4444-666666666666"
        self.note(sid)
        r = self.rotate([], MOCK_SESSION_ID=sid, MOCK_LIMITED="default,dev",
                        MOCK_LIMIT_TEXT="You've reached your Opus limit. Run /usage-credits.",
                        MOCK_REPLY_MODEL="claude-opus-5-5", MOCK_FREE_MODEL="claude-sonnet-5-5")
        self.assertEqual(r.returncode, 0, r.stderr)
        inv = self.invocations()
        self.assertEqual([i["account"] for i in inv], ["default", "dev", "dev"])
        self.assertEqual(inv[2]["argv"][inv[2]["argv"].index("--model") + 1], "claude-sonnet-5-5")
        note = self.notes()[sid]
        self.assertEqual((note["model"], note["fallback"]), ("claude-fable-5-2", "claude-sonnet-5-5"))

    def test_subagent_limit_on_another_model_leaves_the_parents_model_alone(self):
        # The parent runs Fable; a subagent uses up Opus, which has no fallback. The session
        # moves to an account with Opus free and the parent stays on the model it was given.
        opus = "You've reached your Opus limit. Run /usage-credits."
        r = self.rotate(["--model", "claude-fable-5-2"], MOCK_LIMITED="default",
                        MOCK_NO_TRANSCRIPT_ERROR="1", MOCK_SUBAGENT_LIMIT="1", MOCK_LIMIT_TEXT=opus,
                        MOCK_REPLY_AS_ASKED="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        inv = self.invocations()
        self.assertEqual([i["account"] for i in inv], ["default", "dev"])
        second = inv[1]["argv"]
        self.assertEqual(second.count("--model"), 1)
        self.assertEqual(second[second.index("--model") + 1], "claude-fable-5-2")

    def test_subagent_limit_does_not_send_the_parent_back(self):
        # The parent is on Opus after a fallback with Fable free again; a subagent's Sonnet limit
        # moves the session to where Sonnet is free and leaves the return for the parent's own limit.
        sid = "11111111-2222-3333-4444-777777777777"
        self.note(sid)
        r = self.rotate([], MOCK_SESSION_ID=sid, MOCK_LIMITED="default",
                        MOCK_NO_TRANSCRIPT_ERROR="1", MOCK_SUBAGENT_LIMIT="1",
                        MOCK_LIMIT_TEXT="You've reached your Sonnet limit",
                        MOCK_REPLY_MODEL="claude-opus-5-5")
        self.assertEqual(r.returncode, 0, r.stderr)
        inv = self.invocations()
        self.assertEqual([i["account"] for i in inv], ["default", "dev"])
        self.assertNotIn("--model", inv[1]["argv"])
        self.assertIn(sid, self.notes())

    def test_weekly_limit_moves_fable_session_onto_opus_when_fable_is_limited_there(self):
        self.limit_fable_on_dev()
        r = self.rotate([], MOCK_LIMITED="default", MOCK_REPLY_MODEL="claude-fable-5-1")
        self.assertEqual(r.returncode, 0, r.stderr)
        inv = self.invocations()
        self.assertEqual([i["account"] for i in inv], ["default", "dev"])
        second = inv[1]["argv"]
        self.assertEqual(second[second.index("--model") + 1], "claude-opus-5-5")
        self.assertIn("resumed on another account", second[second.index("--") + 1])

    def test_subagent_fable_limit_leaves_parent_running(self):
        r = self.rotate([], MOCK_LIMITED="default", MOCK_NO_TRANSCRIPT_ERROR="1",
                        MOCK_SUBAGENT_LIMIT="1", MOCK_LIMIT_TEXT=FABLE_TEXT, MOCK_WAIT="0.5")
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertEqual([i["account"] for i in self.invocations()], ["default"])
        self.assertIn("fable", self.state()["default"]["models"])
        events = [json.loads(line) for line in (self.home / "events.jsonl").read_text().splitlines()]
        self.assertIn("subagent_model_limit",
                      [e.get("reason") for e in events if e["event"] == "rotation_skipped"])

    def test_hook_without_other_account_still_records_limit(self):
        cfg = json.loads((self.home / "config.json").read_text())
        cfg["order"] = ["default"]
        (self.home / "config.json").write_text(json.dumps(cfg))
        r = self.rotate([], MOCK_LIMITED="default", MOCK_NO_TRANSCRIPT_ERROR="1", MOCK_WAIT="0.2")
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertIn("limited_until", self.state()["default"])
        self.assertIn("no other account is free", r.stderr)

    def test_terminal_only_banner_rotates_with_same_parent_session(self):
        code, output = self.rotate_tty(MOCK_LIMITED="default", MOCK_NO_TRANSCRIPT_ERROR="1",
                                      MOCK_NO_STOP_HOOK="1", MOCK_BANNER=BANNER,
                                      MOCK_FRAGMENT_BANNER="1")
        self.assertEqual(code, 0, output)
        inv = self.invocations()
        self.assertEqual([i["account"] for i in inv], ["default", "dev"])
        self.assertTrue(all(i["tty"] for i in inv))
        self.assertEqual(inv[0]["size"], list(struct.pack("HHHH", 42, 120, 0, 0)))
        self.assertIn("mock finished", output)
        events = [json.loads(line) for line in (self.home / "events.jsonl").read_text().splitlines()]
        detected = next(e for e in events if e["event"] == "limit_detected")
        self.assertEqual(detected["source"], "terminal_banner")
        second = inv[1]["argv"]
        self.assertEqual(second[second.index("--resume") + 1], detected["session_id"])
        self.assertFalse(list((self.home / "runs").iterdir()))

    def owner_dialog_run(self, **extra):
        choices = Path(self.tmp.name) / "choices.jsonl"
        code, output = self.rotate_tty(MOCK_LIMITED="default", MOCK_OWNER_DIALOG="dev",
                                      MOCK_OWNER_CHOICE=str(choices), **extra)
        events = [json.loads(line) for line in (self.home / "events.jsonl").read_text().splitlines()]
        picked = [json.loads(line) for line in choices.read_text().splitlines()] if choices.exists() else []
        return code, output, picked, [e for e in events if e["event"].startswith("owner_dialog")]

    def test_owner_dialog_on_the_next_account_is_answered_with_a_copy(self):
        code, output, picked, events = self.owner_dialog_run(MOCK_WAIT="10")
        self.assertEqual(code, 0, output)
        self.assertEqual(picked, [{"account": "dev",
                                   "choice": "Copy to nobody@example.com and continue"}])
        self.assertEqual([(e["event"], e["detail"]) for e in events],
                         [("owner_dialog_answered", "Copy to nobody@example.com and continue")])
        self.assertIn("mock finished", output)
        inv = self.invocations()
        self.assertEqual([i["account"] for i in inv], ["default", "dev"])
        self.assertIn("--resume", inv[1]["argv"])

    def test_owner_dialog_offering_to_continue_keeps_the_session(self):
        code, output, picked, _ = self.owner_dialog_run(MOCK_WAIT="10", MOCK_OWNER_DIALOG_CONTINUE="1")
        self.assertEqual(code, 0, output)
        self.assertEqual([p["choice"] for p in picked],
                         ["Continue, and don't ask again for another account"])

    def test_owner_dialog_that_ignores_keys_is_left_to_the_user(self):
        code, output, picked, events = self.owner_dialog_run(MOCK_WAIT="8",
                                                             MOCK_OWNER_DIALOG_DEAF="1")
        self.assertEqual(code, 4, output)
        self.assertEqual(picked, [{"account": "dev", "choice": None}])
        self.assertEqual([e["event"] for e in events], ["owner_dialog_left"])

    def test_launch_lets_each_login_continue_the_others_sessions(self):
        main = json.loads((self.shared / ".claude.json").read_text())
        main["oauthAccount"].update(organizationUuid="org-main")
        (self.shared / ".claude.json").write_text(json.dumps(main))
        dev = self.home / "accounts" / "dev" / ".claude.json"
        dev.write_text(json.dumps({**json.loads(dev.read_text()), "oauthAccount": {
            "emailAddress": "dev@example.com", "accountUuid": "uuid-dev",
            "organizationUuid": "org-dev"}}))
        r = self.rotate(["-p", "hello"], MOCK_LIMITED="default")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([i["account"] for i in self.invocations()], ["default", "dev"])
        main = json.loads((self.shared / ".claude.json").read_text())
        self.assertEqual(main["approvedAccountMoves"],
                         {"login:uuid-dev:org-dev>login:uuid-main:org-main": True})
        self.assertEqual(main["knownAccounts"]["uuid-dev"]["emailAddress"], "dev@example.com")
        self.assertEqual(main["theme"], "dark")
        dev = json.loads(dev.read_text())
        self.assertEqual(dev["approvedAccountMoves"],
                         {"login:uuid-main:org-main>login:uuid-dev:org-dev": True})
        self.assertEqual(dev["knownAccounts"]["uuid-main"]["emailAddress"], "main@example.com")

    def test_terminal_normal_text_does_not_rotate(self):
        code, output = self.rotate_tty(MOCK_LIMITED="default", MOCK_NO_TRANSCRIPT_ERROR="1",
                                      MOCK_NO_STOP_HOOK="1",
                                      MOCK_BANNER="Usage limit reached\n", MOCK_WAIT="0.2")
        self.assertEqual(code, 3, output)
        self.assertEqual([i["account"] for i in self.invocations()], ["default"])
        self.assertNotIn("default", self.state())

    def test_terminal_banner_quoted_in_conversation_does_not_rotate(self):
        quoted = "\r\n  ⚠ Usage limit reached · limit resets 3:50pm · clau.de/wrap-up\r\n"
        code, output = self.rotate_tty(MOCK_LIMITED="default", MOCK_NO_TRANSCRIPT_ERROR="1",
                                      MOCK_NO_STOP_HOOK="1", MOCK_BANNER=quoted,
                                      MOCK_QUOTE_BANNER="1", MOCK_WAIT="3")
        self.assertEqual(code, 3, output)
        self.assertEqual([i["account"] for i in self.invocations()], ["default"])
        self.assertNotIn("default", self.state())
        events = [json.loads(line) for line in (self.home / "events.jsonl").read_text().splitlines()]
        self.assertIn("banner_ignored", [e["event"] for e in events])

    def test_terminal_external_termination_does_not_resume(self):
        sent = False

        def terminate(proc, output, master, slave):
            nonlocal sent
            if not sent and b"clau.de/wrap-up" in output:
                sent = True
                proc.send_signal(signal.SIGTERM)

        code, output = self.rotate_tty(callback=terminate, MOCK_LIMITED="default",
                                      MOCK_NO_TRANSCRIPT_ERROR="1", MOCK_NO_STOP_HOOK="1",
                                      MOCK_BANNER=BANNER)
        self.assertTrue(sent, output)
        self.assertEqual([i["account"] for i in self.invocations()], ["default"])

    def test_terminal_resize_and_keyboard_interrupt(self):
        resized = interrupted = False

        def control(proc, output, master, slave):
            nonlocal resized, interrupted
            if not resized and b"mock ready" in output:
                resized = True
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 33, 99, 0, 0))
                proc.send_signal(signal.SIGWINCH)
            if not interrupted and b"RESIZED 33x99" in output:
                interrupted = True
                os.write(master, b"\x03")

        code, output = self.rotate_tty(callback=control, MOCK_LIMITED="default",
                                      MOCK_NO_TRANSCRIPT_ERROR="1", MOCK_NO_STOP_HOOK="1",
                                      MOCK_REPORT_RESIZE="1")
        self.assertTrue(interrupted, output)
        self.assertEqual(code, 130, output)
        self.assertEqual([i["account"] for i in self.invocations()], ["default"])

    def test_terminal_suspend_and_continue(self):
        resumed = False

        def control(proc, output, master, slave):
            nonlocal resumed
            if not resumed:
                pid, status = os.waitpid(proc.pid, os.WNOHANG | os.WUNTRACED)
                if pid:
                    self.assertTrue(os.WIFSTOPPED(status))
                    # The outer terminal is usable while the wrapper is suspended.
                    self.assertTrue(termios.tcgetattr(slave)[3] & termios.ICANON)
                    resumed = True
                    proc.send_signal(signal.SIGCONT)

        code, output = self.rotate_tty(callback=control, MOCK_LIMITED="default",
                                      MOCK_NO_TRANSCRIPT_ERROR="1", MOCK_NO_STOP_HOOK="1",
                                      MOCK_SUSPEND="1", MOCK_WAIT="0.2")
        self.assertTrue(resumed, output)
        self.assertEqual(code, 3, output)
        self.assertIn("mock resumed", output)

    def test_terminal_input_after_session_closes_its_terminal(self):
        typed = 0

        def type_ahead(proc, output, master, slave):
            nonlocal typed
            # Keep typing while the session exits; on macOS these writes reach a closed pty.
            if b"mock closing" in output:
                typed += os.write(master, b"x")

        code, output = self.rotate_tty(callback=type_ahead, MOCK_CLOSE_TTY="1", MOCK_WAIT="0.5")
        self.assertTrue(typed, output)
        self.assertEqual(code, 0, output)
        self.assertNotIn("Traceback", output)

    def test_interactive_quit_without_hook_stays_quit(self):
        r = self.rotate([], MOCK_LIMITED="default", MOCK_NO_STOP_HOOK="1", MOCK_WAIT="2")
        # the mock waits for SIGTERM that never comes and exits 3 after its own timeout
        self.assertEqual(r.returncode, 3, r.stderr)
        self.assertEqual([i["account"] for i in self.invocations()], ["default"])
        self.assertIn("default", self.state())  # the limit is still recorded for next time

    def test_statusline_records_usage_for_the_wrapper_account(self):
        resets = int(time.time()) + 3600

        def payload(five_hour):
            return json.dumps({"session_id": "s", "rate_limits": {
                "five_hour": {"used_percentage": five_hour, "resets_at": resets},
                "seven_day": {"used_percentage": 81.4, "resets_at": resets + 86400}}})

        self.rotate(["account", "login", "dev"], MOCK_LOGIN_EMAIL="dev@example.com")
        r = self.rotate(["account", "statusline"], input=payload(35), CLAUDE_ROTATE_ACCOUNT="dev",
                        CLAUDE_ROTATE_LOGIN="dev@example.com/")
        self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "5h 35% \u00b7 7d 81%\n", ""))
        # A session launched by an older wrapper, or a background one, carries no trusted stamp: it
        # may run on another login than its slot's, so its numbers are printed but not recorded.
        for stamp in ({}, {"CLAUDE_ROTATE_LOGIN": "dev@example.com/", "CLAUDE_CODE_SESSION_KIND": "bg"}):
            r = self.rotate(["account", "statusline"], input=payload(77), CLAUDE_ROTATE_ACCOUNT="dev",
                            **stamp)
            self.assertEqual(r.stdout, "5h 77% \u00b7 7d 81%\n")
        # Plain `command claude` sets no CLAUDE_ROTATE_ACCOUNT: printed, not recorded.
        r = self.rotate(["account", "statusline"], input=payload(99))
        self.assertEqual(r.stdout, "5h 99% \u00b7 7d 81%\n")
        # No subscription limits (API key): nothing to print or record.
        r = self.rotate(["account", "statusline"], input='{"session_id": "s"}',
                        CLAUDE_ROTATE_ACCOUNT="default")
        self.assertEqual((r.returncode, r.stdout), (0, ""))
        usage = json.loads((self.home / "usage.json").read_text())
        self.assertEqual(sorted(usage), ["dev"])
        self.assertEqual(usage["dev"]["five_hour"]["used_percentage"], 35)
        lines = self.rotate(["account", "list"]).stdout.splitlines()
        indent = " " * 17
        self.assertEqual(lines[1:3], [f"{indent}5h  {'░' * 20}    0%", f"{indent}7d  {'░' * 20}    0%"])
        self.assertTrue(lines[3].startswith("dev "), lines)
        self.assertTrue(lines[4].startswith(f"{indent}5h  {'█' * 7}{'░' * 13}   35%"), lines)
        self.assertTrue(lines[5].startswith(f"{indent}7d  {'█' * 16}{'░' * 4}   81%"), lines)

    def usage_answer(self, weekly, fable=None, hours=48, email="main@example.com"):
        resets = (datetime.now(ZoneInfo("UTC")) + timedelta(hours=hours)).replace(
            minute=0, second=0, microsecond=0)
        limits = [] if fable is None else [{"kind": "weekly_scoped", "percent": fable,
                                            "resets_at": resets.isoformat(), "scope_key": "fable"}]
        return resets.timestamp(), json.dumps({email: {
            "five_hour": None, "seven_day": {"utilization": weekly, "resets_at": resets.isoformat()},
            "limits": limits}})

    def save_answer(self, path, email, weekly, fable=None, age=3600):
        """Put a /usage answer taken `age` seconds ago in a slot's .claude.json, as Claude Code does."""
        data = json.loads(path.read_text())
        _, answers = self.usage_answer(weekly, fable, email=email)
        data["cachedUsageUtilization"] = {
            "fetchedAtMs": (time.time() - age) * 1000,
            "accountUuid": data["oauthAccount"]["accountUuid"],
            "utilization": json.loads(answers)[email]}
        path.write_text(json.dumps(data))

    def wait_for_checks(self, count):
        """Wait for the detached /usage checks, so none outlives the test's directory."""
        deadline = time.monotonic() + 20
        while (self.home / "events.jsonl").read_text().count('"limits_checked"') < count:
            self.assertLess(time.monotonic(), deadline, "a limit was not checked")
            time.sleep(0.2)

    def test_a_move_asks_usage_again_before_giving_up(self):
        # dev's week was full an hour ago by /usage; its limit has ended early since (a reset).
        self.rotate(["account", "login", "dev"], MOCK_LOGIN_EMAIL="dev@example.com")
        dev = self.home / "accounts" / "dev" / ".claude.json"
        self.save_answer(dev, "dev@example.com", 100)
        self.assertIn("limited until", self.rotate(["account", "list", "--cached"]).stdout.splitlines()[3])
        _, usage = self.usage_answer(40, email="dev@example.com")
        self.log.unlink(missing_ok=True)
        r = self.rotate(["-p", "x"], MOCK_LIMITED="default", MOCK_USAGE=usage,
                        CLAUDE_ROTATE_CHECK_LIMITS="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("resuming session", r.stderr)
        self.assertNotIn("no other account is free", r.stderr)
        runs = [i for i in self.invocations() if i["argv"][:2] != ["-p", "/usage"]]
        self.assertEqual([i["account"] for i in runs], ["default", "dev"])
        self.assertNotIn("limited_until", self.state()["dev"])
        # The session's own variables stay behind when a hook asks.
        self.assertTrue(self.usage_calls())
        self.assertEqual({i["run"] for i in self.usage_calls()}, {None})
        self.wait_for_checks(2)  # dev's, and the one of default's new limit
        events = [json.loads(l) for l in (self.home / "events.jsonl").read_text().splitlines()]
        self.assertTrue([e for e in events if e["event"] == "limits_checked"
                         and e["account"] == "dev" and e["limited_until"] is None])
        self.assertEqual([e["asked"] for e in events if e["event"] == "limits_rechecked"], [["dev"]])

    def test_a_print_run_asks_usage_again_after_it_exits(self):
        # No hook reported the limit: the wrapper finds it in the transcript once the run is over.
        self.rotate(["account", "login", "dev"], MOCK_LOGIN_EMAIL="dev@example.com")
        self.save_answer(self.home / "accounts" / "dev" / ".claude.json", "dev@example.com", 100)
        _, usage = self.usage_answer(40, email="dev@example.com")
        self.log.unlink(missing_ok=True)
        r = self.rotate(["-p", "x"], MOCK_LIMITED="default", MOCK_USAGE=usage, MOCK_NO_STOP_HOOK="1",
                        CLAUDE_ROTATE_CHECK_LIMITS="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("asking Claude Code for the usage of dev", r.stderr)
        runs = [i for i in self.invocations() if i["argv"][:2] != ["-p", "/usage"]]
        self.assertEqual([i["account"] for i in runs], ["default", "dev"])
        self.wait_for_checks(1)

    def all_limited(self, age):
        """default's week was full by a /usage answer `age` seconds old; dev has a limit on record."""
        self.save_answer(self.shared / ".claude.json", "main@example.com", 100, age=age)
        (self.home / "state.json").write_text(json.dumps(
            {"dev": {"limited_until": time.time() + 7 * 86400}}))

    def usage_calls(self):
        return [i for i in self.invocations() if i["argv"][:2] == ["-p", "/usage"]]

    def test_a_launch_asks_usage_again_when_no_account_is_free(self):
        self.all_limited(3600)
        _, usage = self.usage_answer(53, fable=0)
        r = self.rotate(["-p", "x"], MOCK_USAGE=usage, CLAUDE_ROTATE_CHECK_LIMITS="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("asking Claude Code for the usage of default", r.stderr)
        self.assertNotIn("every account is limited", r.stderr)
        self.assertEqual(len(self.usage_calls()), 1)  # dev is not signed in: nothing to ask
        runs = [i for i in self.invocations() if i["argv"][:2] != ["-p", "/usage"]]
        self.assertEqual([i["account"] for i in runs], ["default"])
        self.assertNotIn("limited_until", self.state()["default"])
        self.wait_for_checks(1)

    def test_usage_that_gives_no_answer_is_asked_once_in_ten_minutes(self):
        self.all_limited(3600)
        started = time.monotonic()
        r = self.rotate(["-p", "x"], CLAUDE_ROTATE_CHECK_LIMITS="1")  # MOCK_USAGE has no answer
        self.assertIn("asking Claude Code for the usage of default", r.stderr)
        self.assertIn("every account is limited", r.stderr)
        self.wait_for_checks(1)
        r = self.rotate(["-p", "x"], CLAUDE_ROTATE_CHECK_LIMITS="1")
        self.assertNotIn("asking Claude Code", r.stderr)
        self.assertIn("every account is limited", r.stderr)
        self.assertEqual(len(self.usage_calls()), 1)
        # Neither launch waits out its 30 s for a check that has ended without an answer.
        self.assertLess(time.monotonic() - started, 20)

    def test_a_usage_answer_of_the_last_ten_minutes_is_not_asked_for_again(self):
        self.all_limited(60)
        r = self.rotate(["-p", "x"], CLAUDE_ROTATE_CHECK_LIMITS="1")
        self.assertIn("every account is limited", r.stderr)
        self.assertEqual(self.usage_calls(), [])

    def test_list_asks_claude_code_for_usage_and_shows_model_bars(self):
        _, usage = self.usage_answer(64, fable=100)
        r = self.rotate(["account", "list"], MOCK_USAGE=usage)
        self.assertIn("asking Claude Code for the usage of default", r.stderr)
        # dev is not signed in, so only default is asked.
        self.assertEqual([(i["argv"][:2], str(Path(i["cwd"]).resolve())) for i in self.invocations()],
                         [(["-p", "/usage"], str(self.home.resolve()))])
        lines = r.stdout.splitlines()
        self.assertIn("available · fable limited until", lines[0])
        self.assertTrue(lines[2].lstrip().startswith("7d     " + "█" * 13 + "░" * 7 + "   64%"), lines)
        self.assertTrue(lines[3].lstrip().startswith("fable  " + "█" * 20 + "  100%  resets "), lines)
        self.assertIn("· read ", lines[3])
        # The answer is fresh, so a second list does not ask again; --cached never asks.
        self.rotate(["account", "list"], MOCK_USAGE=usage)
        self.rotate(["account", "list", "--cached"])
        self.assertEqual(len(self.invocations()), 1)
        # New sessions start on an account with Fable free.
        self.rotate(["account", "login", "dev"], MOCK_LOGIN_EMAIL="dev@example.com")
        self.log.unlink()
        self.rotate(["-p", "x"])
        self.assertEqual([i["account"] for i in self.invocations()], ["dev"])

    def test_statusline_drops_readings_of_the_slots_previous_login(self):
        resets, usage = self.usage_answer(64)
        self.rotate(["account", "list"], MOCK_USAGE=usage)
        # A reading that a session started before the slot signed in again took for the old login
        # (untagged: written before logins were recorded).
        (self.home / "usage.json").write_text(json.dumps({"default": {"seven_day": {
            "used_percentage": 95, "resets_at": resets + 8 * 3600, "read_at": time.time()}}}))

        def payload(pct, at):
            return json.dumps({"rate_limits": {"seven_day": {"used_percentage": pct, "resets_at": at}}})

        self.rotate(["account", "statusline"], input=payload(96, resets + 8 * 3600),
                    CLAUDE_ROTATE_ACCOUNT="default")
        out = self.rotate(["account", "list", "--cached"]).stdout
        self.assertIn("  64%  resets", out)
        self.assertNotIn("95%", out)
        self.assertNotIn("96%", out)
        self.rotate(["account", "statusline"], input=payload(66, resets), CLAUDE_ROTATE_ACCOUNT="default",
                    CLAUDE_ROTATE_LOGIN="main@example.com/")
        stored = json.loads((self.home / "usage.json").read_text())["default"]
        self.assertEqual(stored["login"], "main@example.com/")
        self.assertEqual(stored["seven_day"]["used_percentage"], 66)
        self.assertIn("  66%  resets", self.rotate(["account", "list", "--cached"]).stdout)

    def test_limits_of_a_slots_previous_login_are_dropped(self):
        until = int(time.time()) + 86400
        limits = {"default": {"models": {"fable": {"limited_until": until, "recorded_at": 0}}}}
        (self.home / "state.json").write_text(json.dumps(limits))
        self.assertIn("fable limited", self.rotate(["account", "list", "--cached"]).stdout)
        self.assertEqual(self.state()["default"]["login"], "main@example.com/")
        # /login inside a session signs the slot it runs on in to another account.
        cfg = json.loads((self.shared / ".claude.json").read_text())
        cfg["oauthAccount"] = {"emailAddress": "other@example.com", "accountUuid": "uuid-other"}
        (self.shared / ".claude.json").write_text(json.dumps(cfg))
        self.assertNotIn("fable", self.rotate(["account", "list", "--cached"]).stdout)
        self.assertNotIn("default", self.state())

    def sign_in_default(self, email):
        """What /login inside a session does to the slot it runs on."""
        cfg = json.loads((self.shared / ".claude.json").read_text())
        cfg["oauthAccount"] = {"emailAddress": email, "accountUuid": f"uuid-{email}"}
        (self.shared / ".claude.json").write_text(json.dumps(cfg))

    def test_launch_warns_when_a_slot_was_signed_in_to_another_account(self):
        r = self.rotate(["-p", "x"])
        self.assertNotIn("warning", r.stderr)
        self.assertEqual(self.invocations()[0]["login"], "main@example.com/")
        self.sign_in_default("other@example.com")
        r = self.rotate(["-p", "x"])
        self.assertIn("warning: default is signed in to other@example.com, not main@example.com",
                      r.stderr)
        self.assertEqual(self.invocations()[1]["login"], "other@example.com/")
        r = self.rotate(["account", "list", "--cached"])
        self.assertIn("available · was main@example.com", r.stdout)
        self.assertIn("claude-rotate account login default", r.stderr)
        # Signing the slot in through claude-rotate settles which account it holds.
        self.rotate(["account", "login", "default"], MOCK_LOGIN_EMAIL="other@example.com")
        r = self.rotate(["account", "list", "--cached"])
        self.assertNotIn("was main", r.stdout)
        self.assertNotIn("warning", r.stderr)

    def test_a_session_reports_for_the_login_it_was_launched_with(self):
        self.rotate(["account", "login", "dev"], MOCK_LOGIN_EMAIL="dev@example.com")
        resets = int(time.time()) + 3600
        payload = json.dumps({"rate_limits": {"seven_day": {"used_percentage": 42, "resets_at": resets}}})
        # A session launched on default while default held dev's login: its numbers are dev's.
        self.rotate(["account", "statusline"], input=payload, CLAUDE_ROTATE_ACCOUNT="default",
                    CLAUDE_ROTATE_LOGIN="dev@example.com/")
        self.rotate(["account", "statusline"], input=payload, CLAUDE_ROTATE_ACCOUNT="default",
                    CLAUDE_ROTATE_LOGIN="gone@example.com/")
        usage = json.loads((self.home / "usage.json").read_text())
        self.assertEqual(sorted(usage), ["dev"])
        self.assertEqual(usage["dev"]["seven_day"]["used_percentage"], 42)
        # So is a limit it hits.
        hook = json.dumps({"hook_event_name": "StopFailure", "error": "rate_limit",
                           "last_assistant_message": FABLE_TEXT})
        self.rotate(["__hook"], input=hook, CLAUDE_ROTATE_ACCOUNT="default", CLAUDE_ROTATE_RUN="r1",
                    CLAUDE_ROTATE_LOGIN="dev@example.com/")
        state = self.state()
        self.assertIn("fable", state["dev"]["models"])
        self.assertNotIn("models", state.get("default", {}))
        # A session on the slot's current login reports for the slot, as before.
        self.rotate(["account", "statusline"], input=payload, CLAUDE_ROTATE_ACCOUNT="default",
                    CLAUDE_ROTATE_LOGIN="main@example.com/")
        self.assertIn("default", json.loads((self.home / "usage.json").read_text()))

    def test_a_background_session_leaves_the_wrapper_alone(self):
        def hook(event, session, **extra):
            payload = {"hook_event_name": event, "session_id": session, "transcript_path": "",
                       "cwd": str(self.cwd), **extra}
            return self.rotate(["__hook"], input=json.dumps(payload), CLAUDE_ROTATE_ACCOUNT="default",
                               CLAUDE_ROTATE_RUN="r1", CLAUDE_ROTATE_LOGIN="main@example.com/",
                               CLAUDE_ROTATE_CHECK_LIMITS="1", MOCK_USAGE=self.usage_answer(100)[1],
                               **({"CLAUDE_CODE_SESSION_KIND": "bg"} if session == "bg" else {}))

        hook("SessionStart", "terminal")
        # Its environment, run id included, is that of whichever session started the daemon.
        hook("SessionStart", "bg")
        runs = self.home / "runs"
        self.assertEqual(json.loads((runs / "r1.session.json").read_text())["session_id"], "terminal")
        hook("StopFailure", "bg", error="rate_limit", last_assistant_message=FABLE_TEXT)
        self.assertIn("fable", self.state()["default"]["models"])
        self.assertFalse((runs / "r1.stop").exists())
        self.assertFalse((runs / "r1.limit.json").exists())
        events = [json.loads(l) for l in (self.home / "events.jsonl").read_text().splitlines()]
        self.assertEqual([e["event"] for e in events if e.get("run") == "r1"],
                         ["session_started", "background_session_started", "limit_detected"])
        self.assertTrue([e for e in events if e["event"] == "limit_detected"][0]["background"])
        # The limit it recorded is checked against /usage, which confirms it here.
        deadline = time.monotonic() + 20
        while '"limits_checked"' not in (self.home / "events.jsonl").read_text():
            self.assertLess(time.monotonic(), deadline, "the limit was not checked")
            time.sleep(0.2)
        self.assertIn("fable", self.state()["default"]["models"])

    def weekly_limit(self, at):
        until = int(at) + 86400
        return {"message": "You've hit your weekly limit · resets Dec 22 at 10am (Asia/Seoul)",
                "recorded_at": at, "limited_until": until}

    def test_a_limit_usage_disproves_is_dropped(self):
        # A session that kept another login's credentials reported that login's weekly limit.
        _, usage = self.usage_answer(66, fable=100)
        (self.home / "state.json").write_text(json.dumps({"default": self.weekly_limit(time.time())}))
        self.assertEqual(self.rotate(["__verify", "default"], MOCK_USAGE=usage).returncode, 0)
        state = self.state()["default"]
        self.assertNotIn("limited_until", state)
        self.assertIn("fable", state["models"])  # /usage shows that one full: it stays
        events = [json.loads(l) for l in (self.home / "events.jsonl").read_text().splitlines()]
        checked = [e for e in events if e["event"] == "limits_checked"]
        self.assertEqual((checked[-1]["limited_until"], checked[-1]["models"]), (None, ["fable"]))
        # A limit /usage confirms stays.
        _, usage = self.usage_answer(100)
        (self.home / "state.json").write_text(json.dumps({"default": self.weekly_limit(time.time())}))
        self.rotate(["__verify", "default"], MOCK_USAGE=usage)
        self.assertGreater(self.state()["default"]["limited_until"], time.time())

    def test_the_status_line_has_an_unchecked_limit_checked(self):
        _, usage = self.usage_answer(66)
        (self.home / "state.json").write_text(json.dumps({"default": self.weekly_limit(time.time())}))
        for _ in range(2):  # once per account until the answer is due again
            r = self.rotate(["account", "statusline"], input='{"session_id": "s"}', MOCK_USAGE=usage,
                            CLAUDE_ROTATE_ACCOUNT="default", CLAUDE_ROTATE_RUN="r1",
                            CLAUDE_CODE_SESSION_KIND="bg", CLAUDE_ROTATE_CHECK_LIMITS="1")
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        deadline = time.monotonic() + 20
        while "limited_until" in self.state().get("default", {}):
            self.assertLess(time.monotonic(), deadline, "the detached check did not drop the limit")
            time.sleep(0.2)
        asked = [i for i in self.invocations() if i["argv"][:2] == ["-p", "/usage"]]
        self.assertEqual(len(asked), 1)
        self.assertIsNone(asked[0]["run"])  # the calling session's variables stay behind

    def test_list_says_when_claude_code_saved_no_usage_answer(self):
        r = self.rotate(["account", "list"])  # MOCK_USAGE has no answer for main@example.com
        self.assertIn("default: Claude Code saved no new /usage answer", r.stderr)

    def test_subcommands_run_on_main_login_without_hooks(self):
        r = self.rotate(["auth", "status"], CLAUDE_CONFIG_DIR="/should/be/dropped")
        self.assertEqual(r.returncode, 0, r.stderr)
        inv = self.invocations()
        self.assertEqual(len(inv), 1)
        self.assertEqual(inv[0]["account"], "no-wrapper")
        self.assertEqual(inv[0]["argv"], ["auth", "status"])
        self.assertEqual(r.stderr, "")

    def test_starts_on_free_account_and_stops_when_all_limited(self):
        r = self.rotate(["-p", "x"], MOCK_LIMITED="default,dev")
        self.assertEqual([i["account"] for i in self.invocations()], ["default", "dev"])
        self.assertIn("no other account is free", r.stderr)
        self.log.unlink()
        r = self.rotate(["-p", "x"])
        self.assertIn("every account is limited", r.stderr)
        self.rotate(["account", "reset", "default"])
        self.log.unlink()
        self.rotate(["-p", "x"])
        self.assertEqual([i["account"] for i in self.invocations()], ["default"])


if __name__ == "__main__":
    unittest.main()
