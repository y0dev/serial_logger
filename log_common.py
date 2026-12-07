"""Shared helpers for serial_logger.py and tcp_logger.py."""
import argparse
import csv
import ctypes
import datetime
import json
import os
import re
import sys
import threading
from pathlib import Path

import themes
from ansi import ANSI_RESET
from keyword_parser import KEYWORDS, KeywordParser

EOL_MAP = {"lf": "\n", "cr": "\r", "crlf": "\r\n", "none": ""}

# Console-only colorization of common log levels (the log file is never colored).
# Each level maps to a role whose color comes from the active theme (themes.py),
# so ERROR/WARN/SUCCESS stay readable whatever the background.
LEVEL_PATTERN = re.compile(r"\b(ERROR|ERR|FATAL|CRITICAL|CRIT|WARNING|WARN|INFO|DEBUG|TRACE|SUCCESS|PASS|FAIL)\b", re.IGNORECASE)
LEVEL_ROLES = {
    "ERROR": "error", "ERR": "error", "FATAL": "error", "FAIL": "error",
    "CRITICAL": "error", "CRIT": "error",
    "WARNING": "warn", "WARN": "warn",
    "INFO": "info",
    "DEBUG": "debug", "TRACE": "debug",
    "SUCCESS": "success", "PASS": "success",
}


def level_color(line, theme=None):
    """Return the theme's color for the first log level found in line, or None."""
    m = LEVEL_PATTERN.search(line)
    if not m:
        return None
    return getattr(theme or themes.current(), LEVEL_ROLES[m.group(1).upper()])


_EOL_RE = re.compile(rb"\r+\n|\r|\n")
_LEADING_LF_RE = re.compile(rb"\r*\n")


def timestamp(date=False):
    fmt = "%Y-%m-%d %H:%M:%S.%f" if date else "%H:%M:%S.%f"
    return datetime.datetime.now().strftime(fmt)[:-3]


FORMAT_EXT = {"text": "log", "csv": "csv", "json": "jsonl"}


def log_base_path(log_dir, prefix, name, ext, now=None):
    """Resolve the base log path (before any rotation suffix).

    A custom name is used as given; otherwise the file is named
    HH_MM_SS_<prefix>.<ext> from the session start time.
    """
    log_dir.mkdir(parents=True, exist_ok=True)
    if name:
        return log_dir / (name if "." in name else f"{name}.{ext}")
    now = now or datetime.datetime.now()
    return log_dir / f"{now.strftime('%H_%M_%S')}_{safe_prefix(prefix)}.{ext}"


def safe_prefix(prefix):
    """Port names like /dev/ttyUSB0 or \\\\.\\COM12 must not become path parts."""
    return re.sub(r'[^\w.-]+', '_', str(prefix)).strip('_.')


_PART_RE = re.compile(r"^(?P<stem>.+)\.part(?P<n>\d{4,})(?P<ext>\.[^.]+)?$")


def split_part_path(path):
    """Split a rotated part path into (base path, part number).

    logs/x.part0003.log -> (logs/x.log, 3); a non-part path -> (path, 1).
    """
    path = Path(path)
    m = _PART_RE.match(path.name)
    if not m:
        return path, 1
    return path.with_name(m["stem"] + (m["ext"] or "")), int(m["n"])


EXT_FORMAT = {".csv": "csv", ".jsonl": "json", ".json": "json"}  # anything else: text
_DEFAULT_NAME_RE = re.compile(r"\d\d_\d\d_\d\d_(?P<prefix>.+)")


def find_latest_log(log_dir, prefix, name=None):
    """Return the most recently written log under log_dir for this connection,
    or None. With name, look for that --name instead (any day folder).
    Keyword result files (parsed_keyword/) are never picked.
    """
    want = safe_prefix(prefix)
    exts = {f".{e}" for e in FORMAT_EXT.values()}
    best, best_mtime = None, -1.0
    for p in Path(log_dir).rglob("*"):
        if "parsed_keyword" in p.parts or not p.is_file():
            continue
        base, _ = split_part_path(p)
        if name:
            ok = base.name == name or ("." not in name and base.stem == name and base.suffix in exts)
        else:
            m = _DEFAULT_NAME_RE.fullmatch(base.stem)
            ok = base.suffix in exts and m is not None and m["prefix"] == want
        if ok:
            mtime = p.stat().st_mtime
            if mtime > best_mtime:
                best, best_mtime = p, mtime
    return best


class LogWriter:
    """Writes log records to the file as plain text, CSV, or JSON Lines, with
    optional size-based rotation for long unattended runs. The console is
    handled separately (always human-readable), so the format affects only the
    file.
    """

    def __init__(self, base_path, fmt, timestamps, date=False,
                 overwrite=False, max_bytes=0, resume_path=None,
                 discard_empty=False):
        """resume_path: an existing file (the base file or one of its
        .partNNNN parts) to keep appending to; rotation continues from it.

        discard_empty: if no line was received from the device by close(),
        undo this run's writes: files it created are deleted and files it
        appended to are cut back to their old size (see close()).
        """
        self.base_path = base_path
        self.fmt = fmt
        self.timestamps = timestamps
        self.date = date
        self.mode = "w" if overwrite else "a"
        self.max_bytes = max_bytes
        self.resumed = resume_path is not None
        self.discard_empty = discard_empty
        self.received = 0          # lines from the device (not banners/markers/TX)
        self._opened = []          # (path, size before this run or None if created)
        self._lock = threading.Lock()  # markers/rotation write from threads
        self._part = split_part_path(resume_path)[1] if resume_path else 1
        self._open(path=resume_path)

    def _part_path(self, part):
        # No rotation -> use the plain base name; otherwise insert .partNNNN
        # before the extension so all parts of a run sort together.
        if not self.max_bytes:
            return self.base_path
        p = self.base_path
        return p.with_name(f"{p.stem}.part{part:04d}{p.suffix}")

    def _open(self, anchor=False, path=None):
        self.path = path or self._part_path(self._part)
        kept = self.mode == "a" and self.path.is_file()
        self._opened.append((self.path, self.path.stat().st_size if kept else None))
        # newline="" so the csv module controls line endings (avoids blank rows).
        self.file = open(self.path, self.mode, encoding="utf-8", newline="")
        self._csv = csv.writer(self.file) if self.fmt == "csv" else None
        if self._csv is not None and self.file.tell() == 0:
            self._csv.writerow(["timestamp", "matched", "line"])
            self.file.flush()
        if anchor:  # date-stamp the start of each rotated part
            self._record(self.stamp(), f"==== CONTINUED {timestamp(date=True)} (part {self._part}) ====",False)

    def _record(self, ts, line, matched):
        if self.fmt == "csv":
            self._csv.writerow([ts, int(bool(matched)), line])
        elif self.fmt == "json":
            record = {"timestamp": ts, "matched": bool(matched), "line": line}
            self.file.write(json.dumps(record, ensure_ascii=False) + "\n")
        else:
            self.file.write((f"[{ts}] {line}" if self.timestamps else line) + "\n")
        self.file.flush()

    def stamp(self):
        """Timestamp for a record, dated per the --date preference."""
        return timestamp(self.date)

    def write(self, ts, line, matched, received=False):
        """received: the line came from the device (counts toward keeping the log)."""
        with self._lock:
            if received:
                self.received += 1
            self._record(ts, line, matched)
            if self.max_bytes and self.file.tell() >= self.max_bytes:
                self.file.close()
                self._part += 1
                self._open(anchor=True)

    def close(self):
        """Close the file. With discard_empty and nothing received, undo this
        run's writes and return "deleted" (new log removed) or "reverted"
        (an appended/resumed log cut back to its old size); else None.
        """
        with self._lock:
            self.file.close()
            if not self.discard_empty or self.received:
                return None
            outcome = "deleted"
            for path, old_size in self._opened:
                try:
                    if old_size is None:
                        path.unlink()
                    else:
                        with open(path, "r+b") as f:
                            f.truncate(old_size)
                        outcome = "reverted"
                except OSError:
                    pass
            return outcome



def build_session_log_dir(base_dir: str, now: datetime) -> str:
    """
    Construct a structured log directory path rooted at base_dir:

        <base_dir>/YYYY/MM_MMM/MM_DD_YYYY

    Component breakdown:
        YYYY       — four-digit year                    e.g. 2024
        MM_MMM     — two-digit month number + underscore + three-letter month name
                     e.g. 03_MAR  (zero-padded month, uppercase abbreviation)
        MM_DD_YYYY — the session's date                 e.g. 03_15_2024

    Example full path of a log in it (see log_base_path):
        ./logs/2024/03_MAR/03_15_2024/14_22_01_<port>.log

    All runs of one day share this folder; each run's files are told apart
    by their HH_MM_SS_ prefix. The directory is created by log_base_path.

    Args:
        base_dir — root log directory from config (e.g. "./logs")
        now      — datetime object representing session start time

    Returns:
        Full structured path string ready for Path() or os.makedirs().
    """
    year           = now.strftime("%Y")           # 2024
    month          = now.strftime("%m_%b").upper()  # 03_MAR  (strftime %b = Jan/Feb/Mar…)
    month_day_year = now.strftime("%m_%d_%Y")

    return str(Path(base_dir) / year / month / month_day_year)

def open_log_writer(args, prefix):
    """Open the log file(s) per args and wrap in a LogWriter. Returns (writer, path).

    With --resume, appends to an existing log instead (see resume_log_writer).
    """
    if getattr(args, "resume", None) is not None:
        return resume_log_writer(args, prefix)
    ext = FORMAT_EXT[args.format]
    now = datetime.datetime.now()  # one clock read, so the date folder and file time agree
    session_dir = build_session_log_dir(args.log_dir, now)
    base = log_base_path(Path(session_dir), prefix, args.name, ext, now)
    max_bytes = int(args.max_mb * 1024 * 1024) if args.max_mb else 0
    writer = LogWriter(base, args.format, args.timestamps, args.date,
                       args.overwrite, max_bytes, discard_empty=True)
    return writer, writer.path


def close_log(writer, log_dir=None):
    """Close the run's log. If nothing was received from the device, the log
    is deleted (or a resumed/appended one cut back to how it was), and any
    day/month/year folders left empty under log_dir are removed.
    """
    outcome = writer.close()
    if outcome == "deleted":
        print(f"Nothing received; deleted empty log {writer.base_path.name}")
        if log_dir is not None:
            root = Path(log_dir).resolve()
            d = writer.base_path.parent.resolve()
            while d != root and root in d.parents:
                try:
                    d.rmdir()  # only succeeds when empty
                except OSError:
                    break
                d = d.parent
    elif outcome == "reverted":
        print(f"Nothing received; {writer.path.name} left as it was")
    return outcome


def resume_log_writer(args, prefix):
    """Append to a previous log: the file given to --resume, or with a bare
    --resume the most recent log for this port/host (or --name).

    The file's own format (from its extension) is used, so a resumed .csv
    stays CSV whatever --format says. A resumed .partNNNN file keeps rotating
    from that part when --max-mb is set. Exits with a message if there's
    nothing to resume.
    """
    if args.resume:
        path = Path(args.resume)
        if not path.is_file():
            raise SystemExit(f"error: --resume: {path} is not a file")
    else:
        path = find_latest_log(args.log_dir, prefix, args.name)
        if path is None:
            what = f"named {args.name!r}" if args.name else f"for {prefix}"
            raise SystemExit(f"error: --resume: no previous log {what} under {args.log_dir}; "
                             "pass the log file to resume, e.g. --resume path/to/file.log")
    base, _ = split_part_path(path)
    fmt = EXT_FORMAT.get(base.suffix.lower(), "text")
    max_bytes = int(args.max_mb * 1024 * 1024) if args.max_mb else 0
    writer = LogWriter(base, fmt, args.timestamps, args.date,
                       max_bytes=max_bytes, resume_path=path, discard_empty=True)
    return writer, writer.path


def iter_lines(read_chunk, stop_on_empty=True):
    """Yield decoded lines from repeated read_chunk() calls.

    read_chunk() returns bytes, or None for a read timeout (keep polling).
    When it returns b'':
      - stop_on_empty=True  (TCP): the peer closed the connection, so stop.
      - stop_on_empty=False (serial): just a read timeout with no data yet,
        so keep polling; a real disconnect surfaces as an exception instead.

    Lines may end in \\n, \\r\\n, or a lone \\r (and \\r\\r\\n from doubly
    translated output); all count as a single line break.
    """
    buf = b""
    skip_lf = False  # previous chunk ended in \r; swallow a \n that completes \r\n
    while True:
        chunk = read_chunk()
        if chunk is None:
            continue
        if not chunk:
            if stop_on_empty:
                break
            continue
        buf += chunk
        if skip_lf:
            skip_lf = False
            m = _LEADING_LF_RE.match(buf)  # rest of a \r\n (or \r\r\n) split across reads
            if m:
                buf = buf[m.end():]
        parts = _EOL_RE.split(buf)
        buf = parts.pop()  # incomplete trailing line
        skip_lf = not buf and parts and chunk.endswith(b"\r")
        for raw in parts:
            yield raw.decode("utf-8", errors="replace")
    if buf:  # flush a trailing line that had no newline before disconnect
        yield buf.decode("utf-8", errors="replace")


def process_and_log(line, pattern, filter_only, writer, color=True, kw_parser: KeywordParser=None):
    matched = pattern.search(line) if pattern else None
    if pattern and filter_only and not matched:
        return
    ts = writer.stamp()
    writer.write(ts, line, matched, received=True)
    stamped = f"[{ts}] {line}" if writer.timestamps else line
    theme = themes.current()
    if not color:
        c = None
    elif matched:                     # an explicit --filter hit wins
        c = theme.filter
    else:
        c = level_color(line, theme)
    print(f"{c}{stamped}{ANSI_RESET}" if c else stamped)

    if kw_parser:
        result = kw_parser.feed(line)
        if result:
            text = f"[{ts}] Parsed keyword '{result['keyword']}': {result['fields']}"
            print(f"{theme.debug}{text}{ANSI_RESET}" if color else text)


def write_sent(writer, line):
    """Record a line sent to the device in the log file (the console already
    shows what was typed)."""
    writer.write(writer.stamp(), f"[TX] {line}", False)


def write_marker(writer, label, color=True):
    """Write a visual divider to the log (and console) to break up the capture."""
    text = f"==== MARKER: {label} ====" if label else "==== MARKER ===="
    ts = writer.stamp()
    writer.write(ts, text, False)
    out = f"[{ts}] {text}" if writer.timestamps else text
    print(f"{themes.current().marker}{out}{ANSI_RESET}" if color else out)


def write_session_banner(writer, color=True):
    """Record the full session start date/time so the log is anchored even when
    line timestamps are time-only (and to separate sessions when appending).
    """
    what = "RESUMED" if getattr(writer, "resumed", False) else "STARTED"
    text = f"==== SESSION {what} {timestamp(date=True)} ===="
    writer.write(writer.stamp(), text, False)
    print(f"{themes.current().debug}{text}{ANSI_RESET}" if color else text)


class StdinReader(threading.Thread):
    """Daemon thread reading stdin lines and dispatching each one:

      - a line equal to (or starting with) mark_cmd inserts a marker, even
        in interactive mode, so it never reaches the device;
      - any other line is forwarded to the connection when interactive,
        then passed to on_sent (if given) so it can be logged;
      - otherwise (capture mode) it is ignored.

    The send target is set per connection so input is dropped while
    disconnected instead of leaking a thread per reconnect.
    """

    def __init__(self, interactive, eol, mark_cmd, on_marker, on_sent=None,
                 commands=None):
        """commands: {command: handler(arg)} for console-only commands such as
        /font and /theme; like the mark command they are never sent."""
        super().__init__(daemon=True)
        self.interactive = interactive
        self.suffix = EOL_MAP[eol]
        self.mark_cmd = mark_cmd      # None disables marker interception
        self.on_marker = on_marker
        self.on_sent = on_sent
        self.commands = {c: h for c, h in (commands or {}).items() if c}
        self._send = None
        self._lock = threading.Lock()

    def set_target(self, send):
        with self._lock:
            self._send = send

    def clear_target(self):
        with self._lock:
            self._send = None

    @staticmethod
    def _command_arg(cmd, line):
        """Return the text after cmd if line is that command ("" if bare), else None."""
        if not cmd:
            return None
        if line == cmd:
            return ""
        if line.startswith(cmd + " "):
            return line[len(cmd):].strip()
        return None

    def _marker_label(self, line):
        """Return the marker label if line is the mark command, else None."""
        return self._command_arg(self.mark_cmd, line)

    def _run_command(self, line):
        """Run line if it is one of self.commands; return True if it was."""
        for cmd, handler in self.commands.items():
            arg = self._command_arg(cmd, line)
            if arg is not None:
                handler(arg)
                return True
        return False

    def run(self):
        for raw in sys.stdin:
            line = raw.rstrip("\n").rstrip("\r")
            label = self._marker_label(line)
            if label is not None:
                self.on_marker(label)
                continue
            if self._run_command(line):
                continue
            if not self.interactive:
                continue  # capture mode: nothing to forward to
            data = (line + self.suffix).encode("utf-8", errors="replace")
            with self._lock:
                send = self._send
            if send is None:
                print(f"[{timestamp()}] not connected; input dropped", file=sys.stderr)
                continue
            try:
                send(data)
            except OSError as exc:
                print(f"[{timestamp()}] send failed: {exc}", file=sys.stderr)
                continue
            if self.on_sent:
                self.on_sent(line)

FONT_SIZE_MIN, FONT_SIZE_MAX = 5, 72


def font_size_arg(value):
    """argparse type for --font-size: an int in [FONT_SIZE_MIN, FONT_SIZE_MAX]."""
    try:
        n = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid font size: {value!r}")
    if not FONT_SIZE_MIN <= n <= FONT_SIZE_MAX:
        raise argparse.ArgumentTypeError(
            f"font size must be {FONT_SIZE_MIN}-{FONT_SIZE_MAX}, got {n}")
    return n


if sys.platform == "win32":
    from ctypes import wintypes

    class _COORD(ctypes.Structure):
        _fields_ = [("X", wintypes.SHORT), ("Y", wintypes.SHORT)]

    class _CONSOLE_FONT_INFOEX(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.ULONG),
                    ("nFont", wintypes.DWORD),
                    ("dwFontSize", _COORD),
                    ("FontFamily", wintypes.UINT),
                    ("FontWeight", wintypes.UINT),
                    ("FaceName", wintypes.WCHAR * 32)]


def _console_font_api():
    """Return (kernel32, stdout handle) or None when there's no Windows console."""
    if sys.platform != "win32":
        return None
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GetStdHandle.restype = wintypes.HANDLE
    k32.GetStdHandle.argtypes = [wintypes.DWORD]
    for fn in (k32.GetCurrentConsoleFontEx, k32.SetCurrentConsoleFontEx):
        fn.restype = wintypes.BOOL
        fn.argtypes = [wintypes.HANDLE, wintypes.BOOL, ctypes.POINTER(_CONSOLE_FONT_INFOEX)]
    handle = k32.GetStdHandle(wintypes.DWORD(-11 & 0xFFFFFFFF))  # STD_OUTPUT_HANDLE
    if not handle or handle == wintypes.HANDLE(-1).value:
        return None
    return k32, handle


FONT_STEP = 2  # size change for "/font +" and "/font -"


class ConsoleFont:
    """Console font size control shared by --font-size and the /font command.

    Works in the classic Windows console (conhost, e.g. a double-clicked
    .bat). Windows Terminal and other terminals manage their own font, so
    there every change is refused with a reason instead.

    The font in use before the first change is remembered so restore() can
    put the user's window back the way it was on exit.
    """

    def __init__(self):
        self._original = None
        self._lock = threading.Lock()  # /font runs on the stdin thread

    @staticmethod
    def _api():
        """Return ((kernel32, handle), None) or (None, reason it can't work)."""
        if os.environ.get("WT_SESSION"):
            return None, ("Windows Terminal manages its own font; use its settings "
                          "or Ctrl+= / Ctrl+-")
        api = _console_font_api() if sys.stdout.isatty() else None
        if api is None:
            return None, "only works in a Windows console window"
        return api, None

    @staticmethod
    def _read(api):
        k32, handle = api
        info = _CONSOLE_FONT_INFOEX()
        info.cbSize = ctypes.sizeof(_CONSOLE_FONT_INFOEX)
        if not k32.GetCurrentConsoleFontEx(handle, False, ctypes.byref(info)):
            return None
        return info

    def current(self):
        """Return (size, None), or (None, reason) if it can't be read."""
        api, reason = self._api()
        if api is None:
            return None, reason
        info = self._read(api)
        if info is None:
            return None, f"couldn't read the console font (error {ctypes.get_last_error()})"
        return info.dwFontSize.Y, None

    def set(self, size):
        """Set the font height; return None on success, else the reason it failed."""
        api, reason = self._api()
        if api is None:
            return reason
        with self._lock:
            info = self._read(api)
            if info is None:
                return f"couldn't read the console font (error {ctypes.get_last_error()})"
            if self._original is None:
                self._original = _CONSOLE_FONT_INFOEX.from_buffer_copy(info)
            info.dwFontSize.X = 0  # let the console pick the matching width
            info.dwFontSize.Y = size
            k32, handle = api
            if not k32.SetCurrentConsoleFontEx(handle, False, ctypes.byref(info)):
                return f"couldn't set the console font size (error {ctypes.get_last_error()})"
        return None

    def restore(self):
        """Put back the font from before the first set() (no-op if never changed)."""
        with self._lock:
            saved, self._original = self._original, None
        if saved is None:
            return
        api, _ = self._api()
        if api:
            k32, handle = api
            k32.SetCurrentConsoleFontEx(handle, False, ctypes.byref(saved))


CONSOLE_FONT = ConsoleFont()


def handle_font_command(arg, font=CONSOLE_FONT):
    """Handle '/font [N|+|-]' typed while logging. Console only: nothing is
    logged and nothing is sent to the device.
    """
    arg = arg.strip()
    cur, reason = font.current()
    if not arg:
        print(f"Console font size: {cur}" if cur else f"Font size unavailable: {reason}")
        return
    if arg in ("+", "-"):
        if cur is None:
            print(f"Font size unchanged: {reason}")
            return
        size = cur + (FONT_STEP if arg == "+" else -FONT_STEP)
        size = max(FONT_SIZE_MIN, min(FONT_SIZE_MAX, size))
    else:
        try:
            size = font_size_arg(arg)
        except argparse.ArgumentTypeError as exc:
            print(f"{exc}; usage: /font N, /font + or /font -")
            return
    err = font.set(size)
    print(f"Font size unchanged: {err}" if err else f"Console font size: {size}")


def run_guarded(run, args):
    """Run run(args), exiting quietly with status 130 on Ctrl+C (including
    during port selection or log setup, before run()'s own cleanup is armed).
    """
    # Undecodable bytes become U+FFFD, which a legacy console/redirect codec
    # (e.g. cp1252) can't encode; don't let print() crash the logger over it.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    font_size = getattr(args, "font_size", None)
    if font_size:
        err = CONSOLE_FONT.set(font_size)
        if err:
            print(f"Note: --font-size ignored: {err}.", file=sys.stderr)
    if getattr(args, "color", False) and sys.stdout.isatty():
        err = themes.start(getattr(args, "theme", themes.DEFAULT_THEME), getattr(args, "bg", None))
        if err:
            print(f"Note: window colors not changed: {err}.", file=sys.stderr)
    try:
        run(args)
    except (KeyboardInterrupt, EOFError):  # EOFError: Ctrl+Z/Ctrl+D at a prompt
        print("\nStopped.")
        sys.exit(130)
    finally:
        themes.stop()           # undo --theme/--bg and /theme changes
        CONSOLE_FONT.restore()  # undo --font-size and /font changes


def console_commands(args):
    """The console-only commands enabled by args: {command: handler}."""
    cmds = {getattr(args, "font_cmd", None): handle_font_command,
            getattr(args, "theme_cmd", None): themes.handle_theme_command}
    return {c: h for c, h in cmds.items() if c}


def print_command_hints(reader):
    """Tell the user about the console-only commands the reader accepts."""
    if not reader:
        return
    hints = {handle_font_command: "'{c} N' (or + / -) changes the font size",
             themes.handle_theme_command: "'{c} NAME' changes the color theme ('{c}' lists them)"}
    for cmd, handler in reader.commands.items():
        if handler in hints:
            print("Type " + hints[handler].format(c=cmd) + ".")


def start_stdin_reader(interactive, eol, mark_cmd, on_marker, on_sent=None,
                       commands=None):
    """Start a StdinReader if there's anything for it to do, else return None.

    Skipped when stdin isn't a terminal (e.g. piped) so we don't consume
    redirected input. Returns the reader (needed to set/clear the send target
    in interactive mode) or None.
    """
    if not sys.stdin.isatty():
        return None
    if not interactive and not mark_cmd and not commands:
        return None
    reader = StdinReader(interactive, eol, mark_cmd, on_marker, on_sent, commands)
    reader.start()
    return reader


def build_keyword_parser(args=None, session_dir=None, file_prefix=""):
    """Build the KeywordParser from keyword_parser.KEYWORDS.

    Args:
        args: Parsed command-line arguments. Unused for now; accepted so
            options can later control keyword parsing without changing callers.
        session_dir: Session log directory; parsed results are saved under
            ``<session_dir>/parsed_keyword/`` when given, unless
            --no-save-keywords was passed.
        file_prefix: Prepended to each result file name so runs sharing a
            folder don't mix (e.g. "14_22_01_COM5_" -> 14_22_01_COM5_START.jsonl).

    Returns:
        A KeywordParser, or None if KEYWORDS is empty (parsing disabled).
    """
    if args and getattr(args, "no_keywords", False):
        return None
    if args and getattr(args, "no_save_keywords", False):
        session_dir = None
    return KeywordParser(session_dir, KEYWORDS, file_prefix) if KEYWORDS else None


def _color_arg(value):
    try:
        return themes.parse_color(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc))


def add_common_args(parser):
    parser.add_argument("--log-dir", type=Path, default=Path("logs"), help="Directory for log files (default: ./logs)")
    parser.add_argument("--name", help="Custom log filename (a .log extension is added if none given). Default: <type>_<timestamp>.log")
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--overwrite", action="store_true", help="Overwrite the log file instead of appending to it")
    where.add_argument("--resume", nargs="?", const="", metavar="FILE",
                       help="Keep appending to a previous log: FILE, or with no value the most recent log "
                            "for this port/host (or --name) under --log-dir. Keyword results continue in "
                            "the same files")
    parser.add_argument("--max-mb", type=float, default=0, help="Roll over to a new log file once it exceeds this many MB (default: off). Parts are named <name>.partNNNN.<ext>")
    parser.add_argument("--filter", help="Regex; matching lines are highlighted in the console")
    parser.add_argument("--no-color", dest="color", action="store_false", help="Disable all console color (log-level coloring and --filter highlight); color is also auto-disabled when output isn't a terminal")
    parser.add_argument("--font-size", type=font_size_arg, metavar="N",
                        help=f"Console font size ({FONT_SIZE_MIN}-{FONT_SIZE_MAX}) while logging; restored on exit. "
                             "Classic Windows console only (Windows Terminal ignores it)")
    parser.add_argument("--theme", type=str.lower, choices=list(themes.THEMES), default=themes.DEFAULT_THEME,
                        help="Console color theme: window background/text plus matching colors for "
                             "ERROR/WARN/INFO/SUCCESS, markers and --filter hits (default: default, the "
                             "terminal's own colors). Restored on exit")
    parser.add_argument("--bg", type=_color_arg, metavar="COLOR",
                        help="Window background color (#RRGGBB or a name such as navy, black, white), "
                             "overriding the theme's. Pick a theme whose text suits it (e.g. light for "
                             "pale backgrounds)")
    parser.add_argument("--theme-cmd", default="/theme", metavar="CMD",
                        help="Type 'CMD NAME' then Enter to switch theme while logging; bare CMD lists "
                             "themes (default: /theme; \"\" disables)")
    parser.add_argument("--font-cmd", default="/font", metavar="CMD",
                        help="Type 'CMD N', 'CMD +' or 'CMD -' then Enter to change the console font size "
                             "while logging; bare CMD shows the size (default: /font; \"\" disables)")
    parser.add_argument("--mark-cmd", default="/mark", help="Type this (optionally followed by a label) then Enter to insert a marker in the log; works while interacting (default: /mark)")
    parser.add_argument("--no-markers", dest="markers", action="store_false", help="Disable the marker command")
    parser.add_argument("--filter-only", action="store_true", help="Only log/print lines matching --filter")
    parser.add_argument("--no-timestamps", dest="timestamps", action="store_false", help="Don't prefix lines with a timestamp (text format/console only; CSV always has a timestamp column)")
    parser.add_argument("--date", action="store_true", help="Include the date in every line's timestamp (default: time only; the session banner always records the full start date)")
    parser.add_argument("--format", choices=["text", "csv", "json"], default="text", help="Log file format (default: text). csv -> .csv with timestamp,matched,line columns; json -> JSON Lines (.jsonl), one object per line")
    parser.add_argument("--no-keywords", action="store_true", help="Disable keyword parsing (see KEYWORDS in keyword_parser.py)")
    parser.add_argument("--no-save-keywords", action="store_true", help="Parse keywords but don't save results to <session>/parsed_keyword/*.jsonl")
    parser.add_argument("--no-interactive", dest="interactive", action="store_false",
                        help="Receive-only; don't forward your stdin to the connection")
    parser.add_argument("--eol", choices=EOL_MAP, default="lf",
                        help="Line ending appended to each line you type when interactive (default: lf)")
