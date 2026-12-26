"""Snapshot hashes and publication receipts; test_workspace.py publishes."""

from __future__ import annotations

import unittest

from radar_core.publication import PublicationReceipt, snapshot_revision


class SnapshotTests(unittest.TestCase):
    def test_canonical_json_preserves_list_order_and_unicode(self):
        self.assertEqual(snapshot_revision({"b": 2, "a": "遊戲"}),
                         snapshot_revision({"a": "遊戲", "b": 2}))
        self.assertNotEqual(snapshot_revision([1, 2]), snapshot_revision([2, 1]))
        self.assertEqual(len(snapshot_revision(None)), 64)

    def test_non_json_and_non_finite_inputs_are_rejected(self):
        for value in [float("nan"), float("inf"), {1: "value"}, (1, 2), {"a": object()}]:
            with self.subTest(value=repr(value)):
                with self.assertRaises((TypeError, ValueError)):
                    snapshot_revision(value)

    def test_receipt_round_trip_and_strict_evidence_fields(self):
        receipt = PublicationReceipt("source-a", "a" * 64, "b" * 40,
                                     "refs/heads/main", True, 2, "c" * 64)
        self.assertEqual(PublicationReceipt.from_dict(receipt.to_dict()), receipt)
        for field, value in [
            ("changed", 1), ("attempts", True), ("attempts", 0),
            ("published_revision", "main"), ("payload_revision", "x" * 64),
            ("target_snapshot_revision", ""), ("input_revision", " "),
            ("target_ref", "refs/tags/v1"), ("schema_version", True),
        ]:
            raw = receipt.to_dict()
            raw[field] = value
            with self.subTest(field=field, value=value):
                with self.assertRaises((TypeError, ValueError)):
                    PublicationReceipt.from_dict(raw)
        raw = receipt.to_dict()
        raw["published"] = True
        with self.assertRaises(ValueError):
            PublicationReceipt.from_dict(raw)
        del raw["published"]
        del raw["published_revision"]
        with self.assertRaises(ValueError):
            PublicationReceipt.from_dict(raw)


if __name__ == "__main__":
    unittest.main()
