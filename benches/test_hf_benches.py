"""Offline regression tests for the file-based HF adapters."""

import json
import unittest
from unittest.mock import patch

from hf_benches import bfcl_cases, longmemeval_cases, matches_call


class HuggingFaceBenchTests(unittest.TestCase):
    def test_function_and_arguments(self):
        reference = {"lookup": {"city": ["LA", "Los Angeles"], "exact": ["", True]}}
        self.assertTrue(
            matches_call(reference, {"name": "lookup", "arguments": {"city": "LA"}})
        )
        for output in [
            {"name": "book", "arguments": {"city": "LA"}},
            {"name": "lookup", "arguments": {"unexpected": "LA"}},
            {"name": "lookup", "arguments": {"exact": True}},
            {"name": "lookup", "arguments": {"city": "Los Angeles", "exact": 1}},
        ]:
            with self.subTest(output=output):
                self.assertFalse(matches_call(reference, output))

    def test_nested_bfcl_argument(self):
        ref = {"lookup": {"filters": [[{"age": [30, 31]}]]}}
        self.assertTrue(
            matches_call(
                ref, {"name": "lookup", "arguments": {"filters": [{"age": 31}]}}
            )
        )
        self.assertFalse(
            matches_call(
                ref, {"name": "lookup", "arguments": {"filters": [{"age": 32}]}}
            )
        )

    def test_bfcl_joins_reference_by_id(self):
        questions = [
            {"id": i, "question": [[{"role": "user", "content": i}]], "function": []}
            for i in ("east", "west")
        ]
        refs = [{"id": i, "ground_truth": [{i: {}}]} for i in ("west", "east")]
        files = {
            name: "\n".join(map(json.dumps, rows)).encode()
            for name, rows in [("bfcl", questions), ("bfcl-answers", refs)]
        }
        with patch("hf_benches.checked_data", side_effect=files.__getitem__):
            cases = bfcl_cases(7, 2)
        for case in cases:
            self.assertEqual(case["call_reference"], {case["id"]: {}})
            self.assertEqual(
                set(case["files"]["request.json"]), {"messages", "functions"}
            )

    def test_numeric_oracle_input_contains_only_conversation_and_question(self):
        row = {
            "question_id": "ok",
            "question": "How many visits?",
            "answer": "4",
            "question_date": "2024/11/01",
            "haystack_dates": ["2024/10/31"],
            "answer_session_ids": ["answer-session"],
            "haystack_sessions": [
                [{"role": "user", "content": "I made four visits.", "has_answer": True}]
            ],
        }
        data = [
            row,
            {**row, "question_id": "other_abs"},
            {**row, "question_id": "text", "answer": "four"},
        ]
        with patch("hf_benches.checked_data", return_value=json.dumps(data).encode()):
            (case,) = longmemeval_cases(42, 10)
        self.assertEqual(case["id"], "ok")
        self.assertEqual(case["expected_changes"]["answer.json"], {"answer": 4})
        self.assertEqual(
            case["files"]["history.json"],
            {
                "question": row["question"],
                "question_date": row["question_date"],
                "sessions": [
                    {
                        "date": row["haystack_dates"][0],
                        "messages": [
                            {"role": "user", "content": "I made four visits."}
                        ],
                    }
                ],
            },
        )
