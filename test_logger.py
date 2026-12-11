#!/usr/bin/env python3
"""Tests for the serial/TCP logger helpers.

Run:  python test_logger.py
Results are printed and also written to
test_results/MM_DD_YYYY_HHmmss_test.log. Exit status is non-zero on failure.
"""
import argparse
import csv
import io
import json
import re
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import log_common as lc  # noqa: E402
import main as serial_main  # noqa: E402
import parse_log  # noqa: E402
import tcp_logger  # noqa: E402
import themes  # noqa: E402
from keyword_parser import KEYWORDS, KeywordParser  # noqa: E402


def lines(*chunks, stop_on_empty=True):
    """Feed chunks (bytes/None) through iter_lines; return the lines as str."""
    it = iter(chunks)
    return list(lc.iter_lines(lambda: next(it, b""), stop_on_empty=stop_on_empty))


class FakeWriter:
    timestamps = True

    def __init__(self):
        self.records = []

    def stamp(self):
        return "00:00:00.000"

    def write(self, ts, line, matched, received=False):
        self.records.append((ts, line, bool(matched)))


class IterLinesTests(unittest.TestCase):
    def test_lf(self):
        self.assertEqual(lines(b"a\nb\n"), ["a", "b"])

    def test_crlf(self):
        self.assertEqual(lines(b"a\r\nb\r\n"), ["a", "b"])

    def test_lone_cr(self):
        self.assertEqual(lines(b"a\rb\r"), ["a", "b"])

    def test_double_cr_lf(self):
        self.assertEqual(lines(b"a\r\r\nb\n"), ["a", "b"])

    def test_crlf_split_across_chunks(self):
        self.assertEqual(lines(b"a\r", b"\nb\n"), ["a", "b"])

    def test_cr_cr_lf_split_after_first_cr(self):
        self.assertEqual(lines(b"a\r", b"\r\nb\n"), ["a", "b"])

    def test_line_split_across_chunks(self):
        self.assertEqual(lines(b"he", b"llo\nwor", b"ld\n"), ["hello", "world"])

    def test_blank_lines_kept(self):
        self.assertEqual(lines(b"a\n\nb\n"), ["a", "", "b"])

    def test_trailing_partial_line_flushed_on_close(self):
        self.assertEqual(lines(b"a\nb"), ["a", "b"])

    def test_timeout_none_is_skipped(self):
        self.assertEqual(lines(None, b"a\n", None), ["a"])

    def test_empty_read_is_a_timeout_for_serial(self):
        # stop_on_empty=False never ends on b"", so end the stream with an exception.
        chunks = iter([b"", b"a\n", b"", b"b\n"])

        def read():
            try:
                return next(chunks)
            except StopIteration:
                raise EOFError

        got = []
        with self.assertRaises(EOFError):
            for line in lc.iter_lines(read, stop_on_empty=False):
                got.append(line)
        self.assertEqual(got, ["a", "b"])

    def test_invalid_utf8_replaced(self):
        self.assertEqual(lines(b"\xff ok\n"), ["� ok"])


class KeywordParserTests(unittest.TestCase):
    def setUp(self):
        self.p = KeywordParser(keywords={"START": r"START (?P<id>\w+)", "END": "END"})

    def test_keyword_line_arms_and_returns_none(self):
        self.assertIsNone(self.p.feed("x START abc"))
        self.assertEqual(self.p.pending, "START")

    def test_next_line_is_parsed(self):
        self.p.feed("begin START abc")
        r = self.p.feed("now START xyz")
        self.assertEqual(r["keyword"], "START")
        self.assertEqual(r["fields"], {"id": "xyz"})
        self.assertIsNone(self.p.pending)

    def test_next_line_without_match_has_no_fields(self):
        self.p.feed("START abc")
        self.assertEqual(self.p.feed("unrelated")["fields"], {})

    def test_start_sets_data(self):
        self.p.feed("START abc")
        self.p.feed("START abc\n")
        self.assertEqual(self.p.data.raw, "START abc")
        self.assertEqual(self.p.data.fields, {"id": "abc"})

    def test_no_match_returns_none(self):
        self.assertIsNone(self.p.feed("nothing"))
        self.assertIsNone(self.p.pending)

    def test_first_keyword_wins(self):
        self.p.feed("START abc END")
        self.assertEqual(self.p.pending, "START")

    def test_defaults_to_module_keywords(self):
        self.assertEqual(set(KeywordParser().patterns), set(KEYWORDS))

    def test_session_dir_saves_results_as_jsonl(self):
        d = Path(tempfile.mkdtemp())
        p = KeywordParser(d, {"A": r"a(?P<n>\d)"})
        p.feed("a0")
        self.assertFalse((d / "parsed_keyword").exists())  # nothing until parsed
        p.feed("a1")
        p.feed("a0")
        p.feed("a2")
        recs = [json.loads(x) for x in (d / "parsed_keyword" / "A.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([r["fields"] for r in recs], [{"n": "1"}, {"n": "2"}])
        self.assertEqual(recs[0]["keyword"], "A")
        p.close()

    def test_result_file_kept_open_between_results(self):
        d = Path(tempfile.mkdtemp())
        p = KeywordParser(d, {"A": "a"})
        with mock.patch("builtins.open", wraps=open) as opened:
            for _ in range(3):
                p.feed("a")
                p.feed("a")
        self.assertEqual(opened.call_count, 1)
        p.close()
        self.assertEqual(len((d / "parsed_keyword" / "A.jsonl").read_text(encoding="utf-8").splitlines()), 3)

    def test_file_prefix_keeps_runs_separate(self):
        d = Path(tempfile.mkdtemp())
        for prefix in ("10_00_00_COM5_", "11_00_00_COM5_"):
            p = KeywordParser(d, {"A": "a"}, prefix)
            p.feed("a")
            p.feed("a")
            p.close()
        names = sorted(f.name for f in (d / "parsed_keyword").iterdir())
        self.assertEqual(names, ["10_00_00_COM5_A.jsonl", "11_00_00_COM5_A.jsonl"])

    def test_close_is_safe_without_files(self):
        KeywordParser(keywords={"A": "a"}).close()

    def test_no_session_dir_writes_nothing(self):
        p = KeywordParser(keywords={"A": "a"})
        p.feed("a")
        self.assertIsNotNone(p.feed("a"))

    def test_unknown_keyword_raises(self):
        with self.assertRaises(KeyError):
            self.p.parse("NOPE", "x")


class BuildKeywordParserTests(unittest.TestCase):
    def test_uses_default_keywords(self):
        p = lc.build_keyword_parser(types.SimpleNamespace())
        self.assertIsInstance(p, KeywordParser)
        self.assertEqual(set(p.patterns), set(lc.KEYWORDS))
        p.feed("START abc")
        self.assertEqual(p.feed("START abc")["fields"], {"id": "abc"})

    def test_args_optional(self):
        self.assertIsNotNone(lc.build_keyword_parser())

    def test_session_dir_passed_through(self):
        d = Path(tempfile.mkdtemp())
        p = lc.build_keyword_parser(None, d)
        p.feed("START a")
        p.feed("START a")
        p.close()
        self.assertTrue((d / "parsed_keyword" / "START.jsonl").is_file())

    def test_no_save_keywords_flag(self):
        ap = argparse.ArgumentParser()
        lc.add_common_args(ap)
        self.assertFalse(ap.parse_args([]).no_save_keywords)
        d = Path(tempfile.mkdtemp())
        p = lc.build_keyword_parser(ap.parse_args(["--no-save-keywords"]), d)
        self.assertIsNotNone(p)  # still parses
        p.feed("START a")
        self.assertEqual(p.feed("START a")["fields"], {"id": "a"})
        self.assertFalse((d / "parsed_keyword").exists())

    def test_no_keywords_flag(self):
        ap = argparse.ArgumentParser()
        lc.add_common_args(ap)
        self.assertFalse(ap.parse_args([]).no_keywords)
        args = ap.parse_args(["--no-keywords"])
        self.assertTrue(args.no_keywords)
        self.assertIsNone(lc.build_keyword_parser(args))
        self.assertIsNotNone(lc.build_keyword_parser(ap.parse_args([])))

    def test_none_when_no_keywords(self):
        with mock.patch.object(lc, "KEYWORDS", {}):
            self.assertIsNone(lc.build_keyword_parser())


class ProcessAndLogTests(unittest.TestCase):
    def run_one(self, line, **kw):
        w = FakeWriter()
        out = io.StringIO()
        with redirect_stdout(out):
            lc.process_and_log(line, kw.pop("pattern", None), kw.pop("filter_only", False),
                               w, kw.pop("color", False), kw.pop("kw_parser", None))
        return w, out.getvalue()

    def test_logs_and_prints(self):
        w, out = self.run_one("hello")
        self.assertEqual(w.records, [("00:00:00.000", "hello", False)])
        self.assertIn("[00:00:00.000] hello", out)

    def test_keyword_result_printed(self):
        p = KeywordParser(keywords={"START": r"START (?P<id>\w+)"})
        self.run_one("START abc", kw_parser=p)  # arms the parser
        _, out = self.run_one("START xyz", kw_parser=p)
        self.assertIn("Parsed keyword 'START': {'id': 'xyz'}", out)

    def test_keyword_result_printed_once_and_uncolored(self):
        p = KeywordParser(keywords={"START": r"START (?P<id>\w+)"})
        self.run_one("START abc", kw_parser=p)
        _, out = self.run_one("START xyz", kw_parser=p, color=False)
        self.assertEqual(out.count("xyz"), 2)  # the line itself + one parse result
        self.assertNotIn("\033[", out)

    def test_parse_prints_nothing(self):
        out = io.StringIO()
        with redirect_stdout(out):
            KeywordParser(keywords={"A": "a"}).parse("A", "a")
        self.assertEqual(out.getvalue(), "")

    def test_filter_only_drops_nonmatching(self):
        w, out = self.run_one("nope", pattern=re.compile("yes"), filter_only=True)
        self.assertEqual((w.records, out), ([], ""))

    def test_filter_match_marked(self):
        w, _ = self.run_one("yes", pattern=re.compile("yes"))
        self.assertTrue(w.records[0][2])

    def test_color_only_when_enabled(self):
        self.assertIn("\033[", self.run_one("ERROR boom", color=True)[1])
        self.assertNotIn("\033[", self.run_one("ERROR boom", color=False)[1])


class LogWriterTests(unittest.TestCase):
    def test_formats_and_rotation(self):
        d = Path(tempfile.mkdtemp())
        for fmt in ("text", "csv", "json"):
            w = lc.LogWriter(d / f"t.{fmt}", fmt, True, False, False, 200)
            for i in range(40):
                w.write("ts", f'line,"{i}" é', i % 2 == 0)
            w.close()
        self.assertGreater(len(list(d.glob("t.part*.text"))), 1)
        rows = list(csv.reader(open(d / "t.part0001.csv", encoding="utf-8", newline="")))
        self.assertEqual(rows[0], ["timestamp", "matched", "line"])
        rec = json.loads(open(d / "t.part0001.json", encoding="utf-8").readline())
        self.assertEqual(set(rec), {"timestamp", "matched", "line"})
        self.assertIn("CONTINUED", (d / "t.part0002.text").read_text(encoding="utf-8"))

    def test_no_rotation_single_file(self):
        d = Path(tempfile.mkdtemp())
        w = lc.LogWriter(d / "t.log", "text", False)
        w.write("ts", "x", False)
        w.close()
        self.assertEqual((d / "t.log").read_text(encoding="utf-8"), "x\n")

    def test_overwrite(self):
        d = Path(tempfile.mkdtemp())
        for _ in range(2):
            w = lc.LogWriter(d / "t.log", "text", False, overwrite=True)
            w.write("ts", "x", False)
            w.close()
        self.assertEqual((d / "t.log").read_text(encoding="utf-8"), "x\n")


class PathTests(unittest.TestCase):
    def test_port_names_stay_inside_dir(self):
        d = Path(tempfile.mkdtemp())
        for prefix in ("COM5", "/dev/ttyUSB0", "\\\\.\\COM12", "tcp"):
            p = lc.log_base_path(d, prefix, None, "log")
            self.assertEqual(p.parent, d, prefix)

    def test_custom_name_extension(self):
        d = Path(tempfile.mkdtemp())
        self.assertEqual(lc.log_base_path(d, "COM5", "run", "log").name, "run.log")
        self.assertEqual(lc.log_base_path(d, "COM5", "run.txt", "log").name, "run.txt")

    def test_session_dir_layout(self):
        s = lc.build_session_log_dir("logs", datetime(2024, 3, 5, 14, 22, 1))
        self.assertEqual(Path(s).parts[-4:], ("logs", "2024", "03_MAR", "03_05_2024"))

    def test_default_name_has_start_time_prefix(self):
        d = Path(tempfile.mkdtemp())
        p = lc.log_base_path(d, "\\\\.\\COM12", None, "log", datetime(2024, 3, 5, 14, 22, 1))
        self.assertEqual(p.name, "14_22_01_COM12.log")

    def test_custom_name_has_no_time_prefix(self):
        d = Path(tempfile.mkdtemp())
        self.assertEqual(lc.log_base_path(d, "COM5", "run", "log", datetime(2024, 3, 5, 14, 22, 1)).name, "run.log")

    def test_open_log_writer_uses_one_timestamp(self):
        fixed = datetime(2024, 3, 5, 23, 59, 59)
        with mock.patch.object(lc.datetime, "datetime", wraps=datetime) as dt:
            dt.now.return_value = fixed
            w, path = lc.open_log_writer(args_for(), "COM5")
        w.close()
        self.assertEqual(path.parent.name, "03_05_2024")
        self.assertEqual(path.name, "23_59_59_COM5.log")


class StdinReaderTests(unittest.TestCase):
    def test_marker_label(self):
        r = lc.StdinReader(True, "crlf", "/mark", lambda label: None)
        got = [r._marker_label(x) for x in ("/mark", "/mark hi there", "/markx", "hello")]
        self.assertEqual(got, ["", "hi there", None, None])

    def test_marker_disabled(self):
        r = lc.StdinReader(True, "lf", None, lambda label: None)
        self.assertIsNone(r._marker_label("/mark"))

    def run_reader(self, typed, send):
        sent_lines = []
        r = lc.StdinReader(True, "crlf", "/mark", lambda label: None, sent_lines.append)
        r.set_target(send)
        with mock.patch.object(lc.sys, "stdin", io.StringIO(typed)), redirect_stderr(io.StringIO()):
            r.run()
        return sent_lines

    def test_sent_lines_reported(self):
        wire = []
        self.assertEqual(self.run_reader("help\n/mark x\nreboot\n", wire.append), ["help", "reboot"])
        self.assertEqual(wire, [b"help\r\n", b"reboot\r\n"])

    def test_failed_send_not_reported(self):
        def fail(data):
            raise OSError("gone")
        self.assertEqual(self.run_reader("help\n", fail), [])

    def test_write_sent_logs_tx_line(self):
        w = FakeWriter()
        lc.write_sent(w, "reboot")
        self.assertEqual(w.records, [("00:00:00.000", "[TX] reboot", False)])


class RetryLimitTests(unittest.TestCase):
    def test_default_gives_up_within_10_seconds(self):
        for mod in (serial_main, tcp_logger):
            self.assertLessEqual(mod.MAX_RETRIES * mod.RECONNECT_DELAY_SEC, 10, mod.__name__)


class ChoosePortTests(unittest.TestCase):
    def ports(self, *descs):
        return [types.SimpleNamespace(device=f"COM{i}", description=d) for i, d in enumerate(descs, 1)]

    def test_no_ports_exits(self):
        with mock.patch.object(serial_main, "list_ports", return_value=[]), \
                redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            serial_main.choose_port()

    def test_all_undescribed_exits_not_loops(self):
        with mock.patch.object(serial_main, "list_ports", return_value=self.ports("", "")), \
                redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            serial_main.choose_port()

    def test_single_port_auto(self):
        with mock.patch.object(serial_main, "list_ports", return_value=self.ports("A", "")), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(serial_main.choose_port(), "COM1")

    def test_select_by_number_and_quit(self):
        with mock.patch.object(serial_main, "list_ports", return_value=self.ports("A", "B")), \
                redirect_stdout(io.StringIO()):
            with mock.patch("builtins.input", side_effect=["x", "9", "1"]):
                self.assertEqual(serial_main.choose_port(), "COM2")
            with mock.patch("builtins.input", side_effect=["q"]), self.assertRaises(KeyboardInterrupt):
                serial_main.choose_port()


class RunGuardedTests(unittest.TestCase):
    def py(self, body, **env):
        code = (f"import sys; sys.path.insert(0, {str(HERE)!r}); import log_common as lc\n" + body)
        e = {**__import__("os").environ, **env}
        return subprocess.run([sys.executable, "-c", code], capture_output=True, env=e)

    def test_ctrl_c_exits_130_without_traceback(self):
        r = self.py("def r(a): raise KeyboardInterrupt\nlc.run_guarded(r, None)")
        self.assertEqual(r.returncode, 130)
        self.assertNotIn(b"Traceback", r.stderr)

    def test_eof_exits_130(self):
        r = self.py("def r(a): raise EOFError\nlc.run_guarded(r, None)")
        self.assertEqual(r.returncode, 130)

    def test_unencodable_output_does_not_crash(self):
        r = self.py("lc.run_guarded(lambda a: print(b'\\xff'.decode('utf-8', 'replace')), None)",
                    PYTHONIOENCODING="cp1252:strict")
        self.assertEqual(r.returncode, 0, r.stderr)


class ResumeTests(unittest.TestCase):
    def parse(self, *argv):
        ap = argparse.ArgumentParser()
        lc.add_common_args(ap)
        return ap.parse_args(list(argv))

    def test_args(self):
        self.assertIsNone(self.parse().resume)
        self.assertEqual(self.parse("--resume").resume, "")
        self.assertEqual(self.parse("--resume", "a.log").resume, "a.log")
        with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
            self.parse("--resume", "--overwrite")

    def test_split_part_path(self):
        self.assertEqual(lc.split_part_path(Path("d/x.part0003.log")), (Path("d/x.log"), 3))
        self.assertEqual(lc.split_part_path(Path("d/x.log")), (Path("d/x.log"), 1))

    def make(self, d, rel, text="old\n", age=0):
        import os, time
        p = d / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode("utf-8"))
        t = time.time() - age
        os.utime(p, (t, t))
        return p

    def test_find_latest_matches_connection(self):
        d = Path(tempfile.mkdtemp())
        self.make(d, "2026/12_DEC/12_06_2026/09_00_00_COM5.log", age=100)
        newest = self.make(d, "2026/12_DEC/12_07_2026/10_00_00_COM5.log", age=50)
        self.make(d, "2026/12_DEC/12_07_2026/11_00_00_COM6.log", age=10)
        self.make(d, "2026/12_DEC/12_07_2026/parsed_keyword/12_00_00_COM5_START.jsonl", age=0)
        self.assertEqual(lc.find_latest_log(d, "COM5"), newest)
        self.assertIsNone(lc.find_latest_log(d, "COM9"))

    def test_find_latest_by_name_and_part(self):
        d = Path(tempfile.mkdtemp())
        self.make(d, "a/run.part0001.log", age=50)
        p2 = self.make(d, "a/run.part0002.log", age=10)
        self.assertEqual(lc.find_latest_log(d, "COM5", "run"), p2)

    def test_resume_appends_with_banner(self):
        d = Path(tempfile.mkdtemp())
        p = self.make(d, "x/10_00_00_COM5.log")
        w, path = lc.open_log_writer(args_for(log_dir=d, resume=""), "COM5")
        self.assertEqual(path, p)
        self.assertTrue(w.resumed)
        with redirect_stdout(io.StringIO()):
            lc.write_session_banner(w, False)
        w.write("ts", "new", False, received=True)
        w.close()
        text = p.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("old\n"))
        self.assertIn("SESSION RESUMED", text)
        self.assertTrue(text.endswith("[ts] new\n"))

    def test_resume_explicit_file_keeps_its_format(self):
        d = Path(tempfile.mkdtemp())
        p = self.make(d, "r.csv", "timestamp,matched,line\r\nts,0,old\r\n")
        w, _ = lc.open_log_writer(args_for(log_dir=d, resume=str(p), format="text"), "COM5")
        w.write("ts2", "new", False, received=True)
        w.close()
        rows = list(csv.reader(open(p, encoding="utf-8", newline="")))
        self.assertEqual(rows, [["timestamp", "matched", "line"], ["ts", "0", "old"], ["ts2", "0", "new"]])

    def test_resume_part_keeps_rotating_from_it(self):
        d = Path(tempfile.mkdtemp())
        p = self.make(d, "run.part0002.log", "x" * 100 + "\n")
        w, path = lc.open_log_writer(args_for(log_dir=d, resume=str(p), max_mb=50 / (1024 * 1024)), "COM5")
        self.assertEqual(path, p)
        w.write("ts", "y", False, received=True)
        w.close()
        self.assertTrue((d / "run.part0003.log").is_file())
        self.assertEqual(w.base_path, d / "run.log")

    def test_nothing_to_resume_exits(self):
        d = Path(tempfile.mkdtemp())
        with self.assertRaises(SystemExit) as cm:
            lc.open_log_writer(args_for(log_dir=d, resume=""), "COM5")
        self.assertIn("no previous log", str(cm.exception))
        with self.assertRaises(SystemExit):
            lc.open_log_writer(args_for(log_dir=d, resume=str(d / "missing.log")), "COM5")


def args_for(**over):
    base = dict(log_dir=Path(tempfile.mkdtemp()), name=None, overwrite=False, max_mb=0,
                filter=None, color=False, mark_cmd="/mark", markers=False, filter_only=False,
                timestamps=True, date=False, format="text", interactive=False, eol="lf")
    base.update(over)
    return types.SimpleNamespace(**base)


class RetryTests(unittest.TestCase):
    """Reconnect loops must give up after MAX_RETRIES consecutive failures."""

    def test_tcp_gives_up(self):
        with mock.patch.object(tcp_logger, "MAX_RETRIES", 2), \
                mock.patch.object(tcp_logger, "RECONNECT_DELAY_SEC", 0), \
                mock.patch.object(tcp_logger.socket, "create_connection", side_effect=ConnectionRefusedError("no")) as c, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            tcp_logger.run(args_for(host="localhost", port=1))
        self.assertEqual(c.call_count, 3)  # first try + 2 retries
        self.assertIn("maximum retries reached", err.getvalue())

    def test_serial_gives_up(self):
        import serial
        with mock.patch.object(serial_main, "MAX_RETRIES", 2), \
                mock.patch.object(serial_main, "RECONNECT_DELAY_SEC", 0), \
                mock.patch.object(serial_main.serial, "Serial", side_effect=serial.SerialException("gone")) as c, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()) as err:
            serial_main.run(args_for(port="COMX", baud=115200))
        self.assertEqual(c.call_count, 3)
        self.assertIn("maximum retries reached", err.getvalue())

    def test_tcp_counter_resets_after_successful_connect(self):
        class ClosedSock:  # connects fine, peer closes immediately
            def __enter__(s): return s
            def __exit__(s, *a): return False
            def settimeout(s, t): pass
            def recv(s, n): return b""

        outcomes = iter([ConnectionRefusedError("no"), ClosedSock(), ConnectionRefusedError("no"),
                         ClosedSock(), ConnectionRefusedError("no"), ConnectionRefusedError("no")])

        def connect(*a, **k):
            o = next(outcomes)
            if isinstance(o, Exception):
                raise o
            return o

        with mock.patch.object(tcp_logger, "MAX_RETRIES", 2),                 mock.patch.object(tcp_logger, "RECONNECT_DELAY_SEC", 0),                 mock.patch.object(tcp_logger.socket, "create_connection", side_effect=connect) as c,                 redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            tcp_logger.run(args_for(host="localhost", port=1))
        # Without the reset it would give up after 3 attempts; it must survive
        # the two successful connections and stop only on two failures in a row.
        self.assertEqual(c.call_count, 6)


class ThemeTests(unittest.TestCase):
    def tearDown(self):
        themes._state.update(theme=themes.THEMES[themes.DEFAULT_THEME], enabled=False)

    def test_level_roles_follow_theme(self):
        light = themes.THEMES["light"]
        self.assertEqual(lc.level_color("x ERROR y", light), light.error)
        self.assertEqual(lc.level_color("SUCCESS", light), light.success)
        self.assertEqual(lc.level_color("pass", light), light.success)
        self.assertEqual(lc.level_color("WARN: hot", light), light.warn)
        self.assertIsNone(lc.level_color("nothing here", light))
        self.assertNotEqual(light.error, themes.THEMES["default"].error)

    def test_every_theme_has_distinct_error_and_success(self):
        for t in themes.THEMES.values():
            self.assertNotEqual(t.error, t.success, t.name)
            self.assertNotEqual(t.warn, t.info, t.name)

    def test_process_and_log_uses_active_theme(self):
        themes.use_theme("light")
        light = themes.THEMES["light"]
        for line, want in (("ERROR boom", light.error), ("all PASS", light.success)):
            with redirect_stdout(io.StringIO()) as out:
                lc.process_and_log(line, None, False, FakeWriter(), True)
            self.assertTrue(out.getvalue().startswith(want), line)
        with redirect_stdout(io.StringIO()) as out:
            lc.process_and_log("ERROR x", re.compile("x"), False, FakeWriter(), True)
        self.assertTrue(out.getvalue().startswith(light.filter))

    def test_marker_and_banner_use_theme(self):
        themes.use_theme("navy")
        with redirect_stdout(io.StringIO()) as out:
            lc.write_marker(FakeWriter(), "a", True)
            lc.write_session_banner(FakeWriter(), True)
        self.assertIn(themes.THEMES["navy"].marker, out.getvalue())
        self.assertIn(themes.THEMES["navy"].debug, out.getvalue())

    def test_unknown_theme(self):
        self.assertIn("unknown theme", themes.use_theme("nope"))

    def test_parse_color(self):
        self.assertEqual(themes.parse_color("#a0b1c2"), "#A0B1C2")
        self.assertEqual(themes.parse_color("A0B1C2"), "#A0B1C2")
        self.assertEqual(themes.parse_color("Navy"), themes.COLOR_NAMES["navy"])
        with self.assertRaises(ValueError):
            themes.parse_color("#12")

    def test_args(self):
        ap = argparse.ArgumentParser()
        lc.add_common_args(ap)
        a = ap.parse_args(["--theme", "Light", "--bg", "#102030"])
        self.assertEqual((a.theme, a.bg, a.theme_cmd), ("light", "#102030", "/theme"))
        for bad in (["--theme", "nope"], ["--bg", "zzz"]):
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                ap.parse_args(bad)

    def test_vt_window_colors_set_and_reset(self):
        sent = []
        w = themes.WindowColors(write=sent.append)
        with mock.patch.object(themes.WindowColors, "_conhost", return_value=None):
            self.assertIsNone(w.apply("#102030", "#FFFFFF"))
            w.restore()
            w.restore()  # second restore is a no-op
        self.assertIn("\033]11;rgb:10/20/30\033\\", sent[0])
        self.assertIn("\033]10;rgb:ff/ff/ff\033\\", sent[0])
        self.assertEqual(sent[1:], ["\033]111\033\\\033]110\033\\"])

    def test_bg_override_and_window_only_when_enabled(self):
        win = mock.Mock()
        win.apply.return_value = None
        themes.use_theme("dark", "#123456", window=win)
        win.apply.assert_not_called()          # colors off: no window change
        self.assertEqual(themes.current().background, "#123456")
        themes._state["enabled"] = True
        themes.use_theme("light", window=win)
        win.apply.assert_called_once_with("#FAFAFA", "#2B2B2B")

    def test_theme_command(self):
        with redirect_stdout(io.StringIO()) as out:
            themes.handle_theme_command("")
            themes.handle_theme_command("light")   # colors off
        self.assertIn("[default]", out.getvalue())
        self.assertIn("Colors are off", out.getvalue())
        themes._state["enabled"] = True
        with mock.patch.object(themes.WINDOW, "apply", return_value=None), \
                redirect_stdout(io.StringIO()) as out:
            themes.handle_theme_command("amber")
            themes.handle_theme_command("bogus")
        self.assertEqual(themes.current().name, "amber")
        self.assertIn("Unknown theme", out.getvalue())

    def test_run_guarded_restores_colors(self):
        with mock.patch.object(themes, "start", return_value=None) as s, \
                mock.patch.object(themes, "stop") as st, \
                mock.patch.object(lc.sys.stdout, "isatty", return_value=True, create=True):
            lc.run_guarded(lambda a: None, types.SimpleNamespace(color=True, theme="light", bg=None))
        s.assert_called_once_with("light", None)
        st.assert_called_once_with()

    def test_reader_routes_theme_command(self):
        got, sent = [], []
        r = lc.StdinReader(True, "lf", "/mark", lambda label: None, sent.append,
                           commands={"/theme": got.append, "": print})
        r.set_target(lambda d: None)
        with mock.patch.object(lc.sys, "stdin", io.StringIO("/theme light\nhello\n")):
            r.run()
        self.assertEqual((got, sent), (["light"], ["hello"]))


class EmptyLogTests(unittest.TestCase):
    """A log that received nothing from the device is removed on close."""

    def run_logger(self, d, lines=(), extra=None, **over):
        args = args_for(log_dir=d, **over)
        w, path = lc.open_log_writer(args, "COM5")
        with redirect_stdout(io.StringIO()) as out:
            lc.write_session_banner(w, False)
            if extra:
                extra(w)
            for line in lines:
                lc.process_and_log(line, None, False, w, False)
            outcome = lc.close_log(w, d)
        return path, outcome, out.getvalue()

    def test_nothing_received_deletes_log_and_empty_folders(self):
        d = Path(tempfile.mkdtemp())
        path, outcome, out = self.run_logger(d)
        self.assertEqual(outcome, "deleted")
        self.assertFalse(path.exists())
        self.assertEqual(list(d.iterdir()), [])   # YYYY/MM_MON/day folders gone too
        self.assertTrue(d.is_dir())               # but never the log dir itself
        self.assertIn("deleted empty log", out)

    def test_markers_and_sent_lines_alone_dont_keep_it(self):
        d = Path(tempfile.mkdtemp())
        path, outcome, _ = self.run_logger(
            d, extra=lambda w: (lc.write_marker(w, "x", False), lc.write_sent(w, "hi")))
        self.assertEqual(outcome, "deleted")
        self.assertFalse(path.exists())

    def test_received_line_keeps_log(self):
        d = Path(tempfile.mkdtemp())
        path, outcome, _ = self.run_logger(d, ["hello"])
        self.assertIsNone(outcome)
        self.assertIn("hello", path.read_text(encoding="utf-8"))

    def test_other_logs_in_folder_survive(self):
        d = Path(tempfile.mkdtemp())
        kept, _, _ = self.run_logger(d, ["hello"], name="keep")
        path, outcome, _ = self.run_logger(d, name="empty")
        self.assertEqual(outcome, "deleted")
        self.assertTrue(kept.exists())

    def test_appended_named_log_reverted(self):
        d = Path(tempfile.mkdtemp())
        first, _, _ = self.run_logger(d, ["hello"], name="run")
        before = first.read_bytes()
        path, outcome, out = self.run_logger(d, name="run")
        self.assertEqual((path, outcome), (first, "reverted"))
        self.assertEqual(first.read_bytes(), before)
        self.assertIn("left as it was", out)

    def test_resumed_log_reverted(self):
        d = Path(tempfile.mkdtemp())
        p = d / "10_00_00_COM5.log"
        p.write_bytes(b"old\n")
        _, outcome, _ = self.run_logger(d, resume="")
        self.assertEqual(outcome, "reverted")
        self.assertEqual(p.read_bytes(), b"old\n")

    def test_filtered_out_lines_dont_count(self):
        d = Path(tempfile.mkdtemp())
        args = args_for(log_dir=d)
        w, path = lc.open_log_writer(args, "COM5")
        with redirect_stdout(io.StringIO()):
            lc.process_and_log("noise", re.compile("ERR"), True, w, False)
            self.assertEqual(lc.close_log(w, d), "deleted")


class NewLogTests(unittest.TestCase):
    """/new closes the log and continues in another one."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.d = Path(tmp.name)

    def open(self, **over):
        self.args = args_for(log_dir=self.d, **over)
        self.w, path = lc.open_log_writer(self.args, "COM5")
        self.addCleanup(self.w.close)
        return path

    def feed(self, line, kw=None):
        with redirect_stdout(io.StringIO()):
            lc.process_and_log(line, None, False, self.w, False, kw)

    def new(self, name="", kw=None):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(out):
            lc.start_new_log(self.args, "COM5", self.w, kw, False, name)
        return out.getvalue()

    def test_lines_split_between_logs(self):
        first = self.open()
        self.feed("one")
        out = self.new("boot test")
        self.feed("two")
        self.assertEqual(self.w.path.name, "boot_test.log")
        self.assertIn(str(self.w.path), out)
        old, new = first.read_text(encoding="utf-8"), self.w.path.read_text(encoding="utf-8")
        self.assertTrue("one" in old and "two" not in old)
        self.assertTrue("two" in new and "one" not in new and "SESSION STARTED" in new)

    def test_same_name_never_reuses_a_log(self):
        for over in ({}, {"max_mb": 1}, {"overwrite": True}):
            with self.subTest(over):
                first = self.open(name="run", **over)
                self.feed("one")
                self.new("run")
                self.assertEqual(self.w.base_path.name, "run_2.log")
                self.assertIn("one", first.read_text(encoding="utf-8"))
                self.w.close()
                first.unlink()

    def test_unnamed_twice_in_a_second(self):
        paths = [self.open()]
        for _ in range(3):
            self.feed("x")
            self.new()
            paths.append(self.w.path)
        self.assertEqual(len(set(paths)), 4)

    def test_empty_old_log_deleted(self):
        first = self.open()
        self.assertIn("deleted empty log", self.new())
        self.assertFalse(first.exists())
        self.assertTrue(self.w.path.exists())

    def test_name_stays_in_log_folder(self):
        first = self.open()
        self.feed("one")
        self.new("../../fw 1.2.log")
        self.assertEqual(self.w.path, first.parent / "fw_1.2.log")

    def test_open_failure_keeps_current_log(self):
        first = self.open()
        with mock.patch.object(lc, "LogWriter", side_effect=OSError("disk")):
            self.assertIn("still logging", self.new())
        self.feed("one")
        self.assertIn("one", first.read_text(encoding="utf-8"))

    def test_keyword_results_follow_log(self):
        path = self.open(name="a")
        kw = KeywordParser(path.parent, {"K": r"K(?P<n>\d)?"}, "a_")
        self.addCleanup(kw.close)
        for line in ("K", "K1"):
            self.feed(line, kw)
        self.new("b", kw)
        for line in ("K", "K2"):
            self.feed(line, kw)
        got = {p.name: json.loads(p.read_text())["fields"]["n"]
               for p in (path.parent / "parsed_keyword").iterdir()}
        self.assertEqual(got, {"a_K.jsonl": "1", "b_K.jsonl": "2"})

    def test_command_reaches_handler_not_device(self):
        got, wire = [], []
        cmds = lc.console_commands(args_for(new_cmd="/new"), got.append)
        r = lc.StdinReader(True, "lf", "/mark", print, commands=cmds)
        r.set_target(wire.append)
        with mock.patch.object(lc.sys, "stdin", io.StringIO("/new\n/new x y\n/newer\n")):
            r.run()
        self.assertEqual((got, wire), (["", "x y"], [b"/newer\n"]))


class ParseLogTests(unittest.TestCase):
    """parse_log.py: keyword parsing over saved files."""
    KW = {"BOOT": r"Boot complete in (?P<ms>\d+) ms|\bBOOT\b"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        p = mock.patch.object(parse_log, "KEYWORDS", self.KW)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def write(self, name, text):
        path = self.d / name
        path.write_text(text, encoding="utf-8", newline="")
        return path

    def run_main(self, *argv):
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            code = parse_log.main([str(a) for a in argv])
        return code, out.getvalue(), err.getvalue()

    def results(self, stem="x"):
        f = self.d / "parsed_keyword" / f"{stem}_BOOT.jsonl"
        return [json.loads(l) for l in f.read_text(encoding="utf-8").splitlines()]

    def test_text_log_strips_timestamps_and_logger_lines(self):
        log = self.write("x.log", "==== SESSION STARTED 2026-12-08 12:00:00.000 ====\n"
                                  "[12:00:01.000] BOOT\n"
                                  "[12:00:01.100] [TX] reset\n"
                                  "[12:00:01.150] ==== MARKER: a ====\n"
                                  "[2026-12-08 12:00:01.200] Boot complete in 1520 ms\n")
        code, out, _ = self.run_main(log)
        self.assertEqual(code, 0)
        self.assertEqual(self.results(), [{"keyword": "BOOT", "fields": {"ms": "1520"},
                                           "lines": "Boot complete in 1520 ms"}])
        self.assertIn("x.log:5] Parsed keyword 'BOOT'", out)
        self.assertIn("BOOT: 1", out)

    def test_plain_capture_with_crlf(self):
        log = self.write("x.txt", "BOOT\r\nBoot complete in 7 ms\r\n")
        self.run_main(log)
        self.assertEqual(self.results()[0]["fields"], {"ms": "7"})

    def test_csv_and_json_logs(self):
        self.write("c.csv", 'timestamp,matched,line\r\n12:00:01.000,0,BOOT\r\n'
                            '12:00:01.100,0,"Boot complete in 3 ms"\r\n')
        self.write("j.jsonl", json.dumps({"timestamp": "t", "matched": False, "line": "BOOT"}) + "\n"
                              + json.dumps({"timestamp": "t", "matched": False,
                                            "line": "Boot complete in 4 ms"}) + "\n")
        self.run_main(self.d / "c.csv", self.d / "j.jsonl")
        self.assertEqual(self.results("c")[0]["fields"], {"ms": "3"})
        self.assertEqual(self.results("j")[0]["fields"], {"ms": "4"})

    def test_rotated_parts_parse_as_one_log(self):
        self.write("x.part0002.log", "[12:00:02.000] Boot complete in 9 ms\n")
        self.write("x.part0001.log", "[12:00:01.000] BOOT\n")
        code, out, _ = self.run_main(self.d / "x.part*.log")
        self.assertEqual(code, 0)
        self.assertEqual(self.results()[0]["fields"], {"ms": "9"})
        self.assertIn("(2 parts)", out)

    def test_rerun_replaces_unless_append(self):
        log = self.write("x.log", "BOOT\nBoot complete in 1 ms\n")
        self.run_main(log)
        self.run_main(log)
        self.assertEqual(len(self.results()), 1)
        self.run_main(log, "--append")
        self.assertEqual(len(self.results()), 2)

    def test_no_save_and_out_dir(self):
        log = self.write("x.log", "BOOT\nBoot complete in 1 ms\n")
        _, out, _ = self.run_main(log, "--no-save")
        self.assertIn("Parsed keyword 'BOOT'", out)
        self.assertFalse((self.d / "parsed_keyword").exists())
        self.run_main(log, "--out-dir", self.d / "elsewhere")
        self.assertTrue((self.d / "elsewhere" / "parsed_keyword" / "x_BOOT.jsonl").is_file())

    def test_raw_keeps_lines_as_is(self):
        log = self.write("x.log", "[12:00:01.000] BOOT\n[12:00:01.100] Boot complete in 2 ms\n")
        self.run_main(log, "--raw")
        self.assertEqual(self.results()[0]["lines"], "[12:00:01.100] Boot complete in 2 ms")

    def test_missing_file_and_trailing_keyword(self):
        log = self.write("x.log", "BOOT\n")
        code, out, err = self.run_main(log, self.d / "nope.log")
        self.assertEqual(code, 1)
        self.assertIn("No such file", err)
        self.assertIn("ends right after a 'BOOT' line", out)
        self.assertIn("no keyword results", out)


class TeeStream(io.TextIOBase):
    """Write to several streams at once."""

    def __init__(self, *streams):
        self.streams = streams

    def write(self, s):
        for st in self.streams:
            st.write(s)
        return len(s)

    def flush(self):
        for st in self.streams:
            st.flush()


def main():
    out_dir = HERE / "test_results"
    out_dir.mkdir(exist_ok=True)
    log_path = out_dir / f"{datetime.now().strftime('%m_%d_%Y_%H%M%S')}_test.log"
    with open(log_path, "w", encoding="utf-8") as f:
        tee = TeeStream(sys.stdout, f)
        tee.write(f"Test run {datetime.now():%Y-%m-%d %H:%M:%S} (python {sys.version.split()[0]})\n\n")
        suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
        result = unittest.TextTestRunner(stream=tee, verbosity=2).run(suite)
        status = "PASSED" if result.wasSuccessful() else "FAILED"
        tee.write(f"\n{status}: {result.testsRun} run, {len(result.failures)} failed, "
                  f"{len(result.errors)} errors, {len(result.skipped)} skipped\n")
    print(f"\nResults written to {log_path}")
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
