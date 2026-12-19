#!/usr/bin/env python3
"""CHANGELOG 게이트가 rename의 원래 경로를 보는지 (#370).

`git diff --name-only`는 rename을 목적지만 돌려준다. 보호 경로에서 밖으로
옮기면 계약 표면 판정이 조용히 빠진다. 회귀는 격리된 Git 저장소의 실제
rename 결과를 쓴다.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

import check_changelog_gate as gate  # noqa: E402


class TempRepo:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.git("init", "-b", "main")
        self.git("config", "user.email", "changelog-gate@example.com")
        self.git("config", "user.name", "Changelog Gate Test")
        self.git("config", "commit.gpgsign", "false")
        self.git("config", "diff.renames", "true")

    def git(self, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(self.path), *args],
            capture_output=True,
            env=gate._git_env(),
            timeout=30,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip()
            raise AssertionError(f"git {' '.join(args)} failed: {detail}")
        return proc.stdout

    def write(self, relative: str, text: str) -> None:
        path = self.path / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit_all(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-m", message)
        return self.git("rev-parse", "HEAD").strip()


class ChangelogGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = TempRepo(Path(self.tmp.name))
        self.addCleanup(self.tmp.cleanup)

    def _paths_from(self, base: str) -> list[str]:
        original = gate.ROOT
        gate.ROOT = self.repo.path
        try:
            return gate.changed_paths(base)
        finally:
            gate.ROOT = original

    def _run_gate(self, base: str, body: str = "") -> tuple[int, str]:
        event = {"pull_request": {"base": {"sha": base}, "body": body}}
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            json.dump(event, handle)
            event_path = handle.name
        self.addCleanup(lambda: os.unlink(event_path) if os.path.exists(event_path) else None)
        original = gate.ROOT
        gate.ROOT = self.repo.path
        stdout = StringIO()
        try:
            with mock.patch.dict(
                os.environ,
                {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_EVENT_PATH": event_path},
            ):
                with redirect_stdout(stdout):
                    code = gate.main()
        finally:
            gate.ROOT = original
        return code, stdout.getvalue()

    def test_paths_round_trip_and_only_exact_changelog_counts(self) -> None:
        self.repo.write("note", "base")
        base = self.repo.commit_all("initial")
        for path in ("skills/한글.md", "skills/a\nb.md", "skills/a\r\nb.md"):
            with self.subTest(path=path):
                self.repo.write(path, "protected")
                base_next = self.repo.commit_all("add protected file")
                paths = self._paths_from(base)
                self.assertEqual([path], paths)
                self.assertTrue(gate.touches_contract_surface(paths))
                base = base_next

        names = [" CHANGELOG.md", "CHANGELOG.md ", " skills/file.md "]
        for name in names:
            self.repo.write(name, "unprotected")
        self.repo.commit_all("preserve spaces")
        paths = self._paths_from(base)
        self.assertCountEqual(names, paths)
        self.assertNotIn(gate.CHANGELOG_PATH, paths)
        self.assertFalse(gate.touches_contract_surface(paths))

    def test_invalid_base_never_invokes_git(self) -> None:
        with mock.patch("subprocess.run") as run:
            for read in (gate.changed_paths, gate.commit_messages):
                for sha in ("", "--help", "a" * 39, "a" * 41, "A" * 40, "g" * 40, "a" * 40 + "\n"):
                    with self.subTest(read=read.__name__, sha=sha), self.assertRaises(SystemExit):
                        read(sha)
            run.assert_not_called()

    def test_git_execution_errors_exit_cleanly(self) -> None:
        for error, message in (
            (subprocess.TimeoutExpired("git diff", 30), "git diff 시간 초과 .*30초"),
            (FileNotFoundError(), "git 실행 파일"),
        ):
            with self.subTest(error=error), mock.patch("subprocess.run", side_effect=error):
                with self.assertRaisesRegex(SystemExit, message):
                    gate._git("diff")

    def test_git_environment_is_isolated(self) -> None:
        decoys = dict.fromkeys((
            "GIT_DIR", "GIT_WORK_TREE", "Git_Index_File",
            "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
            "GIT_NO_REPLACE_OBJECTS", "GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM",
            "GIT_NAMESPACE",
        ), "other")
        with mock.patch.dict(os.environ, decoys):
            env = gate._git_env()
            self.assertTrue(decoys.keys().isdisjoint(env))
            self.assertEqual("other", os.environ["GIT_DIR"])
            self.assertEqual("C", env["LC_ALL"])
            self.assertEqual("0", env["GIT_TERMINAL_PROMPT"])
            with mock.patch("subprocess.run") as run:
                run.return_value.returncode = 0
                run.return_value.stdout = b""
                gate.changed_paths("a" * 40)
                gate.commit_messages("a" * 40)
                self.assertEqual(2, run.call_count)
                for call in run.call_args_list:
                    self.assertEqual(env, call.kwargs["env"])
                    self.assertGreater(call.kwargs["timeout"], 0)

    def test_move_out_of_contract_surface_fails_without_changelog_or_exemption(self) -> None:
        self.repo.write("skills/example.md", "contract surface\n")
        base = self.repo.commit_all("add protected file")
        (self.repo.path / "archive").mkdir()
        self.repo.git("mv", "skills/example.md", "archive/example.md")
        self.repo.commit_all("move out of the contract surface")

        # rename 감지가 켜져 있어야 이 테스트가 버그를 실제로 건드린다.
        raw = self.repo.git("diff", "--name-only", f"{base}...HEAD")
        self.assertEqual(["archive/example.md"], [line for line in raw.splitlines() if line.strip()])

        paths = self._paths_from(base)
        self.assertIn("skills/example.md", paths)
        self.assertIn("archive/example.md", paths)
        self.assertTrue(gate.touches_contract_surface(paths))

        code, output = self._run_gate(base)
        self.assertEqual(1, code)
        self.assertIn("FAIL", output)
        self.assertIn("skills/example.md", output)

        code, output = self._run_gate(base, body="no-changelog:")
        self.assertEqual(1, code)
        self.assertIn("FAIL", output)

        code, output = self._run_gate(base, body="- no-changelog: 보관 이동이며 계약 내용은 같다")
        self.assertEqual(0, code)
        self.assertIn("예외 경로", output)

    def test_edit_delete_and_move_inside_the_surface_stay_visible(self) -> None:
        self.repo.write("skills/example.md", "contract surface\n")
        base = self.repo.commit_all("add protected file")
        self.repo.write("skills/example.md", "contract surface\nchanged\n")
        self.repo.commit_all("edit protected file")
        paths = self._paths_from(base)
        self.assertIn("skills/example.md", paths)
        self.assertTrue(gate.touches_contract_surface(paths))
        code, output = self._run_gate(base)
        self.assertEqual(1, code)
        self.assertIn("FAIL", output)

        delete_base = self.repo.git("rev-parse", "HEAD").strip()
        self.repo.git("rm", "skills/example.md")
        self.repo.commit_all("delete protected file")
        paths = self._paths_from(delete_base)
        self.assertIn("skills/example.md", paths)
        code, _output = self._run_gate(delete_base)
        self.assertEqual(1, code)

        self.repo.write("skills/example.md", "back\n")
        inside_base = self.repo.commit_all("restore protected file")
        (self.repo.path / "skills" / "nested").mkdir()
        self.repo.git("mv", "skills/example.md", "skills/nested/example.md")
        self.repo.commit_all("move inside the contract surface")
        paths = self._paths_from(inside_base)
        self.assertTrue(any(path.startswith("skills/") for path in paths))
        self.assertTrue(gate.touches_contract_surface(paths))
        code, _output = self._run_gate(inside_base)
        self.assertEqual(1, code)

    def test_unprotected_edits_and_valid_commit_exemption_pass(self) -> None:
        self.repo.write("archive/note.md", "note\n")
        base = self.repo.commit_all("add unprotected note")
        self.repo.write("archive/note.md", "note changed\n")
        self.repo.commit_all("edit unprotected note")
        paths = self._paths_from(base)
        self.assertEqual(["archive/note.md"], paths)
        self.assertFalse(gate.touches_contract_surface(paths))
        code, output = self._run_gate(base)
        self.assertEqual(0, code)
        self.assertIn("계약 표면 변경 없음", output)

        self.repo.write("skills/example.md", "contract surface\n")
        move_base = self.repo.commit_all("add protected file")
        self.repo.git("mv", "skills/example.md", "archive/example.md")
        self.repo.commit_all("move out\n\nno-changelog: 커밋 메시지의 사유 있는 예외")
        code, output = self._run_gate(move_base)
        self.assertEqual(0, code)
        self.assertIn("예외 경로", output)

        self.repo.write("skills/again.md", "another\n")
        changelog_base = self.repo.commit_all("add another protected file")
        self.repo.git("mv", "skills/again.md", "archive/again.md")
        self.repo.write("CHANGELOG.md", "unreleased note\n")
        self.repo.commit_all("record the move")
        paths = self._paths_from(changelog_base)
        self.assertIn("skills/again.md", paths)
        self.assertIn("CHANGELOG.md", paths)
        code, output = self._run_gate(changelog_base)
        self.assertEqual(0, code)
        self.assertIn("CHANGELOG.md", output)

    def test_no_changelog_marker_requires_nonempty_reason_on_its_own_line(self) -> None:
        for marker in (
            "no-changelog: 보관 이동",
            "- no-changelog: 보관 이동",
            "* no-changelog: 보관 이동",
            "> no-changelog: 보관 이동",
        ):
            with self.subTest(accepted=marker):
                self.assertTrue(gate.exempted([marker]))
        for marker in (
            "no-changelog:",
            "no-changelog:   ",
            "- no-changelog:",
            "설명 no-changelog: 사유",
        ):
            with self.subTest(rejected=marker):
                self.assertFalse(gate.exempted([marker]))

    def test_non_pull_request_or_missing_event_context_skips_without_git(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            event_path = Path(directory) / "event.json"
            event_path.write_text(
                json.dumps({"pull_request": {"base": {}}}), encoding="utf-8"
            )
            original = gate.ROOT
            gate.ROOT = self.repo.path / "missing-repo"
            try:
                with mock.patch.dict(
                    os.environ, {"GITHUB_EVENT_NAME": "push"}, clear=True
                ):
                    stdout = StringIO()
                    with redirect_stdout(stdout):
                        code = gate.main()
                self.assertEqual(0, code)
                self.assertIn("SKIP", stdout.getvalue())

                with mock.patch.dict(
                    os.environ,
                    {"GITHUB_EVENT_NAME": "pull_request"},
                    clear=True,
                ):
                    stdout = StringIO()
                    with redirect_stdout(stdout):
                        code = gate.main()
                self.assertEqual(0, code)
                self.assertIn("GITHUB_EVENT_PATH", stdout.getvalue())

                with mock.patch.dict(
                    os.environ,
                    {
                        "GITHUB_EVENT_NAME": "pull_request",
                        "GITHUB_EVENT_PATH": str(event_path),
                    },
                    clear=True,
                ):
                    stdout = StringIO()
                    with redirect_stdout(stdout):
                        code = gate.main()
                self.assertEqual(0, code)
                self.assertIn("base.sha", stdout.getvalue())
            finally:
                gate.ROOT = original


if __name__ == "__main__":
    unittest.main()
