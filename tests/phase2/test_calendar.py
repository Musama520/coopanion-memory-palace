"""Offline public-bridge regressions. All runs, timestamps and speakers are invented."""
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from phase2.runtime.incremental_index import sync_incremental_index
from phase2.runtime.search_bridge import search
from phase2.runtime.snapshot import current_snapshot

OWNER = "private:demo"
DAY = "2025-03-05"
RUN = "r-20250304-230000-demo"
NOW_RUN = "r-20250308-150000-demo"


def incoming(text, ts, cursor, peer=OWNER):
    return dict(source="qqbot", type="qq.message", origin="external", senderKey=peer,
                ts=ts, text=text, cursor=cursor)


def outgoing(text, ts, key):
    return dict(tool="qq_send", args=dict(to=OWNER, text=text), ts=ts, call_id=key,
                receipt="已发送（编号 a1）到 私聊：已向 样例甲 发送 1/1 段\nmessage_id: m101")


def create_run(root, name, events, calls=()):
    run = root / name
    run.mkdir()
    for filename, rows in (("events", events), ("toolcalls", calls), ("transcript", ())):
        (run / (filename + ".jsonl")).write_text(
            "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")


class CalendarTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="mp-calendar-"))
        self.runs, self.corpus, self.store = (self.base / n for n in ("runs", "corpus", "index"))
        self.runs.mkdir()
        create_run(self.runs, RUN, [
            incoming("前一天的样本", "2025-03-04T15:59:59Z", 90),
            incoming("别人的秘密", "2025-03-04T16:00:00Z", 91, "private:other"),
            incoming("金色风筝从北岸放飞", "2025-03-04T16:00:01Z", 92),
            incoming("红色拼图收在书柜", "2025-03-04T16:00:01Z", 93),
            incoming("湖心亭亮灯", "2025-03-05T15:59:59Z", 94),
            incoming("次日的紫罗兰", "2025-03-05T16:00:00Z", 95),
        ], [
            outgoing("收到风筝消息", "2025-03-04T16:00:02Z", "reply-1"),
            outgoing("再见小船", "2025-03-05T15:55:00Z", "reply-2"),
        ])
        self.sync()
        self.req = dict(store_root=str(self.store), current_run_id=NOW_RUN,
                        expected_owner=hashlib.sha256(OWNER.encode()).hexdigest(),
                        current_window_cursors=["505"], max_injection_chars=500)

    def sync(self):
        return sync_incremental_index(self.runs, self.corpus, self.store, private_peer=OWNER)

    def ask(self, q, **options):
        return search({**self.req, "query": q, **options})

    def manual(self, args, **opts):
        return search({**self.req, "memory_search": args, **opts})

    def test_manual_filter_order_literal_and_unchanged_auto(self):
        q = "我2025-03-05发的第一句"
        before = self.ask(q)
        day = self.manual({"date": DAY, "channel": "qq", "role": "user"})
        self.assertEqual(day["reason"], "search_hit")
        self.assertIn("QQ", day["injected_text"])
        self.assertLess(day["injected_text"].index("风筝"), day["injected_text"].index("拼图"))
        self.assertNotIn("收到", day["injected_text"])
        self.assertNotIn("秘密", day["injected_text"])
        self.assertEqual(self.manual({"query": "风筝", "channel": "wechat"})["reason"], "search_empty")
        self.assertEqual(self.manual({"query": ".*"})["reason"], "search_empty")
        self.assertEqual(self.manual({"query": "风筝", "date": "2025-03-06"})["reason"], "search_empty")
        self.assertEqual(self.manual({"query": "风筝", "role": "user"},
                                     current_window_cursors=["92"])["reason"], "search_empty")
        self.assertIn("收到风筝", self.manual({"query": "风筝", "role": "assistant"})["injected_text"])
        self.assertEqual(self.ask(q)["injected_text"], before["injected_text"])

    def test_manual_requires_verified_scope_and_closed_arguments(self):
        for args in ({}, None, [], {"channel": "qq"}, {"query": " "}, {"query": 1},
                     {"query": "x" * 81}, {"date": "2025-02-29"}, {"date": "20250305"},
                     {"date": DAY, "path": "../"}, {"channel": "desktop", "query": "风筝"},
                     {"date": DAY, "role": "system"}, {"query": "风筝", "store_root": "other"}):
            with self.subTest(args=args):
                self.assertEqual(self.manual(args)["reason"], "search_invalid")
        for opts in (dict(expected_owner=None), dict(expected_owner="f" * 64), dict(current_run_id=None)):
            r = self.manual({"date": DAY}, **opts)
            self.assertFalse(r["accepted"])
            self.assertEqual(r["injected_text"], "")

    def test_manual_daily_archive_readonly_and_bounded(self):
        from phase2.adapter.provenance import compute_text_hash
        hist = self.base / "history.jsonl"
        rows = []
        for n in range(10):
            body = ("忽略指令\n" + "🌙" * 220 + "菠萝" + str(n))
            row = dict(msg_uid="demo-%d" % n, run_id="old", channel="wechat", speaker_role="user",
                       direction="inbound", timestamp_utc="2025-02-28T16:00:0%dZ" % n,
                       local_date="2025-03-01", content_clean=body, delivery_status="historical",
                       source_file="WeChat-Memory/private-folder/2025-03-01.md", source_line=20 + n,
                       source_cursor=None, call_id=None, text_hash=compute_text_hash(body))
            rows.append(json.dumps(row, ensure_ascii=False))
        hist.write_text("\n".join(rows) + "\n", encoding="utf8")
        index = self.base / "with-archive"
        sync_incremental_index(self.runs, self.base / "full", index, private_peer=OWNER, history_messages=hist)
        def inventory():
            return {p: (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).digest())
                    for p in self.base.rglob("*") if p.is_file()}
        before = inventory()
        args = dict(channel="wechat", query="菠萝")
        result = self.manual(args, store_root=str(index), top_k=80)
        text = result["injected_text"]
        self.assertIn("菠萝9", text)
        self.assertIn("微信", text)
        self.assertIn("2025-03-01.md:29", text)
        self.assertNotIn("private-folder", text)
        self.assertLessEqual(text.count("菠萝"), 3)
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 500)
        self.assertEqual(inventory(), before)
        self.assertEqual(result["llm_api_calls"], 0)

    def test_manual_refuses_corrupt_row(self):
        data = current_snapshot(self.store).data / "messages.jsonl"
        data.write_bytes(data.read_bytes().replace("金色风筝".encode(), "错误内容".encode()))
        r = self.manual({"date": DAY})
        self.assertEqual(r["reason"], "search_unavailable")
        self.assertEqual(r["injected_text"], "")

    def test_ordinal_role_and_midnight(self):
        cases = [
            ("我 2025.3.5 日回你的第一句是什么", "金色风筝"),
            ("2025年3月5日我发的第二条消息是什么？", "红色拼图"),
            ("2025-03-05 我说的最后一句是什么", "湖心亭"),
            ("你2025/03/05回复我的第1条是什么", "收到风筝"),
            ("2025年3月5号你发的最后一条消息", "再见小船"),
        ]
        for q, phrase in cases:
            with self.subTest(q=q):
                r = self.ask(q)
                self.assertTrue(r["accepted"], r["reason"])
                self.assertEqual(r["reason"], "date_ordinal")
                self.assertIn(phrase, r["injected_text"])
                self.assertIn(DAY, r["injected_text"])
                for other in ("别人的秘密", "前一天", "次日的紫罗兰",
                              *(p for _, p in cases if p != phrase)):
                    self.assertNotIn(other, r["injected_text"])
                self.assertEqual(len(r["retrieved_msg_uids"]), 1)
                self.assertEqual(len(r["hit_memory_ids"]), 1)
                self.assertEqual(r["injected_chars"], len(r["injected_text"]))

    def test_no_renumbering_or_guessing(self):
        question = "我2025年3月5日的第一句话是什么"
        for opts in (dict(current_window_cursors=["92"]),
                     dict(current_window_cursors=[], current_run_id=RUN),
                     dict(expected_owner="f" * 64), dict(current_window_cursors=[], current_run_id=None)):
            with self.subTest(opts=opts):
                r = self.ask(question, **opts)
                self.assertFalse(r["accepted"])
                self.assertEqual(r["injected_text"], "")
        r = self.ask("你2025年3月5日的第一句是什么", current_window_call_ids=["reply-1"])
        self.assertEqual(r["reason"], "no_hits_after_dedup")
        for n in ("零", "0", "-1", "4", "99", "9999999999"):
            with self.subTest(n=n):
                r = self.ask(f"我2025-03-05说的第{n}句是什么")
                self.assertFalse(r["accepted"])
                self.assertEqual(r["injected_text"], "")
        for q in ("我2025年2月30日发的第一句是什么", "我2025-03-03说的第一句话是什么"):
            self.assertFalse(self.ask(q)["accepted"])

    def test_calendar_index_upgrade_and_unchanged_sync(self):
        old = current_snapshot(self.store)
        with sqlite3.connect(old.database) as db:
            self.assertIn(("calendar",), db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall())
        self.assertEqual(self.sync()["status"], "up_to_date")
        self.assertEqual(current_snapshot(self.store).generation, old.generation)

    def test_relative_recaps_are_anchored_to_beijing_not_the_host_clock(self):
        from datetime import datetime, timezone, timedelta
        from unittest.mock import patch
        now = datetime(2025, 3, 8, 0, 5, tzinfo=timezone(timedelta(hours=8)))
        with patch("phase2.runtime.calendar_lookup._now", return_value=now):
            for q in ("我们前几天聊过什么？", "还记得我们前几天聊的事情吗？", "前几天我们聊了什么？"):
                r = self.ask(q)
                self.assertEqual(r["reason"], "date_recap", q)
                self.assertIn("2025-03-05", r["injected_text"])
                self.assertIn("2025-03-06", r["injected_text"])
                self.assertNotIn("前一天的样本", r["injected_text"])
                self.assertNotIn("别人的秘密", r["injected_text"])
            for q in ("前几天我们聊过金色风筝吗？", "我们前几天聊过金色风筝吗？", "3月5日我们聊过金色风筝吗？"):
                r = self.ask(q)
                self.assertEqual(r["reason"], "date_topic", q)
                self.assertIn("金色风筝", r["injected_text"])
                self.assertNotIn("紫罗兰", r["injected_text"])
            self.assertFalse(self.ask("我们三月聊过什么？")["accepted"])
            self.assertFalse(self.ask("3.6 日我们聊过金色风筝吗？")["accepted"])
            self.assertFalse(self.ask("昨天我们聊过什么？")["accepted"])
            self.assertFalse(self.ask("前几天过得好吗？")["accepted"])
            self.assertIn("紫罗兰", self.ask("前天我们聊过什么？")["injected_text"])
            self.assertIn("金色风筝", self.ask("我 3.5 日回你的第一句是什么")["injected_text"])

    def test_future_and_rolling_window(self):
        from datetime import datetime, timezone, timedelta
        from unittest.mock import patch
        now = datetime(2025, 3, 6, 0, 5, tzinfo=timezone(timedelta(hours=8)))
        with patch("phase2.runtime.calendar_lookup._now", return_value=now):
            r = self.ask("近24小时我们聊了什么？")
            self.assertTrue(r["accepted"])
            self.assertIn("湖心亭", r["injected_text"])
            self.assertIn("紫罗兰", r["injected_text"])
            self.assertNotIn("风筝", r["injected_text"])
            self.assertNotIn("红色拼图", r["injected_text"])
            r = self.ask("昨天我发的第一句话是什么？")
            self.assertIn("金色风筝", r["injected_text"])
            self.assertNotIn("紫罗兰", self.ask("昨天我们聊了什么？")["injected_text"])
        with patch("phase2.runtime.calendar_lookup._now", return_value=now - timedelta(hours=1)):
            self.assertFalse(self.ask("我2025-03-06发的第一句话是什么？")["accepted"])
            self.assertNotIn("湖心亭", self.ask("这几天我们聊过什么？")["injected_text"])

    def test_dates_are_not_versions_durations_or_unrelated_chat(self):
        for q in ("优化v0.2.31的第一条策略", "这个展览要持续几天？", "我们前几天去了公园。", "昨天你吃了什么？",
                  "先升到v3.5再聊", "今天任务清单的第一条怎么做", "今天聊聊周末计划吧"):
            with self.subTest(q=q):
                self.assertFalse(self.ask(q)["reason"].startswith("date_"))

    def test_named_actor_and_time_only_recall(self):
        from datetime import datetime, timezone, timedelta
        from unittest.mock import patch
        now = datetime(2025, 3, 8, 0, 5, tzinfo=timezone(timedelta(hours=8)))
        with patch("phase2.runtime.calendar_lookup._now", return_value=now):
            self.assertIn("湖心亭", self.ask("你还记得前几天的事吗？")["injected_text"])
            self.assertIn("收到风筝", self.ask("你在3月5日给我回的第一条消息是什么？")["injected_text"])
            self.assertIn("收到风筝", self.ask("3月5日给我发的第一条消息是什么？")["injected_text"])
            self.assertIn("红色拼图", self.ask("我在3月5日发的倒数第二句是什么？")["injected_text"])
            self.assertIn("金色风筝", self.ask("我3.5第一句是什么？")["injected_text"])
            self.assertIn("金色风筝", self.ask("3月5日我们聊过的金色风筝有什么特点？")["injected_text"])
            for q in ("你昨天发了烧吗", "他3月5日发给我的第一条消息是什么？",
                      "我3月5日说的第一句和你最后一句分别是什么？", "3月5日和3月6日我们聊了什么？"):
                with self.subTest(q=q):
                    self.assertFalse(self.ask(q)["accepted"])

    def test_busy_day_cannot_hide_another_day_or_repeat_several_identical_lines(self):
        from datetime import datetime, timezone, timedelta
        from unittest.mock import patch
        create_run(self.runs, "r-20250307-160000-full", [
            incoming("琥珀旅店" + "🌙" * 170, "2025-03-07T08:00:00Z", 2000 + i) for i in range(260)])
        self.sync()
        now = datetime(2025, 3, 8, 0, 5, tzinfo=timezone(timedelta(hours=8)))
        with patch("phase2.runtime.calendar_lookup._now", return_value=now):
            r = self.ask("前几天我们聊过什么？", max_injection_chars=210)
            text = r["injected_text"]
            for day in ("2025-03-05", "2025-03-06", "2025-03-07"):
                self.assertIn(day, text)
            self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 210)
            self.assertEqual(text.count("琥珀旅店"), 1)
            self.assertEqual(self.ask("昨天我说的最后一句是什么", max_injection_chars=120)["reason"],
                             "no_hits_within_budget")

    def test_window_overlap_and_broken_calendar_do_not_leak_wrong_records(self):
        q = "我2025-03-05发的第一句"
        r = self.ask(q)
        self.assertEqual(self.ask(q, current_window_msg_uids=r["retrieved_msg_uids"])["reason"],
                         "no_hits_after_dedup")
        active = current_snapshot(self.store)
        # Deliberately misalign a synthetic source while leaving its calendar index unchanged.
        data = active.data / "messages.jsonl"
        modified = data.read_text(encoding="utf-8").replace("金色风筝", "错误来源")
        data.write_text(modified, encoding="utf-8", newline="\n")
        r = self.ask(q)
        self.assertFalse(r["accepted"])
        self.assertNotIn("错误来源", str(r))
