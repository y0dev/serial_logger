#!/usr/bin/env python3
"""Run keyword parsing over saved log files, with no serial port or socket.

Feeds each line of a log through the same KeywordParser (and KEYWORDS) the
live loggers use, prints the results and saves them the same way:
<log folder>/parsed_keyword/<log name>_<KEYWORD>.jsonl.

Works on logs written by main.py / tcp_logger.py in any --format (the
timestamp prefix, CSV/JSON wrapping, [TX] lines and ==== banners/markers are
removed first, so it sees exactly what the live parser saw) and on plain text
captures from anywhere else.

    python parse_log.py logs/2026-12-08/14_22_01_COM5.log
    python parse_log.py "logs/2026-12-08/*.log" --no-save
"""
import argparse
import csv
import glob
import json
import re
import sys
from pathlib import Path

from keyword_parser import KEYWORDS, KeywordParser
from log_common import EXT_FORMAT, split_part_path

# "[12:00:01.234] " or "[2026-12-08 12:00:01.234] " written before each text line.
_TS_PREFIX_RE = re.compile(r"^\[(?:\d{4}-\d\d-\d\d )?\d\d:\d\d:\d\d\.\d{3}\] ")
# Lines the logger adds itself; the live parser never sees these.
_LOGGER_LINE_RE = re.compile(r"^(?:\[TX\] |==== (?:SESSION|MARKER|CONTINUED)\b)")


def read_lines(path, raw=False):
    """Yield (line number, device line) from a log file.

    Unless raw, the format is taken from the extension (.csv, .jsonl/.json,
    else text), logger timestamps are stripped and logger-added lines are
    skipped. With raw, every line is yielded exactly as it is in the file.
    """
    fmt = "text" if raw else EXT_FORMAT.get(path.suffix.lower(), "text")
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
        if fmt == "csv":
            rows = csv.reader(f)
            header = next(rows, None)
            if header and "line" in header:
                col = header.index("line")
                for n, row in enumerate(rows, start=2):
                    if len(row) > col and not _LOGGER_LINE_RE.match(row[col]):
                        yield n, row[col]
                return
            f.seek(0)  # not a logger CSV: read it as text
        for n, line in enumerate(f, start=1):
            line = line.rstrip("\r\n")
            if raw:
                yield n, line
                continue
            if fmt == "json":
                try:
                    record = json.loads(line)
                except ValueError:
                    record = None
                if isinstance(record, dict) and "line" in record:
                    line = str(record["line"])
            else:
                line = _TS_PREFIX_RE.sub("", line, count=1)
            if not _LOGGER_LINE_RE.match(line):
                yield n, line


def expand_inputs(patterns):
    """Expand files/wildcards (Windows shells don't) into log groups.

    Rotated parts (x.part0001.log, x.part0002.log, ...) form one group, in
    part order, so a keyword line at the end of one part still pairs with the
    first line of the next. Returns ({base path: [paths]}, [unmatched]).
    """
    groups, missing = {}, []
    for pattern in patterns:
        hits = [Path(p) for p in glob.glob(pattern)] if glob.has_magic(pattern) else [Path(pattern)]
        hits = [p for p in hits if p.is_file() and "parsed_keyword" not in p.parts]
        if not hits:
            missing.append(pattern)
        for p in hits:
            base, part = split_part_path(p)
            group = groups.setdefault(base, {})
            group[part] = p
    return {b: [parts[k] for k in sorted(parts)] for b, parts in groups.items()}, missing


def parse_group(base, paths, args):
    """Parse one log (all its parts); return {keyword: result count}."""
    out_dir = None if args.no_save else (args.out_dir or base.parent)
    parser = KeywordParser(out_dir, KEYWORDS, f"{base.stem}_", overwrite=not args.append)
    counts = {}
    try:
        for path in paths:
            for n, line in read_lines(path, args.raw):
                result = parser.feed(line)
                if result:
                    counts[result["keyword"]] = counts.get(result["keyword"], 0) + 1
                    if not args.quiet:
                        print(f"[{path.name}:{n}] Parsed keyword '{result['keyword']}': {result['fields']}")
    finally:
        parser.close()
    if parser.pending:
        print(f"[{paths[-1].name}] Note: the file ends right after a '{parser.pending}' line; "
              "there is no line to parse.")
    return counts


def build_arg_parser():
    ap = argparse.ArgumentParser(description="Run keyword parsing (KEYWORDS in keyword_parser.py) "
                                             "over saved log files.")
    ap.add_argument("files", nargs="+", metavar="FILE",
                    help="Log files to parse; wildcards such as logs/*/*.log are allowed")
    ap.add_argument("--out-dir", type=Path, metavar="DIR",
                    help="Save results in DIR/parsed_keyword/ instead of next to each log")
    ap.add_argument("--no-save", action="store_true", help="Print results only; don't write .jsonl files")
    ap.add_argument("--append", action="store_true",
                    help="Append to existing result files instead of replacing them")
    ap.add_argument("--raw", action="store_true",
                    help="Parse every line exactly as it is in the file (don't strip logger "
                         "timestamps or skip [TX]/marker lines; .csv/.jsonl read as plain text)")
    ap.add_argument("-q", "--quiet", action="store_true", help="Only print the summary per log")
    return ap


def main(argv=None):
    args = build_arg_parser().parse_args(argv)
    if not KEYWORDS:
        print("No keywords configured (KEYWORDS in keyword_parser.py is empty).", file=sys.stderr)
        return 1
    groups, missing = expand_inputs(args.files)
    for pattern in missing:
        print(f"No such file: {pattern}", file=sys.stderr)
    for base, paths in groups.items():
        counts = parse_group(base, paths, args)
        found = ", ".join(f"{k}: {v}" for k, v in counts.items()) or "no keyword results"
        where = ""
        if counts and not args.no_save:
            where = f" -> {(args.out_dir or base.parent) / 'parsed_keyword'}"
        parts = f" ({len(paths)} parts)" if len(paths) > 1 else ""
        print(f"{base}{parts}: {found}{where}")
    return 1 if missing else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\nStopped.")
        sys.exit(130)
