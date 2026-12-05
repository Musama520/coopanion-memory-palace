"""Interpret only delivery evidence supported by the three send tools."""

import re
from dataclasses import dataclass, field
from typing import Literal

from scripts.phase2.scan_runs import embedded_json, objects


ReceiptStatus = Literal["delivered", "partial", "failed", "unconfirmed", "unknown"]
TOOLS = {"qq_send": "qq", "pet_say": "desktop_typed", "console_send": "console"}
FULL_QQ = re.compile(r"^已发送（编号 [^）]+）到 [^：]+：已向 .+? 发送 ([0-9]{1,9})/([0-9]{1,9}) 段")
QQ_RATIO = re.compile(r"发送\s+([0-9]{1,9})/([0-9]{1,9})\s*段")
EXPLICIT_PARTIAL = re.compile(r"^\[?partial\s+([0-9]{1,9})/([0-9]{1,9})(?![0-9/])", re.I)
ZERO_RATIO = re.compile(r"(?<![\w/])0/[0-9]{1,9}(?![\w/])")
UNCONFIRMED = re.compile(r"\b(?:unconfirmed|REVIEW_OR_DISABLED)\b", re.I)
EXPLICIT_DELIVERED = re.compile(r"^(?:\[delivered\]|delivered\b)(?=\s|[:：,;]|$)", re.I)
ID_FIELD = re.compile(r"\bmessage_ids?[ \t]*[:：=][ \t]*", re.I)
ID_LIST_END = re.compile(r"[）)。]|(?:[,，][ \t]*)?可用")
ID_TOKEN = re.compile(r"(?:-[0-9]{1,255}|[A-Za-z0-9_][A-Za-z0-9_.:-]{0,255})")
STAGE_CUE = re.compile(r"^【[^】\r\n]{1,24}】\s*")


@dataclass(frozen=True)
class ReceiptResult:
    status: ReceiptStatus
    indexable: bool = False
    confirmed_segments: list[str] = field(default_factory=list)
    message_ids: list[str] = field(default_factory=list)
    reason: str = ""


def _id_values(value):
    if isinstance(value, str):
        values = re.split(r"\s*[,，、;；|]\s*|[ \t]+", value.strip().strip("[]()"))
    elif isinstance(value, list):
        values = value
    else:
        values = [value]
    ids = []
    for candidate in values:
        if type(candidate) is int:
            candidate = str(candidate)
        if not isinstance(candidate, str):
            return []
        candidate = candidate.strip("\"'")
        if not ID_TOKEN.fullmatch(candidate):
            return []
        ids.append(candidate)
    return ids


def _receipt_ids(text, fields):
    if fields:
        return _id_values(fields.get("message_ids", fields.get("message_id")))
    ids = []
    for match in ID_FIELD.finditer(text):
        end = text.find("\n", match.end())
        tail = text[match.end():end if end != -1 else len(text)]
        value, *following_fields = ID_FIELD.split(tail, maxsplit=1)
        value = value.strip()
        if following_fields and value.endswith((",", "，", ";", "；")):
            value = value[:-1]
        value = ID_LIST_END.split(value, maxsplit=1)[0]
        parsed = _id_values(value)
        if not parsed:
            return []
        ids.extend(parsed)
    return ids


def _segments(text, total):
    by_paragraph = [part.strip("\n") for part in re.split(r"\n(?:[ \t]*\n)+", text)]
    by_line = text.split("\n")
    for parts in (by_paragraph, by_line):
        nonempty = [part for part in parts if part.strip()]
        if len(nonempty) == total:
            return nonempty
    return []


def _qq_receipt(text, status_text, fields, receipt_text, failed):
    ratio = EXPLICIT_PARTIAL.match(status_text) or QQ_RATIO.search(receipt_text)
    if (ratio and int(ratio[1]) == 0) or ZERO_RATIO.search(receipt_text):
        return ReceiptResult("failed", reason="zero_delivered")
    if UNCONFIRMED.search(receipt_text) or UNCONFIRMED.search(status_text):
        if failed is True:
            return ReceiptResult("failed", reason="tool_failed")
        return ReceiptResult("unconfirmed", reason="unconfirmed_receipt")

    ids = _receipt_ids(receipt_text, fields)
    if ratio:
        confirmed, total = map(int, ratio.groups())
        if 0 < confirmed < total:
            segments = _segments(text, total)
            if len(segments) == total and len(ids) == confirmed and len(set(ids)) == confirmed:
                return ReceiptResult("partial", True, segments[:confirmed], ids, "partial_delivered")
            return ReceiptResult("partial", message_ids=ids, reason="partial_unmapped")
    if failed is True:
        return ReceiptResult("failed", reason="tool_failed")

    full = FULL_QQ.match(receipt_text)
    if full and int(full[1]) == int(full[2]) > 0 and ids:
        return _delivered(text, ids)
    has_proof = bool(ids) or fields.get("delivery_proof") is True
    if not ratio and EXPLICIT_DELIVERED.match(status_text) and has_proof:
        return _delivered(text, ids)
    return ReceiptResult("unknown", reason="missing_delivery_proof")


def _delivered(text, ids=None):
    if not text.strip():
        return ReceiptResult("delivered", message_ids=ids or [], reason="empty_content")
    return ReceiptResult("delivered", True, [text], ids or [], "delivery_confirmed")


def evaluate_receipt(tool, args, receipt, failed):
    """Return a delivery decision and only segments confirmed by the receipt."""
    if not isinstance(tool, str) or tool not in TOOLS:
        return ReceiptResult("unknown", reason="unsupported_tool")
    args = objects(embedded_json(args))
    if tool == "qq_send":
        target = args.get("to")
        if not isinstance(target, str) or not target.startswith("private:"):
            return ReceiptResult("unknown", reason="non_private_target")

    text = args.get("script" if tool == "pet_say" else "text")
    text = text.replace("\r\n", "\n").replace("\r", "\n") if isinstance(text, str) else ""
    receipt = embedded_json(receipt)
    fields = objects(receipt)
    receipt_text = receipt.strip() if isinstance(receipt, str) else ""
    status_text = receipt_text
    for key in ("status", "state", "delivery_status", "result"):
        value = fields.get(key)
        if isinstance(value, str) and value.strip():
            status_text = value.strip()
            break

    if failed is not None and type(failed) is not bool:
        return ReceiptResult("unknown", reason="invalid_failure_flag")
    if tool == "qq_send":
        return _qq_receipt(text, status_text, fields, receipt_text, failed)
    if failed or (tool == "pet_say" and status_text.startswith("[pet_say 没执行]")):
        return ReceiptResult("failed", reason="tool_failed")
    if UNCONFIRMED.search(status_text):
        return ReceiptResult("unconfirmed", reason="unconfirmed_receipt")

    prefixes = ("已开始显示", "已排队") if tool == "pet_say" else ("[sent]",)
    if status_text.startswith(prefixes) or EXPLICIT_DELIVERED.match(status_text):
        if tool == "pet_say":
            text = STAGE_CUE.sub("", text.lstrip(), count=1)
        return _delivered(text)
    return ReceiptResult("unknown", reason="missing_delivery_proof")
