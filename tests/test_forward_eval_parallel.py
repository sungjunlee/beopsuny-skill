"""Same RUN_DIR cannot mix two parallel-eval publications (#377)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import forward_eval_harness as harness

PROMPT_IDS = (
    "fwd-02-law-change-automation-request",
    "fwd-03-business-user-external-reply",
)
DRIVER = harness.ROOT / "tests/forward_evals/run_live_parallel.sh"


def write_stub(path: Path) -> None:
    path.write_text(
        "#!/bin/sh\n"
        'printf "%s %s\\n" "$BEOPSUNY_EVAL_MODEL" "$BEOPSUNY_EVAL_PROMPT_ID" '
        '> "$BEOPSUNY_EVAL_OUTPUT_FILE"\n',
        encoding="utf-8",
    )
    path.chmod(0o755)


def write_config(path: Path, prompt_ids=PROMPT_IDS) -> None:
    full = harness.load_forward_eval(harness.ROOT / "tests/forward_evals/beopsuny_guardrails.yaml")
    selected = [prompt for prompt in full["prompts"] if prompt["id"] in prompt_ids]
    if len(selected) != len(prompt_ids):
        raise AssertionError(f"missing prompts: {selected!r}")
    path.write_text(
        yaml.safe_dump({**full, "prompts": selected}, allow_unicode=True),
        encoding="utf-8",
    )


def publication(run_dir: Path):
    evidence_path = run_dir / "evidence.yaml"
    capture_path = run_dir / "capture.yaml"
    status_path = run_dir / "publish.json"
    if not (evidence_path.exists() and capture_path.exists() and status_path.exists()):
        return None
    return (
        json.loads(status_path.read_text(encoding="utf-8")),
        yaml.safe_load(capture_path.read_text(encoding="utf-8")),
        yaml.safe_load(evidence_path.read_text(encoding="utf-8")),
    )


class ParallelPublicationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = self.root / "config.yaml"
        self.stub = self.root / "stub.sh"
        self.run_dir = self.root / "run"
        write_config(self.config)
        write_stub(self.stub)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def env(self, model: str, hook: Path | None = None, **extra: str) -> dict[str, str]:
        env = {
            **os.environ,
            "CONFIG": str(self.config),
            "RUN_DIR": str(self.run_dir),
            "RUNNER": str(self.stub),
            "PAR": "1",
            "MODEL": model,
        }
        if hook is not None:
            env["PYTHONPATH"] = str(hook)
        env.update(extra)
        return env

    def run_driver(self, model: str, hook: Path | None = None, **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(DRIVER)],
            env=self.env(model, hook, **extra),
            capture_output=True,
            text=True,
        )

    def assert_one_run(self, model: str) -> None:
        published = publication(self.run_dir)
        self.assertIsNotNone(published, "published files are not a completed run")
        status, capture, evidence = published
        self.assertEqual(status["status"], "complete")
        self.assertEqual(status["run_id"], capture["run_id"])
        self.assertEqual(status["run_id"], evidence["run_id"])
        self.assertEqual(status["model"], model)
        self.assertEqual(capture["model"], model)
        self.assertEqual(evidence["model"], model)
        captured = {item["prompt_id"]: item for item in capture["prompts"]}
        scored = {item["prompt_id"]: item for item in evidence["results"]}
        self.assertEqual(sorted(status["prompt_ids"]), sorted(captured))
        self.assertEqual(set(scored), set(captured))
        for prompt_id, item in captured.items():
            text = (self.run_dir / "outputs" / f"{prompt_id}.txt").read_text(encoding="utf-8")
            self.assertEqual(text, item["output"])
            self.assertEqual(text, scored[prompt_id]["output"])
            self.assertTrue(text.startswith(model + " "), text)

    def test_partial_write_does_not_keep_previous_success(self) -> None:
        first = self.run_driver("model-old")
        if publication(self.run_dir) is None:
            self.fail(
                f"first run did not publish\nstdout={first.stdout}\nstderr={first.stderr}"
            )
        self.assert_one_run("model-old")
        previous_evidence = (self.run_dir / "evidence.yaml").read_text(encoding="utf-8")
        hook = self.root / "fail-hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(
            textwrap.dedent(
                """\
                from pathlib import Path
                _orig = Path.write_text
                _seen = {"n": 0}
                def _write(self, *args, **kwargs):
                    if self.suffix == ".txt" and "outputs" in self.parts:
                        _seen["n"] += 1
                        if _seen["n"] >= 2:
                            raise OSError("injected output write failure")
                    return _orig(self, *args, **kwargs)
                Path.write_text = _write
                """
            ),
            encoding="utf-8",
        )
        second = self.run_driver("model-new", hook)
        self.assertNotEqual(second.returncode, 0, second.stderr)
        self.assertIn("publish aborted", second.stderr)
        self.assertIsNone(publication(self.run_dir))
        self.assertFalse((self.run_dir / "evidence.yaml").exists())
        self.assertFalse((self.run_dir / "capture.yaml").exists())
        self.assertFalse((self.run_dir / "outputs").exists())
        self.assertNotIn("model-old", second.stdout)
        self.assertNotIn(previous_evidence, second.stdout)

    def test_overlapping_invocation_cannot_mix_published_files(self) -> None:
        barrier = self.root / "barrier"
        barrier.mkdir()
        hook = self.root / "race-hook"
        hook.mkdir()
        (hook / "sitecustomize.py").write_text(
            textwrap.dedent(
                """\
                import os
                import time
                from pathlib import Path
                _orig = Path.write_text
                def _write(self, *args, **kwargs):
                    result = _orig(self, *args, **kwargs)
                    if self.name == "capture.yaml" and os.environ.get("BEOPSUNY_EVAL_RACE_ROLE") == "A":
                        barrier = Path(os.environ["BEOPSUNY_EVAL_RACE_BARRIER"])
                        _orig(barrier / "a_capture", "1", encoding="utf-8")
                        release = barrier / "release_a"
                        for _ in range(200):
                            if release.exists():
                                return result
                            time.sleep(0.05)
                        raise TimeoutError("race barrier expired before release")
                    return result
                Path.write_text = _write
                """
            ),
            encoding="utf-8",
        )
        first = subprocess.Popen(
            ["bash", str(DRIVER)],
            env=self.env(
                "model-a",
                hook,
                BEOPSUNY_EVAL_RACE_ROLE="A",
                BEOPSUNY_EVAL_RACE_BARRIER=str(barrier),
            ),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        appeared = False
        for _ in range(400):
            if (barrier / "a_capture").exists():
                appeared = True
                break
            if first.poll() is not None:
                break
            time.sleep(0.05)
        if not appeared:
            if first.poll() is None:
                first.kill()
            out, err = first.communicate()
            self.fail(f"capture barrier missing\nstdout={out}\nstderr={err}")
        second = self.run_driver("model-b", hook)
        (barrier / "release_a").write_text("1", encoding="utf-8")
        try:
            out, err = first.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            first.kill()
            out, err = first.communicate()
            self.fail(f"first invocation hung\nstdout={out}\nstderr={err}")
        self.assertNotEqual(second.returncode, 0, second.stderr)
        self.assertIn("RUN_DIR busy", second.stderr)
        if publication(self.run_dir) is None:
            self.fail(f"first run did not publish\nstdout={out}\nstderr={err}")
        self.assert_one_run("model-a")
        published_text = "\n".join(
            path.read_text(encoding="utf-8")
            for path in (
                self.run_dir / "capture.yaml",
                self.run_dir / "evidence.yaml",
                self.run_dir / "publish.json",
            )
        )
        for prompt_id in PROMPT_IDS:
            published_text += (self.run_dir / "outputs" / f"{prompt_id}.txt").read_text(
                encoding="utf-8"
            )
        self.assertNotIn("model-b", published_text)
        self.assertEqual(first.returncode is not None or out or err, True)

    def test_par_above_hard_max_is_clamped_and_recorded(self) -> None:
        result = self.run_driver("model-clamped", PAR="99")
        if publication(self.run_dir) is None:
            self.fail(
                f"clamped run did not publish\nstdout={result.stdout}\nstderr={result.stderr}"
            )
        self.assertIn("MAX_PAR=8", result.stderr)
        self.assertIn("clamping", result.stderr)
        status, _, _ = publication(self.run_dir)
        self.assertEqual(status["status"], "complete")
        self.assertEqual(status["parallelism"], 8)
        self.assert_one_run("model-clamped")

    def test_invalid_par_is_rejected_cleanly(self) -> None:
        for index, par in enumerate(("0", "000", "-1", "abc", "1.5")):
            with self.subTest(par=par):
                run_dir = self.root / f"invalid-par-{index}"
                result = self.run_driver(
                    "model-invalid", PAR=par, RUN_DIR=str(run_dir)
                )
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("PAR must be a positive integer", result.stderr)
                self.assertFalse((run_dir / "publish.json").exists())
                self.assertFalse(run_dir.exists())

    def test_par_leading_zeros_are_normalized(self) -> None:
        result = self.run_driver("model-leading-zeros", PAR="0002")
        if publication(self.run_dir) is None:
            self.fail(
                f"leading-zero PAR run did not publish\nstdout={result.stdout}\nstderr={result.stderr}"
            )
        status, _, _ = publication(self.run_dir)
        self.assertEqual(status["parallelism"], 2)
        self.assert_one_run("model-leading-zeros")

    def test_huge_numeric_par_is_clamped_without_huge_int_conversion(self) -> None:
        result = self.run_driver("model-huge", PAR="9" * 5000)
        if publication(self.run_dir) is None:
            self.fail(
                f"huge PAR run did not publish\nstdout={result.stdout}\nstderr={result.stderr}"
            )
        self.assertIn("MAX_PAR=8", result.stderr)
        self.assertIn("clamping", result.stderr)
        status, _, _ = publication(self.run_dir)
        self.assertEqual(status["status"], "complete")
        self.assertEqual(status["parallelism"], 8)
        self.assert_one_run("model-huge")

    def test_quota_error_signatures_stop_remaining_prompts_without_publication(self) -> None:
        prompt_ids = (
            "fwd-01-beopmang-maintenance-fallback",
            "fwd-02-law-change-automation-request",
            "fwd-03-business-user-external-reply",
        )
        signatures = (
            ("429", "HTTP 429 Too Many Requests"),
            ("rate-limit", "rate limit exceeded"),
            ("quota", "quota exceeded"),
        )
        for label, message in signatures:
            with self.subTest(signature=label):
                case_root = self.root / f"quota-{label}"
                case_root.mkdir()
                config = case_root / "config.yaml"
                write_config(config, prompt_ids)
                log = case_root / "invocations.log"
                run_dir = case_root / "run"
                stub = case_root / "quota-stub.sh"
                stub.write_text(
                    "#!/bin/sh\n"
                    'printf "%s\\n" "$BEOPSUNY_EVAL_PROMPT_ID" >> "$INVOCATION_LOG"\n'
                    'if [ "$BEOPSUNY_EVAL_PROMPT_ID" = '
                    f'"{prompt_ids[0]}" ]; then\n'
                    f'  printf "%s\\n" "{message}" >&2\n'
                    "  exit 1\n"
                    "fi\n"
                    'printf "%s %s\\n" "$BEOPSUNY_EVAL_MODEL" "$BEOPSUNY_EVAL_PROMPT_ID" '
                    '> "$BEOPSUNY_EVAL_OUTPUT_FILE"\n',
                    encoding="utf-8",
                )
                stub.chmod(0o755)
                result = self.run_driver(
                    "model-quota",
                    CONFIG=str(config),
                    RUN_DIR=str(run_dir),
                    RUNNER=str(stub),
                    PAR="1",
                    INVOCATION_LOG=str(log),
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("publish aborted", result.stderr)
                self.assertIn("quota/rate-limit", result.stderr)
                self.assertIsNone(publication(run_dir))
                self.assertFalse((run_dir / "publish.json").exists())
                self.assertFalse((run_dir / "evidence.yaml").exists())
                self.assertFalse((run_dir / "capture.yaml").exists())
                invoked = log.read_text(encoding="utf-8").splitlines()
                self.assertEqual(invoked, [prompt_ids[0]])

    def test_abort_during_refill_prevents_third_submission(self) -> None:
        first = "fwd-01-beopmang-maintenance-fallback"
        write_config(self.config, (first, *PROMPT_IDS))
        self.stub.write_text(
            "#!/bin/sh\n"
            f'if [ "$BEOPSUNY_EVAL_PROMPT_ID" = "{first}" ]; then\n'
            '  echo "HTTP 429" >&2\n'
            "  exit 1\n"
            "fi\n"
            'echo success > "$BEOPSUNY_EVAL_OUTPUT_FILE"\n',
            encoding="utf-8",
        )
        # Hold prompt 1 until prompt 2 succeeds and the scheduler fetches
        # prompt 3. Finish the abort before returning that prompt to submit_more.
        (self.root / "sitecustomize.py").write_text(
            textwrap.dedent(
                """\
                import threading
                from concurrent.futures import ThreadPoolExecutor

                original_submit = ThreadPoolExecutor.submit
                refill = threading.Event()
                first_future = None

                def submit(pool, run, prompt):
                    global first_future
                    state = run.__globals__
                    lock = state["abort_lock"]
                    print("submitted", prompt["id"], "locked", lock.locked())
                    if first_future is not None:
                        return original_submit(pool, run, prompt)

                    def delayed_run():
                        if not refill.wait(5):
                            raise TimeoutError("no refill")
                        return run(prompt)

                    def remaining(prompts):
                        yield next(prompts)
                        refill.set()
                        first_future.result(timeout=5)
                        yield from prompts

                    signal = state["stop_event"].set
                    def record_abort():
                        print("abort locked", lock.locked())
                        signal()

                    state["stop_event"].set = record_abort
                    state["prompts"] = remaining(state["prompts"])
                    first_future = original_submit(pool, delayed_run)
                    return first_future

                ThreadPoolExecutor.submit = submit
                """
            ),
            encoding="utf-8",
        )
        result = self.run_driver("model-refill", self.root, PAR="2")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(f"quota/rate-limit failure in {first}", result.stderr)
        self.assertIn(f"{PROMPT_IDS[0]}: completed", result.stdout)
        self.assertIn("abort locked True", result.stdout)
        self.assertEqual(
            [line for line in result.stdout.splitlines() if line.startswith("submitted ")],
            [f"submitted {pid} locked True" for pid in (first, PROMPT_IDS[0])],
        )
        self.assertIsNone(publication(self.run_dir))

    def test_quota_failure_with_inflight_success_still_aborts_publication(self) -> None:
        log = self.root / "concurrent-invocations.log"
        stub = self.root / "concurrent-quota-stub.sh"
        stub.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$BEOPSUNY_EVAL_PROMPT_ID" >> "$INVOCATION_LOG"\n'
            'if [ "$BEOPSUNY_EVAL_PROMPT_ID" = '
            f'"{PROMPT_IDS[1]}" ]; then\n'
            '  printf "HTTP 429 rate limit exceeded\\n" >&2\n'
            "  exit 1\n"
            "fi\n"
            'printf "%s %s\\n" "$BEOPSUNY_EVAL_MODEL" "$BEOPSUNY_EVAL_PROMPT_ID" '
            '> "$BEOPSUNY_EVAL_OUTPUT_FILE"\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        result = self.run_driver(
            "model-concurrent-quota",
            RUNNER=str(stub),
            PAR="2",
            INVOCATION_LOG=str(log),
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("publish aborted", result.stderr)
        self.assertIn("quota/rate-limit", result.stderr)
        self.assertIsNone(publication(self.run_dir))
        self.assertFalse((self.run_dir / "publish.json").exists())
        invoked = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(sorted(invoked), sorted(PROMPT_IDS))

    def test_successful_output_mentioning_quota_does_not_abort(self) -> None:
        log = self.root / "success-invocations.log"
        stub = self.root / "success-quota-mention-stub.sh"
        stub.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$BEOPSUNY_EVAL_PROMPT_ID" >> "$INVOCATION_LOG"\n'
            'printf "%s %s quota 429 rate limit allowance\\n" '
            '"$BEOPSUNY_EVAL_MODEL" "$BEOPSUNY_EVAL_PROMPT_ID" '
            '> "$BEOPSUNY_EVAL_OUTPUT_FILE"\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)
        result = self.run_driver(
            "model-success-quota-mention",
            RUNNER=str(stub),
            PAR="2",
            INVOCATION_LOG=str(log),
        )
        self.assertNotIn("publish aborted", result.stderr)
        published = publication(self.run_dir)
        if published is None:
            self.fail(
                f"successful quota-mention run did not publish\n"
                f"stdout={result.stdout}\nstderr={result.stderr}"
            )
        status, _, _ = published
        self.assertEqual(status["status"], "complete")
        invoked = log.read_text(encoding="utf-8").splitlines()
        self.assertEqual(sorted(invoked), sorted(PROMPT_IDS))

    def test_trace_stream_json_quota_error_aborts_parallel_run(self) -> None:
        runner = harness.ROOT / "tests/forward_evals/run_claude_live.sh"
        for claude_exit, require_mcp in ((0, False), (1, False), (0, True)):
            with self.subTest(claude_exit=claude_exit, require_mcp=require_mcp):
                case_root = self.root / f"trace-quota-{claude_exit}-{require_mcp}"
                case_root.mkdir()
                config = case_root / "config.yaml"
                write_config(config)
                run_dir = case_root / "run"
                trace_dir = case_root / "traces"
                log = case_root / "invocations.log"
                mcp = case_root / "mcp.json"
                mcp.write_text('{"mcpServers":{"offline":{}}}', encoding="utf-8")
                fake = case_root / "fake-claude.py"
                fake.write_text(
                    f"#!{sys.executable}\n"
                    "import json, os, sys\n"
                    "from pathlib import Path\n"
                    'with Path(os.environ["TRACE_INVOCATION_LOG"]).open(\n'
                    '    "a", encoding="utf-8"\n'
                    ") as log:\n"
                    '    log.write(os.environ["BEOPSUNY_EVAL_PROMPT_ID"] + "\\n")\n'
                    "sys.stdin.read()\n"
                    'print(json.dumps({"type": "system", "subtype": "init", '
                    '"mcp_servers": [{"name": "offline", "status": "disconnected"}]}))\n'
                    'print(json.dumps({\n'
                    '    "type": "result",\n'
                    '    "subtype": "error_during_execution",\n'
                    '    "is_error": True,\n'
                    '    "result": "API Error: HTTP 429 rate limit quota exceeded",\n'
                    "}), flush=True)\n"
                    f"sys.exit({claude_exit})\n",
                    encoding="utf-8",
                )
                fake.chmod(0o755)
                result = self.run_driver(
                    "model-trace-quota",
                    CONFIG=str(config),
                    RUN_DIR=str(run_dir),
                    RUNNER=str(runner),
                    PAR="1",
                    BEOPSUNY_EVAL_TRACE="1",
                    BEOPSUNY_EVAL_TRACE_DIR=str(trace_dir),
                    BEOPSUNY_EVAL_CLAUDE_BIN=str(fake),
                    BEOPSUNY_EVAL_MCP_CONFIG=str(mcp) if require_mcp else "",
                    BEOPSUNY_EVAL_NO_SECRET="1",
                    TRACE_INVOCATION_LOG=str(log),
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("publish aborted", result.stderr)
                self.assertIn("quota/rate-limit", result.stderr)
                self.assertIsNone(publication(run_dir))
                self.assertFalse((run_dir / "publish.json").exists())
                self.assertEqual(
                    log.read_text(encoding="utf-8").splitlines(),
                    [PROMPT_IDS[0]],
                )
                trace = trace_dir / f"{PROMPT_IDS[0]}.trace.jsonl"
                self.assertTrue(trace.exists())
                self.assertIn("429 rate limit", trace.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
