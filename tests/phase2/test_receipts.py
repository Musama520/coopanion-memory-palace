import sys
import unittest
from pathlib import Path


if __package__ == "phase2":
    sys.modules[__package__].__path__.append(str(Path(__file__).resolve().parents[2] / "phase2"))

from phase2.adapter.receipts import evaluate_receipt


class ReceiptTests(unittest.TestCase):
    def qq(self, receipt, *, failed=False, text="first\n\nsecond\n\nthird", to="private:synthetic"):
        return evaluate_receipt("qq_send", {"to": to, "text": text}, receipt, failed)

    def assert_excluded(self, result, status, reason=None):
        self.assertEqual(result.status, status)
        self.assertFalse(result.indexable)
        self.assertEqual(result.confirmed_segments, [])
        if reason is not None:
            self.assertEqual(result.reason, reason)

    def test_qq_full_delivery_requires_explicit_proof(self):
        prefix = "已发送（编号 synthetic）到 私聊：已向 测试 发送 3/3 段"
        for receipt in (
            prefix + "\nmessage_id: 11, 22, 33",
            prefix + "\nmessage_id: -11",
            "delivered message_id: synthetic-id",
            {"status": "delivered", "message_ids": [33]},
            '{"status":"delivered","delivery_proof":true}',
        ):
            with self.subTest(receipt=receipt):
                result = self.qq(receipt)
                self.assertEqual(result.status, "delivered")
                self.assertTrue(result.indexable)
                self.assertEqual(result.confirmed_segments, ["first\n\nsecond\n\nthird"])
        for receipt in (prefix, prefix + "\nmessage_id:\nerror", "delivered", "not delivered message_id: 11",
                        "validation: delivered message_id: 11"):
            with self.subTest(receipt=receipt):
                self.assert_excluded(self.qq(receipt), "unknown")
        self.assert_excluded(self.qq(prefix + "\nmessage_id: 11", failed=True), "failed")

    def test_qq_partial_maps_only_delivered_prefix_even_on_failure(self):
        result = self.qq("已发送（编号 synthetic）到 私聊：已向 测试 发送 2/3 段\nmessage_id: 11, 22", failed=True)
        self.assertEqual(result.status, "partial")
        self.assertTrue(result.indexable)
        self.assertEqual(result.confirmed_segments, ["first", "second"])
        self.assertEqual(result.message_ids, ["11", "22"])

        result = self.qq("partial 2/3\nmessage_id: id1\nmessage_id: id2", text="one\n\ntwo\nthree\n")
        self.assertEqual(result.confirmed_segments, ["one", "two"])
        paragraphs = self.qq({"status": "partial 1/2", "message_ids": [123]}, text="a\nb\n\nc\nd")
        self.assertEqual(paragraphs.confirmed_segments, ["a\nb"])

    def test_qq_full_receipt_with_inline_reference_note(self):
        prefix = "已发送（编号 fixture）到 测试：已向 测试 发送 3/3 段。（message_id: 101, 102, 103"
        for suffix in ("，可用 #编号 引用回复）", " 可用 #编号 引用回复", "）", ")", "。"):
            with self.subTest(suffix=suffix):
                result = self.qq(prefix + suffix)
                self.assertEqual(result.status, "delivered")
                self.assertTrue(result.indexable)
                self.assertEqual(result.message_ids, ["101", "102", "103"])
                self.assertEqual(result.confirmed_segments, ["first\n\nsecond\n\nthird"])

    def test_qq_partial_receipt_with_inline_reference_note(self):
        receipt = (
            "未能发送（编号 fixture）到 测试：已向 测试 发送 2/3 段"
            "（有 1 段发送失败，可能因 NapCat 断连或图片获取失败）。"
            "（message_id: 101, 102，可用 #编号 引用回复）"
        )
        result = self.qq(receipt, failed=True)
        self.assertEqual(result.status, "partial")
        self.assertTrue(result.indexable)
        self.assertEqual(result.message_ids, ["101", "102"])
        self.assertEqual(result.confirmed_segments, ["first", "second"])

    def test_qq_reference_note_does_not_hide_invalid_ids(self):
        prefix = "已发送（编号 fixture）到 测试：已向 测试 发送 3/3 段。（message_id: "
        suffix = "，可用 #编号 引用回复）"
        for value in ("", "101,", "101,, 103", "101, invalid/id"):
            with self.subTest(value=value):
                self.assert_excluded(self.qq(prefix + value + suffix), "unknown", "missing_delivery_proof")

    def test_qq_unmapped_partial_with_bad_segments_or_message_ids(self):
        for receipt, text in (
            ("partial 2/3 message_id: 11,22", "cannot map"),
            ("partial 2/3 message_id: 11", "a\nb\nc"),
            ("partial 2/3 message_id: 11,11", "a\nb\nc"),
            ("partial 2/3 message_id: 11,22,33", "a\nb\nc"),
            ("partial 2/3", "a\nb\nc"),
        ):
            with self.subTest(receipt=receipt, text=text):
                self.assert_excluded(self.qq(receipt, text=text), "partial", "partial_unmapped")

    def test_qq_failure_unconfirmed_and_unknown_receipts(self):
        for receipt, failed, status in (
            ("发送 0/3 段", False, "failed"),
            ("0/3", None, "failed"),
            (None, True, "failed"),
            ("unconfirmed", False, "unconfirmed"),
            ("unconfirmed", True, "failed"),
            ({"state": "REVIEW_OR_DISABLED"}, None, "unconfirmed"),
            ("to 格式应为 ...", False, "unknown"),
            ({"status": "some error", "message_id": "11"}, None, "unknown"),
            (None, None, "unknown"),
            ("unparseable", False, "unknown"),
        ):
            with self.subTest(receipt=receipt, failed=failed):
                self.assert_excluded(self.qq(receipt, failed=failed), status)
        self.assert_excluded(self.qq("delivered message_id: 11", to="group:fixture"), "unknown", "non_private_target")

    def test_pet_say_requires_proof_and_reads_only_script(self):
        args = {"script": "【平静, 坐下】  你好\n我在", "text": "unused"}
        for receipt in ("已开始显示内容", "已排队", "delivered"):
            result = evaluate_receipt("pet_say", args, receipt, False)
            self.assertTrue(result.indexable)
            self.assertEqual(result.status, "delivered")
            self.assertEqual(result.confirmed_segments, ["你好\n我在"])
        for receipt, failed, status in (
            ("[pet_say 没执行] unavailable", False, "failed"),
            ("已排队", True, "failed"),
            ("ignored", False, "unknown"),
        ):
            self.assert_excluded(evaluate_receipt("pet_say", args, receipt, failed), status)
        self.assert_excluded(evaluate_receipt("pet_say", {"text": "unused"}, "已排队", False), "delivered", "empty_content")

    def test_console_send_accepts_sent_and_explicit_delivery(self):
        for receipt in ("[sent] sent to console", "[delivered]", "delivered"):
            result = evaluate_receipt("console_send", '{"text":"console reply"}', receipt, None)
            self.assertEqual(result.status, "delivered")
            self.assertTrue(result.indexable)
            self.assertEqual(result.confirmed_segments, ["console reply"])
        for receipt, failed, status in (("no proof", False, "unknown"), ("[sent]", True, "failed")):
            self.assert_excluded(evaluate_receipt("console_send", {"text": "reply"}, receipt, failed), status)
