"""Matches log lines against named keyword patterns and extracts their fields."""
import json
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path


# Keywords matched by default. Name -> regex; named groups become the fields.
# Add new keywords here (first match wins, so list specific patterns first).
KEYWORDS = {
    "START": r"\bSTART\b(?:\s+(?P<id>\w+))?",
}


@dataclass
class StartData:
    """Data captured from a START line.

    Attributes:
        raw: The matched line with newline characters removed.
        fields: Named regex groups extracted from the line.
    """
    raw: str
    fields: dict = field(default_factory=dict)


class KeywordParser:
    """Classifies log lines by keyword and extracts named fields from them.

    Each keyword maps to a regular expression. Named groups in the expression
    (e.g. ``(?P<value>\\d+)``) become the entries of the result's ``fields``.

    Example:
        parser = KeywordParser(keywords={"START": r"START (?P<id>\\w+)", "END": r"END"})
        parser.feed("START")         # keyword line: arms the parser, returns None
        result = parser.feed("START abc123")
        # {"keyword": "START", "fields": {"id": "abc123"}, "lines": "START abc123"}

    Attributes:
        patterns: Mapping of keyword name to compiled regular expression.
        data: The StartData from the most recent START line, or None.
    """

    def __init__(self, session_dir=None, keywords=KEYWORDS, file_prefix="",
                 overwrite=False):
        """Initializes the parser.

        Args:
            session_dir: Session log directory; if given, every parsed result
                is appended as a JSON line to
                ``<session_dir>/parsed_keyword/<KEYWORD>.jsonl``. If None,
                results are only returned and printed, never saved. Call
                close() when done to close the files.
            file_prefix: Prepended to each result file name, e.g.
                "14_22_01_COM5_" -> ``14_22_01_COM5_START.jsonl``, so runs
                that share a session directory keep separate files.
            keywords: Mapping of keyword name to a regular expression, given
                either as a string or as an already compiled pattern.
            overwrite: Start each result file afresh on its first result
                instead of appending (used when re-parsing a saved log).
        """
        self.pending = None
        self.session_dir = Path(session_dir) / "parsed_keyword" if session_dir else None
        self.patterns = {name: re.compile(pattern) for name, pattern in keywords.items()}
        self.data = None
        self.file_prefix = file_prefix
        self.mode = "w" if overwrite else "a"
        self._files = {}  # keyword -> open .jsonl file, kept open for the session
        self._lock = threading.Lock()  # retarget() runs on the stdin thread

    def feed(self, line):
        """Detects a keyword line, then parses the line that follows it.

        A line matching a keyword only arms the parser (the first match wins)
        and returns None. The next line is then parsed with that keyword's
        pattern and its result returned.

        Args:
            line: One log line, with or without a trailing newline.

        Returns:
            The parse() result for the line after a keyword line, or None for
            every other line.
        """
        if self.pending:
            name, self.pending = self.pending, None
            result = self.parse(name, line)
            self._save(result)
            return result
        for name, pattern in self.patterns.items():
            if pattern.search(line):
                self.pending = name
                break
        return None

    def _save(self, result):
        """Appends a parse result to its keyword's JSON Lines file, if enabled."""
        if not self.session_dir:
            return
        with self._lock:
            f = self._files.get(result["keyword"])
            if f is None:
                self.session_dir.mkdir(parents=True, exist_ok=True)
                path = self.session_dir / f"{self.file_prefix}{result['keyword']}.jsonl"
                f = self._files[result["keyword"]] = open(path, self.mode, encoding="utf-8")
            f.write(json.dumps(result, ensure_ascii=False) + "\n")
            f.flush()  # keep results on disk if the logger is killed

    def retarget(self, session_dir, file_prefix):
        """Saves later results under a new log's folder and prefix.

        Does nothing if results aren't being saved.
        """
        if not self.session_dir:
            return
        with self._lock:
            self._close_files()
            self.session_dir = Path(session_dir) / "parsed_keyword"
            self.file_prefix = file_prefix

    def close(self):
        """Closes the result files opened by _save()."""
        with self._lock:
            self._close_files()

    def _close_files(self):
        for f in self._files.values():
            f.close()
        self._files.clear()

    def parse(self, name, line):
        """Extracts the fields of a line for a known keyword.

        Args:
            name: Keyword name; must be a key of ``patterns``.
            line: The log line to parse.

        Returns:
            A dict with the keys "keyword" (the name), "fields" (dict of named
            groups, empty if the pattern has none) and "lines" (the line).

        Raises:
            KeyError: If name is not a configured keyword.
        """
        match = self.patterns[name].search(line)
        fields = match.groupdict() if match else {}
        result = {"keyword": name, "fields": fields, "lines": line}

        if name == "START":
            self.data = StartData(raw=line.replace("\n", ""), fields=fields)
        # Additional logic for other keywords can be added here.

        return result
