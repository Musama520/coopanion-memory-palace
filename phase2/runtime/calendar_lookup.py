"""Message-level lookup within the same immutable generation as normal retrieval."""
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
import sqlite3
import unicodedata

from phase2.adapter.reader import parse_timestamp, shanghai_minute
from phase2.runtime.snapshot import check_path
from scripts.phase2.scan_runs import timestamp

BEIJING = timezone(timedelta(hours=8))
_DATE = re.compile(
    r"(?<![0-9A-Za-z_.-])(?:(?P<year>\d{4})[年./-])?(?P<month>\d{1,2})[月./-]"
    r"(?P<day>\d{1,2})(?![\d.A-Za-z])(?:日|号)?"
)
_ORDER = re.compile(r"(?:(?:倒数)?第[-+]?[零〇一二两三四五六七八九十百\d]+|最[前后]一?)(?:句话?|条(?:消息|信息|回复)?)")
_SPEAKER = re.compile(r"(?<![跟对和向给回问])([我你])(?:在|于|当时|曾经|那天|最早|最晚)?"
                      r"(?:对[我你]|跟[我你]|给[我你]|向[我你])?(?:回|说|发|问|答|写|讲|提|的?第|的?最)")
_RECIPIENT = re.compile(r"(?:给|回|回复|发给)([我你])")
_DIGITS = "零一二三四五六七八九"


def _now():
    return datetime.now(BEIJING)


def _ordinal(text):
    if text.startswith("最"):
        return -1 if text.startswith("最后") else 1
    raw = text.split("第")[1].rstrip("句话条消息信回复").replace("两", "二")
    if raw.isdecimal() and len(raw) <= 5:
        n = int(raw)
    elif re.fullmatch("[一二三四五六七八九]?十[一二三四五六七八九]?", raw):
        tens, ones = raw.split("十")
        n = (10 * _DIGITS.index(tens) if tens else 10) + (_DIGITS.index(ones) if ones else 0)
    elif len(raw) == 1 and raw in _DIGITS:
        n = _DIGITS.index(raw)
    else:
        return 0
    return -n if text.startswith("倒数") else n


@dataclass(frozen=True)
class CalendarQuery:
    first: date
    last: date
    role: str
    position: int
    label: str
    topic: str
    now: datetime
    earliest: datetime | None


_RELATIVE = {
    "昨天": (-1, -1), "昨日": (-1, -1), "前天": (-2, -2), "今天": (0, 0),
    "前几天": (-3, -1), "前两天": (-2, -1), "这几天": (-2, 0),
    "最近几天": (-2, 0), "近三天": (-2, 0), "近3天": (-2, 0),
    "最近": (-2, 0), "近24小时": (-1, 0), "过去24小时": (-1, 0),
}
_RANGE = re.compile("|".join(_RELATIVE))
_SPEECH = re.compile(r"聊|谈|讨论|说|提|讲|问|发(?:给|过|的|消息|信息|了(?:什么|哪些|啥))|回[复答我你]")
_REVIEW = re.compile(r"记得|回顾|回忆|提过|[聊说讲谈问发](?:了|过|到|的)|讨论过|什么话题|哪些话题")
_GENERIC = re.compile(r"(?:有|是|过|了|到|的|些|哪|什么|啥|我们|咱们|你|我|吗|呀|啊|呢|还|聊|谈|说|讨论|记得|"
                      r"事(?:情)?|话题|内容|东西|消息|对话|来着|具体|[?？,，。!！])*")


def _topic(rest):
    """Only the subject is a text constraint. Time, actor and order are structural."""
    rest = re.sub(r"^(?:(?:你?还?记得|请|能|帮我|回忆|回顾|一下|我们|咱们|你|我|和你|和我|一起|都|曾经|"
                  r"[，,]|之前|有没有|聊|提|讲|谈|说|讨论|发|问|过|到|了|的|关于))+", "", rest)
    rest = rest.rstrip("?？。，,！!")
    if _GENERIC.fullmatch(rest):
        return ""
    return re.split(r"的|(?:是|有)(?:什么|多少)|[?？。，,]|(?:吗|呢|呀|来着)$", rest)[0].strip()


def parse_calendar(query):
    """Return None for ordinary conversation. Invalid dates never broaden a search."""
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", query))
    order = _ORDER.search(text)
    match = _DATE.search(text) or _RANGE.search(text)
    if not match:
        return None
    rest = text[:match.start()] + text[match.end():]
    speaker = _SPEAKER.search(rest)
    recipient = _RECIPIENT.search(rest)
    if re.search(r"(?:别人|[他她它]们?)(?:给[我你])?(?:说|谈|发|讲|问|回)", rest):
        if order:
            raise ValueError("third party")
        return None
    if order:
        if not speaker and not recipient and "句" not in order[0] and not re.search(r"消息|聊天|对话|回复|说的|发的|回的|原话|讲的", rest):
            return None
    elif not (_SPEECH.search(rest) and _REVIEW.search(rest)):
        if not (re.search(r"记得|回顾|回忆", rest) and re.search(r"事情?|话题|内容", rest)):
            return None
    if _DATE.search(rest) or _RANGE.search(rest) or len(_ORDER.findall(text)) > 1:
        raise ValueError("ambiguous calendar question")
    now = _now()
    today = now.date()
    if match[0] in _RELATIVE:
        start, stop = _RELATIVE[match[0]]
        first, last = today + timedelta(days=start), today + timedelta(days=stop)
    else:
        year = int(match["year"] or today.year)
        day = date(year, int(match["month"]), int(match["day"]))
        if not match["year"] and day > today:
            day = day.replace(year=year - 1)
        first = last = day
    pos = _ordinal(order[0]) if order else 0
    if order and not pos:
        raise ValueError("invalid ordinal")
    who = speaker[1] if speaker else None
    role = {"我": "user", "你": "assistant"}.get(who, "")
    if not role and recipient:
        role = "assistant" if recipient[1] == "我" else "user"
    earliest = now - timedelta(hours=24) if match[0].endswith("24小时") else None
    return CalendarQuery(first, last, role, pos, order[0] if order else "回顾",
                         "" if order else _topic(rest), now, earliest)


def build_calendar(db, path: Path, items):
    """Store only byte positions and keys, never a second copy of the dialogue."""
    db.execute("""CREATE TABLE calendar(day TEXT, role TEXT, stamp TEXT, offset INTEGER,
               uid TEXT PRIMARY KEY, doc INTEGER, memory TEXT, digest BLOB) WITHOUT ROWID""")
    owners = {uid: (idx, item.memory_id) for idx, item in enumerate(items, 1) for uid in item.source_slices}
    with path.open("rb") as source:
        while line := source.readline():
            if not line.strip():
                continue
            row = json.loads(line)
            if "timestamp_utc" not in row:  # older pointer-only exports
                continue
            stamp, day = parse_timestamp(row["timestamp_utc"])
            uid, role = row["msg_uid"], row["speaker_role"]
            if day != row["local_date"] or role not in ("user", "assistant") or uid not in owners:
                raise ValueError("inconsistent calendar source")
            db.execute("INSERT INTO calendar VALUES (?,?,?,?,?,?,?,?)",
                       (day, role, stamp.removesuffix("Z"), source.tell() - len(line), uid, *owners[uid],
                        sha256(line).digest()))
    db.execute("CREATE INDEX chronological ON calendar(day,stamp,role,offset)")


def _stamp(dt):
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").split("+")[0].rstrip("0").rstrip(".")


def _verified_row(source, offset, digest):
    source.seek(offset)
    line = source.readline()
    if sha256(line).digest() != digest:
        raise ValueError("calendar row mismatch")
    return json.loads(line)


def manual_messages(snapshot, args, excluded):
    """Literal search over the same immutable message positions as date recall."""
    if not isinstance(args, dict) or args.keys() - {"date", "query", "channel", "role"}:
        return None
    if any(not isinstance(s, str) or not s.strip() for s in args.values()):
        return None
    day, query = args.get("date"), args.get("query", "").strip()
    channel, role = args.get("channel"), args.get("role")
    if (not day and not query) or len(query) > 80 or channel not in (None, "qq", "wechat") or role not in (
            None, "user", "assistant"):
        return None
    sql = "SELECT offset,digest FROM calendar WHERE stamp<=?"
    values = [_stamp(_now())]
    if day:
        try:
            if date.fromisoformat(day).isoformat() != day:
                return None
        except ValueError:
            return None
        sql += " AND day=?"
        values.append(day)
    if role:
        sql += " AND role=?"
        values.append(role)
    sql += (" ORDER BY day,stamp,role DESC,offset" if day else
            " ORDER BY day DESC,stamp DESC,role,offset DESC")
    term = re.compile(re.escape(query), re.IGNORECASE)
    path = snapshot.data / "messages.jsonl"
    for entry in (snapshot.data.parent, snapshot.data, path, snapshot.database):
        check_path(entry)
    uri = snapshot.database.as_uri() + "?mode=ro&immutable=1"
    hits = []
    with closing(sqlite3.connect(uri, uri=True)) as db, path.open("rb") as source:
        for offset, digest in db.execute(sql, values):
            row = _verified_row(source, offset, digest)
            if (row["channel"] not in ("qq", "wechat") or (channel and row["channel"] != channel)
                    or row["delivery_status"] not in ("historical", "delivered") or excluded(row)):
                continue
            match = term.search(row["content_clean"])
            if match:
                hits.append((row, match.start(), match.end()))
                if len(hits) == 3:
                    break
    return hits


def select_messages(snapshot, calendar):
    """Order before dedup. Offsets are valid only inside this immutable generation."""
    path = snapshot.data / "messages.jsonl"
    for entry in (snapshot.data.parent, snapshot.data, path):
        check_path(entry)
    direction = "ASC" if calendar.position > 0 else "DESC"
    sql = "SELECT day,role,stamp,offset,uid,memory,digest FROM calendar WHERE day BETWEEN ? AND ? AND stamp<=?"
    args = [_stamp(calendar.now)]
    if calendar.earliest:
        sql += " AND stamp>=?"
        args.append(_stamp(calendar.earliest))
    if calendar.role:
        sql += " AND role=?"
        args.append(calendar.role)
    if calendar.topic:
        from memory_palace_p1.retrieval.tokenizer import tokenize_document
        terms = tokenize_document(calendar.topic)
        if not terms:
            return
        sql += " AND doc IN (SELECT id FROM posting WHERE term=?)"
        args.append(terms[0])
    tie = "DESC" if direction == "ASC" else "ASC"
    sql += f" ORDER BY day {direction},stamp {direction},role {tie},offset {direction}"
    if calendar.position:
        sql += " LIMIT 1 OFFSET ?"
        args.append(abs(calendar.position) - 1)
    else:
        sql += " LIMIT 64"  # bounded per day so one busy day cannot hide another
    uri = snapshot.database.as_uri() + "?mode=ro&immutable=1"
    with closing(sqlite3.connect(uri, uri=True)) as db, path.open("rb") as source:
        windows = [(calendar.first, calendar.last)]
        if not calendar.position:
            days = (calendar.last - timedelta(days=n) for n in range((calendar.last - calendar.first).days + 1))
            windows = [(day, day) for day in days]
        for first, last in windows:
            rows = db.execute(sql, [first.isoformat(), last.isoformat(), *args])
            for day, role, stamp, offset, uid, memory, digest in rows:
                row = _verified_row(source, offset, digest)
                if calendar.topic and calendar.topic.casefold() not in unicodedata.normalize(
                        "NFKC", row["content_clean"]).casefold():
                    continue
                yield memory, row


def display_label(row):
    local = shanghai_minute(timestamp(row["timestamp_utc"])[0])
    who = "用户" if row["speaker_role"] == "user" else "助手"
    return f"{local} {who}"


def display_line(row):
    return f"{display_label(row)} {json.dumps(row['content_clean'], ensure_ascii=False)}"
