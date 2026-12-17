#!/usr/bin/env python3
"""Synthetic recovery boundaries for the source-reachability workflow."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / ".github" / "scripts" / "source_reachability_state.py"
SPEC = importlib.util.spec_from_file_location("source_reachability_state", MODULE_PATH)
assert SPEC and SPEC.loader
state = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = state
SPEC.loader.exec_module(state)


def result(*checks: tuple[str, str]) -> dict[str, object]:
    statuses = [status for _axis, status in checks]
    overall = "FAIL" if "FAIL" in statuses else "WARN" if "WARN" in statuses else "OK"
    return {
        "result": overall,
        "summary": f"RESULT: {overall}",
        "checks": [
            {"axis": axis, "status": status, "detail": "synthetic"}
            for axis, status in checks
        ],
    }


def bot_history(*, complete: bool = True, failed_axes: list[str]) -> dict[str, object]:
    return {
        "author": {"login": "github-actions"},
        "body": state.encode_state(complete=complete, failed_axes=failed_axes),
        "comments": [],
    }


def raw_marker(payload: object) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    encoded = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return f"{state.STATE_PREFIX}{encoded} -->"


class RecoveryDecisionTest(unittest.TestCase):
    def test_fail_then_warn_preserves_the_axis_and_defers_recovery(self) -> None:
        decision = state.evaluate(
            [result(("axis-a", "FAIL")), result(("axis-a", "WARN"))],
            existing_issue=True,
            issue_history=bot_history(failed_axes=["axis-a"]),
        )
        self.assertEqual("defer", decision["action"])
        self.assertEqual("recovery_unconfirmed", decision["reason"])
        self.assertEqual(["axis-a"], decision["unresolved_axes"])
        self.assertEqual(2, decision["attempt_count"])

        next_history = {
            "author": {"login": "github-actions"},
            "body": decision["state_marker"],
            "comments": [],
        }
        self.assertEqual(
            ["axis-a"], state.latest_trusted_state(next_history)["failed_axes"]
        )

    def test_fail_then_same_axis_ok_records_recovery(self) -> None:
        decision = state.evaluate(
            [
                result(("axis-a", "FAIL"), ("accepted-warning", "WARN")),
                result(("axis-a", "OK"), ("accepted-warning", "WARN")),
            ],
            existing_issue=True,
            issue_history=bot_history(failed_axes=["axis-a"]),
        )
        self.assertEqual("recover", decision["action"])
        self.assertTrue(decision["can_close"])
        self.assertEqual(["axis-a"], decision["recovered_axes"])

    def test_unrelated_warn_does_not_block_a_confirmed_axis(self) -> None:
        decision = state.evaluate(
            [result(("axis-a", "OK"), ("axis-b", "WARN"))],
            existing_issue=True,
            issue_history=bot_history(failed_axes=["axis-a"]),
        )
        self.assertEqual("recover", decision["action"])

    def test_existing_issue_without_state_is_not_closed(self) -> None:
        history = {
            "author": {"login": "github-actions"},
            "body": "old report without structured state",
            "comments": [],
        }
        decision = state.evaluate(
            [result(("axis-a", "OK"))],
            existing_issue=True,
            issue_history=history,
        )
        self.assertEqual("defer", decision["action"])
        self.assertEqual("missing_prior_state", decision["reason"])

    def test_no_issue_and_warn_does_not_manufacture_recovery(self) -> None:
        decision = state.evaluate(
            [result(("axis-a", "WARN"))],
            existing_issue=False,
        )
        self.assertEqual("none", decision["action"])
        self.assertFalse(decision["can_close"])

    def test_new_final_failure_gets_complete_tracking_state(self) -> None:
        decision = state.evaluate(
            [result(("axis-a", "FAIL"))],
            existing_issue=False,
        )
        self.assertEqual("failure", decision["action"])
        self.assertTrue(decision["state_complete"])

        history = {
            "author": {"login": "github-actions[bot]"},
            "body": decision["state_marker"],
            "comments": [],
        }
        self.assertEqual(
            ["axis-a"], state.latest_trusted_state(history)["failed_axes"]
        )

    def test_new_failure_keeps_a_previously_failed_deferred_axis(self) -> None:
        decision = state.evaluate(
            [result(("axis-a", "WARN"), ("axis-b", "FAIL"))],
            existing_issue=True,
            issue_history=bot_history(failed_axes=["axis-a"]),
        )
        self.assertEqual("failure", decision["action"])
        self.assertEqual(["axis-a", "axis-b"], decision["unresolved_axes"])

        history = {
            "author": {"login": "github-actions"},
            "body": decision["state_marker"],
            "comments": [],
        }
        self.assertEqual(
            ["axis-a", "axis-b"],
            state.latest_trusted_state(history)["failed_axes"],
        )

    def test_human_comment_cannot_replace_bot_state(self) -> None:
        history = bot_history(failed_axes=["axis-a"])
        history["comments"] = [
            {
                "author": {"login": "someone-else"},
                "body": state.encode_state(complete=True, failed_axes=["axis-b"]),
            }
        ]
        self.assertEqual(
            ["axis-a"], state.latest_trusted_state(history)["failed_axes"]
        )

    def test_invalid_retry_result_makes_state_incomplete(self) -> None:
        decision = state.evaluate(
            [result(("axis-a", "FAIL")), {"not": "checker JSON"}],
            existing_issue=True,
            issue_history=bot_history(failed_axes=["axis-a"]),
        )
        self.assertEqual("defer", decision["action"])
        self.assertEqual("invalid_structured_result", decision["reason"])
        self.assertFalse(decision["state_complete"])

    def test_broken_attempt_does_not_permanently_block_later_valid_run(self) -> None:
        broken = state.evaluate(
            [result(("axis-a", "FAIL")), {"not": "checker JSON"}],
            existing_issue=True,
            issue_history=bot_history(failed_axes=["axis-a"]),
        )
        self.assertFalse(broken["state_complete"])
        broken_history = {
            "author": {"login": "github-actions"},
            "body": broken["state_marker"],
            "comments": [],
        }
        self.assertFalse(state.latest_trusted_state(broken_history)["complete"])

        recovered = state.evaluate(
            [result(("axis-a", "OK"))],
            existing_issue=True,
            issue_history=broken_history,
        )
        self.assertEqual("recover", recovered["action"])
        self.assertTrue(recovered["can_close"])
        self.assertTrue(recovered["state_complete"])
        next_history = {
            "author": {"login": "github-actions"},
            "body": recovered["state_marker"],
            "comments": [],
        }
        self.assertTrue(state.latest_trusted_state(next_history)["complete"])

    def test_invalid_retry_preserves_new_failures_from_valid_attempt(self) -> None:
        broken = state.evaluate(
            [result(("axis-a", "OK"), ("axis-b", "FAIL")), {"not": "checker JSON"}],
            existing_issue=True,
            issue_history=bot_history(failed_axes=["axis-a"]),
        )
        self.assertEqual("invalid_structured_result", broken["reason"])
        self.assertFalse(broken["state_complete"])
        self.assertEqual(["axis-a", "axis-b"], broken["unresolved_axes"])
        broken_history = {
            "author": {"login": "github-actions"},
            "body": broken["state_marker"],
            "comments": [],
        }
        self.assertEqual(
            ["axis-a", "axis-b"],
            state.latest_trusted_state(broken_history)["failed_axes"],
        )

        later = state.evaluate(
            [result(("axis-a", "OK"), ("axis-b", "WARN"))],
            existing_issue=True,
            issue_history=broken_history,
        )
        self.assertEqual("defer", later["action"])
        self.assertEqual("recovery_unconfirmed", later["reason"])
        self.assertFalse(later["can_close"])
        self.assertEqual(["axis-b"], later["unresolved_axes"])

    def test_main_preserves_new_failure_across_non_json_retry(self) -> None:
        history = bot_history(failed_axes=["axis-a"])
        with tempfile.TemporaryDirectory() as directory:
            history_path = Path(directory) / "history.json"

            def run(*contents: str) -> dict:
                history_path.write_text(json.dumps(history), encoding="utf-8")
                args = ["--existing-issue", "--issue-history", str(history_path)]
                for index, content in enumerate(contents, 1):
                    path = Path(directory) / f"result-attempt-{index}.json"
                    path.write_text(content, encoding="utf-8")
                    args.extend(["--result", str(path)])
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(0, state.main(args))
                decision = json.loads(output.getvalue())
                history["body"] = decision["state_marker"]
                return decision

            broken = run(
                json.dumps(result(("axis-a", "OK"), ("axis-b", "FAIL"))),
                "not JSON",
            )
            self.assertEqual("invalid_structured_result", broken["reason"])
            self.assertFalse(broken["can_close"])
            marker = state.latest_trusted_state(history)
            self.assertFalse(marker["complete"])
            self.assertEqual(["axis-a", "axis-b"], marker["failed_axes"])

            later = run(json.dumps(result(("axis-a", "OK"), ("axis-b", "WARN"))))
            self.assertTrue(later["state_complete"])
            self.assertFalse(later["can_close"])
            self.assertEqual("recovery_unconfirmed", later["reason"])
            self.assertEqual(["axis-b"], later["unresolved_axes"])

            recovered = run(json.dumps(result(("axis-a", "OK"), ("axis-b", "OK"))))
            self.assertTrue(recovered["can_close"])

    def test_cli_issue_bot_author_is_trusted_separately_from_comments(self) -> None:
        history = {
            "author": {"is_bot": True, "login": "app/github-actions"},
            "body": state.encode_state(complete=True, failed_axes=["axis-a"]),
            "comments": [],
        }
        decision = state.evaluate(
            [result(("axis-a", "OK"))],
            existing_issue=True,
            issue_history=history,
        )
        self.assertEqual("recover", decision["action"])
        self.assertTrue(decision["can_close"])
        self.assertEqual(
            ["axis-a"], state.latest_trusted_state(history)["failed_axes"]
        )

        comment_only = {
            "author": {"login": "someone-else"},
            "body": "human-opened issue without a bot marker",
            "comments": [
                {
                    "author": {"is_bot": True, "login": "app/github-actions"},
                    "body": state.encode_state(complete=True, failed_axes=["axis-a"]),
                }
            ],
        }
        decision = state.evaluate(
            [result(("axis-a", "OK"))],
            existing_issue=True,
            issue_history=comment_only,
        )
        self.assertEqual("recover", decision["action"])

    def test_partial_recovery_keeps_required_axes_until_close(self) -> None:
        initial = state.evaluate(
            [result(("axis-a", "FAIL"), ("axis-b", "FAIL"))],
            existing_issue=False,
        )
        self.assertEqual("failure", initial["action"])
        history = {
            "author": {"login": "github-actions"},
            "body": initial["state_marker"],
            "comments": [],
        }
        self.assertEqual(
            ["axis-a", "axis-b"],
            state.latest_trusted_state(history)["failed_axes"],
        )

        follow_up = state.evaluate(
            [result(("axis-a", "OK"), ("axis-b", "WARN"))],
            existing_issue=True,
            issue_history=history,
        )
        self.assertEqual("defer", follow_up["action"])
        self.assertEqual(["axis-b"], follow_up["unresolved_axes"])
        next_history = {
            "author": {"login": "github-actions"},
            "body": follow_up["state_marker"],
            "comments": [],
        }
        self.assertEqual(
            ["axis-a", "axis-b"],
            state.latest_trusted_state(next_history)["failed_axes"],
        )

        later = state.evaluate(
            [result(("axis-a", "WARN"), ("axis-b", "OK"))],
            existing_issue=True,
            issue_history=next_history,
        )
        self.assertEqual("defer", later["action"])
        self.assertFalse(later["can_close"])
        self.assertEqual(["axis-a"], later["unresolved_axes"])

    def test_latest_trusted_state_skips_invalid_markers_and_prefers_newest_bot_comment(
        self,
    ) -> None:
        invalid_markers = [
            raw_marker("not json"),
            raw_marker(
                {"version": 2, "complete": True, "failed_axes": ["axis-invalid"]}
            ),
            raw_marker(
                {"version": 1, "complete": "yes", "failed_axes": ["axis-invalid"]}
            ),
            raw_marker(
                {"version": 1, "complete": True, "failed_axes": ["axis-invalid", 3]}
            ),
        ]
        newest = state.encode_state(complete=True, failed_axes=["axis-comment"])
        history = {
            "author": {"login": "github-actions"},
            "body": "\n".join(
                [
                    *invalid_markers,
                    state.encode_state(complete=True, failed_axes=["axis-body"]),
                ]
            ),
            "comments": [
                {
                    "author": {"login": "github-actions"},
                    "body": state.encode_state(
                        complete=False, failed_axes=["axis-older"]
                    ),
                },
                {
                    "author": {"login": "github-actions"},
                    "body": f"{invalid_markers[0]}\n{newest}",
                },
                {
                    "author": {"login": "someone-else"},
                    "body": state.encode_state(
                        complete=True, failed_axes=["axis-human"]
                    ),
                },
            ],
        }
        self.assertEqual(
            {"version": 1, "complete": True, "failed_axes": ["axis-comment"]},
            state.latest_trusted_state(history),
        )
        self.assertIsNone(
            state.latest_trusted_state(
                {
                    "author": {"login": "github-actions"},
                    "body": "\n".join(invalid_markers),
                    "comments": [],
                }
            )
        )

    def test_invalid_attempt_shapes_fail_closed_and_preserve_prior_axes(self) -> None:
        invalid_attempts = [
            ("no attempts", []),
            ("non-object", ["not an object"]),
            ("missing result", [{"checks": [{"axis": "axis-a", "status": "OK"}]}]),
            (
                "unknown result",
                [{"result": "MAYBE", "checks": [{"axis": "axis-a", "status": "OK"}]}],
            ),
            ("empty checks", [{"result": "OK", "checks": []}]),
            (
                "checks not list",
                [{"result": "OK", "checks": {"axis": "axis-a", "status": "OK"}}],
            ),
            ("check not object", [{"result": "OK", "checks": ["axis-a"]}]),
            (
                "invalid status",
                [{"result": "OK", "checks": [{"axis": "axis-a", "status": "UNKNOWN"}]}],
            ),
            (
                "missing axis",
                [{"result": "OK", "checks": [{"axis": "", "status": "OK"}]}],
            ),
            (
                "duplicate axis",
                [
                    {
                        "result": "OK",
                        "checks": [
                            {"axis": "axis-a", "status": "OK"},
                            {"axis": "axis-a", "status": "FAIL"},
                        ],
                    }
                ],
            ),
        ]
        for label, attempts in invalid_attempts:
            with self.subTest(label):
                decision = state.evaluate(
                    attempts,
                    existing_issue=True,
                    issue_history=bot_history(failed_axes=["axis-a"]),
                )
                self.assertEqual("defer", decision["action"])
                self.assertEqual("invalid_structured_result", decision["reason"])
                self.assertFalse(decision["can_close"])
                self.assertFalse(decision["state_complete"])
                self.assertEqual(["axis-a"], decision["unresolved_axes"])
                marker = state.latest_trusted_state(
                    {
                        "author": {"login": "github-actions"},
                        "body": decision["state_marker"],
                        "comments": [],
                    }
                )
                self.assertFalse(marker["complete"])
                self.assertEqual(["axis-a"], marker["failed_axes"])

    def test_valid_failure_after_incomplete_marker_rewrites_complete_state(
        self,
    ) -> None:
        history = {
            "author": {"login": "github-actions"},
            "body": state.encode_state(complete=False, failed_axes=["axis-a"]),
            "comments": [],
        }
        decision = state.evaluate(
            [result(("axis-a", "OK"), ("axis-b", "FAIL"))],
            existing_issue=True,
            issue_history=history,
        )
        self.assertEqual("failure", decision["action"])
        self.assertTrue(decision["state_complete"])
        self.assertFalse(decision["can_close"])
        self.assertEqual(["axis-b"], decision["unresolved_axes"])
        marker = state.latest_trusted_state(
            {
                "author": {"login": "github-actions"},
                "body": decision["state_marker"],
                "comments": [],
            }
        )
        self.assertTrue(marker["complete"])
        self.assertEqual(["axis-a", "axis-b"], marker["failed_axes"])

    def test_existing_issue_with_no_failed_axes_never_closes(self) -> None:
        decision = state.evaluate(
            [result(("axis-a", "OK"))],
            existing_issue=True,
            issue_history=bot_history(failed_axes=[]),
        )
        self.assertEqual("defer", decision["action"])
        self.assertEqual("no_failed_axes", decision["reason"])
        self.assertFalse(decision["can_close"])
        self.assertTrue(decision["state_complete"])
        self.assertEqual([], decision["required_axes"])

    def test_main_preserves_failure_axes_when_issue_history_is_unreadable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            history_path = root / "history.json"
            history_path.write_text("{not json", encoding="utf-8")
            result_path = root / "result.json"
            result_path.write_text(
                json.dumps(result(("axis-a", "OK"), ("axis-b", "FAIL"))),
                encoding="utf-8",
            )
            output = io.StringIO()
            with redirect_stdout(output):
                code = state.main(
                    [
                        "--existing-issue",
                        "--issue-history",
                        str(history_path),
                        "--result",
                        str(result_path),
                    ]
                )
        decision = json.loads(output.getvalue())
        self.assertEqual(0, code)
        self.assertEqual("defer", decision["action"])
        self.assertEqual("invalid_structured_result", decision["reason"])
        self.assertFalse(decision["can_close"])
        self.assertFalse(decision["state_complete"])
        self.assertEqual(["axis-b"], decision["unresolved_axes"])
        marker = state.latest_trusted_state(
            {
                "author": {"login": "github-actions"},
                "body": decision["state_marker"],
                "comments": [],
            }
        )
        self.assertFalse(marker["complete"])
        self.assertEqual(["axis-b"], marker["failed_axes"])


if __name__ == "__main__":
    unittest.main()
