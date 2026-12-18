#!/usr/bin/env python3
"""Regression tests for R-03 regex backtracking guards."""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
TESTS_DIR = str(REPO_ROOT / "tests")
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

import evaluate_scenario_outputs as scorer  # noqa: E402
import validate_skill_contracts as contracts  # noqa: E402
from contract_checks import freshness  # noqa: E402


class RegexDosSafetyTest(unittest.TestCase):
    def test_statute_names_preserve_real_matches(self) -> None:
        text = (
            "민법, 상법, 형법, 헌법, 개인정보보호법, "
            "긴급신고의관리및운영에관한법, 가나다라법을 검토한다."
        )
        self.assertEqual(
            scorer.statute_names(text),
            {
                "민법",
                "상법",
                "형법",
                "헌법",
                "개인정보보호법",
                "긴급신고의관리및운영에관한법",
                "가나다라법",
            },
        )
        self.assertEqual(scorer.STATUTE_NAME.findall("민법상법형법"), ["민법", "상법", "형법"])

    def test_statute_name_is_linear_on_long_non_matching_run(self) -> None:
        payload = "가" * 50000
        started = time.perf_counter()
        result = scorer.STATUTE_NAME.findall(payload)
        elapsed = time.perf_counter() - started
        self.assertEqual(result, [])
        self.assertEqual(scorer.statute_names(payload), set())
        self.assertLess(elapsed, 0.2)

    def test_evaluate_legal_patterns_normal_and_linear(self) -> None:
        self.assertTrue(scorer.LEGAL_BASIS_BINDING.search("민법상 책임"))
        self.assertTrue(scorer.LEGAL_ARTICLE_REFERENCE.search("민법 제10조"))
        payload = "가" * 50000
        started = time.perf_counter()
        self.assertIsNone(scorer.LEGAL_BASIS_BINDING.search(payload))
        self.assertIsNone(scorer.LEGAL_ARTICLE_REFERENCE.search(payload))
        self.assertLess(time.perf_counter() - started, 0.2)

    def test_freshness_amount_pattern_matches_formatted_amounts(self) -> None:
        amount_pattern = next(
            pattern
            for pattern in freshness.VOLATILE_REFERENCE_PATTERNS
            if "억원" in pattern.pattern
        )
        self.assertEqual(amount_pattern.search("매출 1,000억원").group(0), "1,000억원")
        self.assertEqual(amount_pattern.search("매출 12,345억원").group(0), "12,345억원")
        self.assertIsNone(amount_pattern.search("매출 1,00억원"))

    def test_volatile_doc_count_patterns_match_formatted_counts(self) -> None:
        count_pattern = next(
            pattern
            for pattern in contracts.VOLATILE_DOC_PATTERNS
            if "건|파일" in pattern.pattern
        )
        self.assertEqual(count_pattern.search("접수 12,345건").group(0), "12,345건")
        self.assertEqual(count_pattern.search("첨부 100파일").group(0), "100파일")
        self.assertIsNone(count_pattern.search("접수 12,34건"))

    def test_volatile_patterns_are_linear_on_pathological_inputs(self) -> None:
        comma_payload = "1" + ",111" * 20000
        digit_payload = "1" * 50000
        patterns = [
            *freshness.VOLATILE_REFERENCE_PATTERNS,
            *contracts.VOLATILE_DOC_PATTERNS,
        ]
        started = time.perf_counter()
        for pattern in patterns:
            pattern.search(comma_payload)
            pattern.search(digit_payload)
        self.assertLess(time.perf_counter() - started, 0.2)

    def test_comma_group_patterns_are_linear_on_pathological_input(self) -> None:
        payload = "1" + ",111" * 20000
        freshness_amount = next(
            pattern
            for pattern in freshness.VOLATILE_REFERENCE_PATTERNS
            if "억원" in pattern.pattern
        )
        doc_count = next(
            pattern
            for pattern in contracts.VOLATILE_DOC_PATTERNS
            if "건|파일" in pattern.pattern
        )
        started = time.perf_counter()
        self.assertIsNone(freshness_amount.search(payload))
        self.assertIsNone(doc_count.search(payload))
        self.assertLess(time.perf_counter() - started, 0.2)


if __name__ == "__main__":
    unittest.main()
