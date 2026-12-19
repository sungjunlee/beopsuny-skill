#!/usr/bin/env bash
# Parallel front-end to the same isolated command runner used by the harness.
# CONFIG, MODEL, PAR, RUN_DIR and RUNNER retain their historical meanings.
# Each invocation owns RUN_DIR exclusively. A second overlapping invocation
# exits without writing. Outputs, capture, and evidence stay in a private
# slot until every file exists; only then does `current` publish them together.
# A failed invocation does not leave the previous success as this run's result.
# BEOPSUNY_EVAL_RUNTIME_ROOT selects a preserved runtime for paired comparison.
# PAR must be a positive integer; values above the hard maximum MAX_PAR=8 are
# clamped with a stderr warning. The applied parallelism is written to publish.json.
# A quota/rate-limit runner failure stops remaining prompts and aborts publication.
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
cd "$ROOT"
# Documented hard maximum for live eval parallelism (see tests/forward_evals/README.md).
readonly MAX_PAR=8
export MAX_PAR
export CONFIG="${CONFIG:-tests/forward_evals/beopsuny_guardrails.yaml}"
export MODEL="${MODEL:-claude-sonnet-5}"
export PAR="${PAR:-4}"
export RUN_DIR="${RUN_DIR:-tests/forward_evals/runs/live-$(basename "$CONFIG" .yaml)}"
export RUNNER="${RUNNER:-tests/forward_evals/run_claude_live.sh}"
PYTHONPATH="tests:.test-deps${PYTHONPATH:+:$PYTHONPATH}" python3 <<'PY'
import fcntl
import json
import os
import re
import shutil
import shlex
import sys
import threading
import uuid
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
import forward_eval_harness as harness

max_par = int(os.environ['MAX_PAR'])
raw_par = os.environ['PAR']
if not re.fullmatch(r'[0-9]+', raw_par):
    sys.stderr.write(f"PAR must be a positive integer between 1 and {max_par} (got: {raw_par!r})\n")
    raise SystemExit(2)
stripped_par = raw_par.lstrip('0')
if not stripped_par:
    sys.stderr.write(f"PAR must be a positive integer between 1 and {max_par} (got: {raw_par!r})\n")
    raise SystemExit(2)
if len(stripped_par) > len(str(max_par)):
    display = (
        stripped_par
        if len(stripped_par) <= 32
        else f"{stripped_par[:16]}... ({len(stripped_par)} digits)"
    )
    sys.stderr.write(
        f"PAR={display} exceeds MAX_PAR={max_par}; clamping applied parallelism to {max_par}\n"
    )
    applied_par = max_par
else:
    applied_par = int(stripped_par)
    if applied_par > max_par:
        sys.stderr.write(
            f"PAR={applied_par} exceeds MAX_PAR={max_par}; clamping applied parallelism to {max_par}\n"
        )
        applied_par = max_par

QUOTA_ERROR_RE = re.compile(
    r"(?:\b429\b|rate[\s_-]*limit|quota|usage[\s_-]*limit|too[\s_-]*many[\s_-]*requests)",
    re.IGNORECASE,
)

def is_quota_failure(record, captured_text):
    failed = (
        record.get('execution_status') != 'completed'
        or record.get('returncode') != 0
    )
    if not failed:
        return False
    haystack = f"{record.get('stderr') or ''}\n{captured_text or ''}"
    return bool(QUOTA_ERROR_RE.search(haystack))

config = harness.load_forward_eval(Path(os.environ['CONFIG']).resolve())
run_dir = Path(os.environ['RUN_DIR']).resolve()
run_dir.mkdir(parents=True, exist_ok=True)
lock_handle = open(run_dir / '.run.lock', 'a+')
try:
    fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.stderr.write(f"RUN_DIR busy: {run_dir}\n")
    raise SystemExit(1)

model = os.environ['MODEL']
runner = str(Path(os.environ['RUNNER']).resolve())
run_id = uuid.uuid4().hex

def remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)

def ensure_public_link(name: str) -> None:
    link = run_dir / name
    relative = str(Path('current') / name)
    if link.is_symlink():
        if os.readlink(link) == relative:
            return
        link.unlink()
    elif link.exists():
        quarantine = run_dir / '.quarantine' / run_id
        quarantine.mkdir(parents=True, exist_ok=True)
        link.rename(quarantine / name)
    link.symlink_to(relative)

for public_name in ('outputs', 'capture.yaml', 'evidence.yaml', 'publish.json'):
    ensure_public_link(public_name)
remove_path(run_dir / 'current')
slots = run_dir / 'slots'
slot = slots / run_id
out_dir = slot / 'outputs'
out_dir.mkdir(parents=True)

stop_event = threading.Event()
abort_lock = threading.Lock()
abort_state = {'message': None}

def request_abort(message):
    with abort_lock:
        if abort_state['message'] is None:
            abort_state['message'] = message
        stop_event.set()

def current_abort_message():
    with abort_lock:
        return abort_state['message']

def quota_failure_record(captured, records):
    return next(
        (
            item
            for item in records
            if is_quota_failure(
                item, captured.get(str(item.get('prompt_id', '')), '')
            )
        ),
        None,
    )

def run(prompt):
    prompt_id = str(prompt['id'])
    if stop_event.is_set():
        return None
    subset = {**config, 'prompts': [prompt]}
    captured, records = harness.run_command_outputs(
        subset, command_template=shlex.quote(runner), model=model
    )
    quota_record = quota_failure_record(captured, records)
    if quota_record is not None:
        request_abort(
            "quota/rate-limit failure in "
            f"{quota_record.get('prompt_id', prompt.get('id'))}; "
            "stopping remaining prompts"
        )
        return None
    if stop_event.is_set():
        return None
    (out_dir / f'{prompt_id}.txt').write_text(captured[prompt_id], encoding='utf-8')
    harness.write_evidence(
        {'prompts': [{'prompt_id': prompt_id, 'output': captured[prompt_id], 'execution': records[0]}]},
        out_dir / f'{prompt_id}.yaml',
    )
    print(f"{prompt_id}: {records[0]['execution_status']}", flush=True)
    return captured, records

published = False
try:
    outputs, executions = {}, {}
    prompts = iter(config['prompts'])
    exhausted = [False]
    with ThreadPoolExecutor(max_workers=applied_par) as pool:
        pending = {}

        def submit_more():
            while (
                not stop_event.is_set()
                and not exhausted[0]
                and len(pending) < applied_par
            ):
                try:
                    prompt = next(prompts)
                except StopIteration:
                    exhausted[0] = True
                    break
                with abort_lock:
                    if stop_event.is_set():
                        break
                    pending[pool.submit(run, prompt)] = prompt

        submit_more()
        while pending and not stop_event.is_set():
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                prompt = pending.pop(future)
                result = future.result()
                if stop_event.is_set():
                    break
                if result is None:
                    continue
                captured, records = result
                quota_record = quota_failure_record(captured, records)
                if quota_record is not None:
                    request_abort(
                        "quota/rate-limit failure in "
                        f"{quota_record.get('prompt_id', prompt.get('id'))}; "
                        "stopping remaining prompts"
                    )
                    break
                outputs.update(captured)
                executions.update({item['prompt_id']: item for item in records})
            if stop_event.is_set():
                break
            if not stop_event.is_set():
                submit_more()
        if stop_event.is_set():
            for other in pending:
                other.cancel()
    abort_message = current_abort_message()
    if abort_message is not None:
        raise RuntimeError(abort_message)
    evidence = harness.score_forward_outputs(
        config, outputs, executions=executions, mode='command', model=model,
        run_at=harness.utc_now(), source_eval=os.environ['CONFIG'],
    )
    evidence['run_id'] = run_id
    capture = {
        'model': model,
        'run_id': run_id,
        'prompts': [
            {'prompt_id': key, 'output': value, 'execution': executions[key]}
            for key, value in outputs.items()
        ],
    }
    harness.write_evidence(capture, slot / 'capture.yaml')
    harness.write_evidence(evidence, slot / 'evidence.yaml')
    (slot / 'publish.json').write_text(
        json.dumps(
            {
                'model': model,
                'parallelism': applied_par,
                'prompt_ids': sorted(outputs),
                'run_id': run_id,
                'status': 'complete',
            },
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
        ) + '\n',
        encoding='utf-8',
    )
    tmp_link = run_dir / f'.current-{run_id}'
    remove_path(tmp_link)
    tmp_link.symlink_to(Path('slots') / run_id)
    os.replace(tmp_link, run_dir / 'current')
    published = True
except Exception as exc:
    if not published:
        remove_path(slot)
    sys.stderr.write(f"publish aborted: {type(exc).__name__}: {exc}\n")
    raise SystemExit(1)
for child in list(slots.iterdir()):
    if child != slot:
        remove_path(child)
harness.print_report(evidence, run_dir / 'evidence.yaml')
raise SystemExit(
    1
    if evidence['summary']['failed']
    or evidence['summary']['unscorable']
    or evidence['summary']['review_required']
    else 0
)
PY
