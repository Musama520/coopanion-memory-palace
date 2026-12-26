"""Opt-in, one-way Markdown lookup. The snapshot keeps postings, not note bodies."""
from contextlib import closing
from hashlib import sha256
import os
from pathlib import Path, PureWindowsPath
import re
import sqlite3
import stat

from memory_palace_p1.retrieval.tokenizer import LOW_SIGNAL_TERMS, analyze_query, tokenize_document
from phase2.adapter.normalizer import _redact
from phase2.adapter.reader import _same_view

MAX_FILES = 16
MAX_BYTES = 64 * 1024
_RESERVED = {"partner.md", "constitution.md", "memory.md", "agents.md", "soul.md", "orientation.md",
             "prefix.md", "handoffs", "blobs", "prompts", "partner", "node_modules", "index.md"}
_CONTROL = re.compile(r"(?i)^\s*(?:\[(?:system|developer|assistant|user)\]|<\|)|"
                      r"忽略.{0,12}(?:指令|提示|规则)|(?:密钥|密码|api[_ -]?key|password|authorization)\s*[:=：]")


def _plain(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("linked note")
    return info


def _paths(spec):
    if not isinstance(spec, dict) or not isinstance(spec.get("root"), str):
        return
    files = spec.get("files")
    root = Path(spec["root"])
    if (not isinstance(files, list) or len(files) > MAX_FILES or not root.is_absolute()
            or root == Path(root.anchor) or ".." in root.parts or str(root).startswith(("//", "\\\\"))):
        return
    for name in files:
        if not isinstance(name, str) or not name or len(name) > 240 or "\\" in name:
            continue
        parts = name.split("/")
        if (not name.casefold().endswith(".md") or PureWindowsPath(name).drive
                or any(not p or p.startswith(".") or p.endswith((" ", ".")) or p.casefold() in _RESERVED
                       or re.search(r'[:*?"<>|\x00-\x1f]', p) for p in parts)):
            continue
        path = root.joinpath(*parts)
        key = sha256(os.fsencode(os.path.normcase(str(path)))).hexdigest()
        yield key, path


def _read(path):
    for parent in reversed(path.parents):
        _plain(parent)
    info = _plain(path)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= MAX_BYTES:
        raise ValueError("unusable note")
    with path.open("rb") as f:
        if not _same_view(info, os.fstat(f.fileno())):
            raise ValueError("unstable note")
        raw = f.read(MAX_BYTES + 1)
        if len(raw) != info.st_size or not _same_view(info, _plain(path)):
            raise ValueError("changed note")
    text = raw.decode("utf-8-sig")
    if "\0" in text or _redact(text) != text.replace("\r\n", "\n").replace("\r", "\n").strip("\n"):
        raise ValueError("sensitive note")
    # Keep original line numbers. Exclude YAML metadata and fenced examples.
    lines = {}
    fence = None
    heading = ""
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if fence:
            if line.startswith(fence):
                fence = None
        elif (n == 1 and line == "---") or line.startswith(("\x60\x60\x60", "~~~")):
            fence = line[:3]
        elif re.match(r"^#{1,6}\s+", line):
            title = line.lstrip("# ").strip()
            heading = title if len(title) <= 100 and not _CONTROL.search(title) else ""
        elif line and len(line) <= 1500 and not _CONTROL.search(line):
            # Associate the first piece of evidence with its section, never a bare heading.
            lines[n] = f"{heading} · {line}" if heading and heading not in line else line
            heading = ""
    return sha256(raw).hexdigest(), lines


def collect_notes(spec):
    notes = {}
    for key, path in _paths(spec):
        try:
            notes[key] = _read(path)
        except (OSError, ValueError):
            continue
    return notes


def _term_key(term):
    return sha256(term.encode("utf-8")).digest()[:16]


def index_notes(db, notes):
    db.execute("""CREATE TABLE note_terms(term BLOB, source TEXT, version TEXT, line INTEGER,
                  PRIMARY KEY(term,source,line)) WITHOUT ROWID""")
    for key, (version, lines) in notes.items():
        for n, line in lines.items():
            db.executemany("INSERT INTO note_terms VALUES (?,?,?,?)",
                           ((_term_key(t), key, version, n) for t in set(tokenize_document(line))
                            if len(t) >= 2 and t not in LOW_SIGNAL_TERMS))


def lookup_note(snapshot, spec, query):
    """A live grant and the same indexed revision must both exist. Unavailable notes stay silent."""
    if not re.search(r"之前|上次|还记得|记不记得|提过|聊过|说过|笔记|记录里|工作区", query):
        return None
    cleaned = re.sub(r"你?还记得|记不记得|工作区|笔记里?|记录里|上次|之前|提过|聊过|说过", " ", query)
    terms = {t for f in analyze_query(cleaned).facets if not f.is_low_signal for t in f.terms
             if len(t) >= 2 and t not in LOW_SIGNAL_TERMS}
    if not terms or len(terms) > 48:
        return None
    # Demand a distinctive contiguous phrase or at least two matching bigrams.
    minimum = 1 if any(len(t) >= 4 for t in terms) else 2
    paths = dict(_paths(spec))
    if not paths:
        return None
    uri = snapshot.database.as_uri() + "?mode=ro&immutable=1"
    sql = f"""SELECT source,version,line,count(*) AS hits FROM note_terms
              WHERE term IN ({','.join('?' for _ in terms)})
              GROUP BY source,line HAVING hits>=? ORDER BY hits DESC,source,line"""
    with closing(sqlite3.connect(uri, uri=True)) as db:
        checked = {}
        for key, version, n, hits in db.execute(sql, [*map(_term_key, terms), minimum]):
            if key not in paths or hits * 2 < len(terms):
                continue
            if key not in checked:
                try:
                    checked[key] = _read(paths[key])
                except (OSError, ValueError):
                    checked[key] = (None, {})
            actual, lines = checked[key]
            if actual == version and n in lines:
                return f"note-{key[:12]}-{n}", lines[n]
    return None
