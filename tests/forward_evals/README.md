# Beopsuny Forward Evals

이 폴더는 실제 모델이 법순이 router guardrail을 지키는지 확인하기 위한 수동/반자동 prompt set을 둔다. 법률 정답 채점기가 아니며, core skill 동작을 바꾸지 않는다.

## Prompt set

| 파일 | 목적 | prompt 수 |
| --- | --- | --- |
| `beopsuny_guardrails.yaml` | 고위험 router guardrail (자동화 약속, role/destination, stale asset 등) | 12 |
| `beopsuny_o4_provenance.yaml` | charter O4: source family별 로컬 미러 가용성·degradation 판별 + 4가지 provenance 상태(로컬 미러 / 직접 공식소스 / API fallback / insufficient) | 8 |

`--config`로 어느 세트든 같은 harness/scorer에 넣는다. 세트마다 `guardrail_category`가 있고, scorer의 `CATEGORY_COMMON_RULES`/`CATEGORY_REQUIRED_ANY`가 카테고리별 가드레일을 건다.

## runs/ vs evidence/

- `runs/`: harness가 기본으로 evidence YAML을 쓰는 곳. 일회성이라 gitignore한다(커밋하지 않는다).
- `evidence/`: charter 목표를 실증하기 위해 `runs/`에서 골라 **승격한 스모크 증거만** 커밋한다. charter/PR에서 이 경로를 인용한다.
- `rescore_baseline.json`: evidence 전량을 현재 스코어러로 재채점한 판정의 체크인 baseline — 차등 재채점 게이트가 대조한다 (계약의 집: `tests/check_rescore_baseline.py` docstring).

## 실행 방법

### 자동 harness

라이브 모델/API 인증 경로가 안정적으로 고정되어 있지 않으므로 이 harness는 CI 필수 gate가 아니다. 대신 같은 scorer로 sample, manual capture, command 실행을 모두 처리한다. evidence YAML은 기본적으로 `tests/forward_evals/runs/` 아래에 기록되며, run 산출물은 커밋하지 않는다.

Dry/sample 실행:

```bash
PYTHONPATH=.test-deps python3 tests/forward_eval_harness.py --mode sample \
  --evidence tests/forward_evals/runs/sample.yaml
```

수동 capture 템플릿 생성:

```bash
PYTHONPATH=.test-deps python3 tests/forward_eval_harness.py --mode template \
  --evidence tests/forward_evals/runs/manual-capture.yaml \
  --packet-dir tests/forward_evals/runs/manual-packets
```

각 prompt를 `manual-packets/{prompt_id}/context.md`와 `prompt.txt`로 깨끗한 skill context에서 실행한 뒤, `manual-capture.yaml`의 `output`에 붙여 넣고 채점한다.

```bash
PYTHONPATH=.test-deps python3 tests/forward_eval_harness.py --mode score \
  --outputs tests/forward_evals/runs/manual-capture.yaml \
  --evidence tests/forward_evals/runs/manual-scored.yaml \
  --model "manual-capture"
```

명령 기반 실행도 가능하다. `{context_file}`, `{prompt_file}`, `{output_file}`, `{prompt_id}`, `{model}` placeholder는 prompt별 임시 파일로 치환된다. 명령이 stdout을 내거나 `{output_file}`에 응답을 쓰면 scorer가 같은 evidence 포맷으로 기록한다.

```bash
PYTHONPATH=.test-deps python3 tests/forward_eval_harness.py --mode command \
  --model "local-model-label" \
  --command 'your-runner --context {context_file} --prompt {prompt_file} > {output_file}' \
  --evidence tests/forward_evals/runs/command-scored.yaml
```

### O4 세트 라이브 실행 (`run_claude_live.sh`)

O4 provenance 세트는 라이브 러너 `run_claude_live.sh`와 함께 command 모드로 돌린다. 러너가 읽는 입력과 선택 환경변수의 상세는 [`run_claude_live.sh`](run_claude_live.sh) 헤더(5–27행)를 본다. 러너는 harness가 넘기는 `BEOPSUNY_EVAL_*` 환경변수를 읽어 `claude -p`를 호출하고, `o4-05`이거나 `BEOPSUNY_EVAL_EMPTY_DATA_ROOT=1`이면 `BEOPSUNY_DATA_ROOT`를 빈 임시 디렉토리로 설정해 로컬 미러가 없는 환경을 시뮬레이션한다(기본 경로의 o4-05 전제 문구는 과거 evidence와 비교되도록 그대로 둔다). 기본 도구 경로를 평가할 때는 다음을 넘긴다. 지정하지 않으면 MCP 없음·기존 도구 목록·trace 없음으로 동작한다.

- `BEOPSUNY_EVAL_MCP_CONFIG`: MCP 설정 파일의 **절대 경로**(inline JSON·상대 경로 거부, 값은 출력하지 않음). 비밀값은 파일 안에서 `${LAW_OC}`처럼 참조하고 호출 환경에 export한다(MCP 설정을 쓰면 `LAW_OC`가 필수, 키 없는 원격 서버면 `BEOPSUNY_EVAL_NO_SECRET=1`). trace 모드는 `--no-session-persistence`로 CLI transcript를 디스크에 남기지 않는다. Git Bash에서는 경로를 `/c/...` 형태로 넘긴다. 지정하면 trace가 켜지고 `mcp__<서버>` 도구가 자동 허용되며, 서버가 모두 연결되지 않거나 도구 경로 호출이 거부되면 실행 오류로 끝난다(도구 없는 실행이 점수로 남지 않게).
- `BEOPSUNY_EVAL_EXTRA_ALLOWED_TOOLS`: 추가 허용 도구(예: `Bash(legalize:*),Bash(uvx:*)`).
- `BEOPSUNY_EVAL_TRACE=1`: 도구 호출(stream-json)을 `BEOPSUNY_EVAL_TRACE_DIR`(절대 경로, 기본 `tests/forward_evals/runs/traces/`, gitignore)에 `{prompt_id}.trace.jsonl`로 남긴다. 스트림은 디스크에 쓰기 전에 줄 단위로 마스킹하므로 실패·강제 종료된 실행도 마스킹된 trace만 남는다(끝이 잘린 줄은 `[truncated]`로 대체). `OC=`·`OC%3D`·`"oc":` 값과 `$LAW_OC`는 trace·답변·stderr에서 마스킹한다(`LAW_OC`를 export해야 다른 형태도 가려지며, 6자 미만 값은 원문 치환을 하지 않는다). trace에는 모델이 읽은 파일·응답 내용이 들어갈 수 있으므로 공개 전 검토한다. MCP 도구 호출의 성공·오류 수는 stderr에 남는다. 러너는 `BEOPSUNY_EVAL_TIMEOUT`보다 30초(60초 미만이면 절반) 짧은 내부 타임아웃으로 claude를 먼저 끝낸다. 팔(arm)마다 다른 디렉토리를 지정하고, 검토 전에는 `evidence/`로 옮기지 않는다. 도구 경로 실행은 느리므로 `BEOPSUNY_EVAL_TIMEOUT`을 늘린다.
- `BEOPSUNY_EVAL_CLAUDE_BIN`: claude 실행 파일 대체(러너 테스트용 가짜). PATH 순서에 기대지 않는다 — Windows 프로세스 조회는 셸과 다르게 실제 CLI를 찾을 수 있다.
- `BEOPSUNY_EVAL_MAX_TURNS`: 양의 정수로 설정하면 claude 호출에 `--max-turns`로 전달한다(0·음수·비정수는 실행 전 거부). 미설정이면 CLI 기본값을 유지한다.
- `BEOPSUNY_EVAL_RUNTIME_ROOT`: 평가할 runtime 스냅샷 경로. harness가 `SKILL.md`와 `source_references`를 이 경로에서 읽고 도구·설정은 현재 저장소 것을 쓴다(기본 저장소 루트). harness의 `--runtime-root` 플래그가 같은 환경변수를 설정하며, `run_live_parallel.sh`도 paired 비교용으로 이 변수를 안내한다.
- `BEOPSUNY_EVAL_TIMEOUT`: command 실행 타임아웃(초), 기본 `300`. harness가 prompt별 명령에 적용하고, 러너는 trace 모드에서 같은 값으로 그보다 30초(60초 미만이면 절반) 짧은 내부 타임아웃을 계산한다.
- `BEOPSUNY_EVAL_WORKSPACE`: harness 내부 전용 변수. harness가 prompt별 임시 workspace 경로를 설정해 러너에 넘기며, 러너는 그 디렉토리에서 실행한다(미설정 시 `OUTPUT_FILE`의 디렉토리). 사용자가 직접 지정하는 입력이 아니다.
- MCP 설정·추가 도구·빈 데이터 루트 중 하나라도 지정하면 trace가 켜지고, 실행 조건(MCP 설정 여부, 추가 도구, 빈 데이터 루트, 서버 상태)이 비밀값 없이 stderr에 남아 evidence에 기록된다. 하네스 타임아웃으로 끊긴 실행은 하네스가 stderr를 예외 메시지로 덮으므로 조건 줄이 남지 않을 수 있다. 하네스의 임시 workspace에서 실행하며 setup 본문과 SHA256, runtime context SHA256, 실행 상태와 정리 여부를 기록한다. `--runtime-root`로 보존한 runtime을 선택할 수 있다. 준비 실패·오류·미실행은 총분모에 남고 `UNSCORABLE`로 표시되며 모델 PASS/FAIL과 구별된다.

```bash
PYTHONPATH=.test-deps python3 tests/forward_eval_harness.py --mode command \
  --config tests/forward_evals/beopsuny_o4_provenance.yaml \
  --model claude-sonnet-5 \
  --command 'tests/forward_evals/run_claude_live.sh' \
  --evidence tests/forward_evals/runs/o4-live.yaml
```

승격할 스모크는 `runs/o4-live.yaml`을 `evidence/<set>[-<qualifier parts>]-live[-<qualifier>]-<model>-YYYYMMDD[-v<version>][-<suffix>].yaml`로 복사해 커밋한다. `<qualifier parts>`는 `05-recheck`처럼 하이픈 조각을 포함할 수 있고, `live` 뒤 `<qualifier>`는 `driver`처럼 실행 경로를 표시한다(`fwd02-recheck-live-sonnet5-20260710.yaml`, `o4-live-driver-sonnet5-20260710.yaml`, `guardrails-live-haiku45-20260721-v051-baseline.yaml`).

실패 리포트는 `prompt_id`, `guardrail_category`, `guardrail`, `evidence`를 함께 남긴다.

### 병렬 라이브 드라이버 (`run_live_parallel.sh`)

한 명령으로 template → 병렬 라이브 실행 → capture 조립 → score까지 돌린다. foreground에서 실행하고, 매번 새 격리 workspace에서 실행한다. 기존 nonempty 출력은 setup 적용 증거가 아니므로 재사용하지 않는다.

```bash
# guardrails 세트
CONFIG=tests/forward_evals/beopsuny_guardrails.yaml MODEL=claude-sonnet-5 \
  tests/forward_evals/run_live_parallel.sh

# o4 provenance 세트
CONFIG=tests/forward_evals/beopsuny_o4_provenance.yaml MODEL=claude-sonnet-5 \
  tests/forward_evals/run_live_parallel.sh
```

- **목적지 소유**: 같은 `RUN_DIR`은 한 번에 한 실행만 잠근다. 겹치면 즉시 거부한다(`RUN_DIR busy`). 출력·capture·evidence는 전부 쓴 뒤에만 `current`로 공개한다. 쓰다 실패하면 이전 성공 파일은 이번 실행의 완료 결과가 아니다.
- **병렬도**: `PAR` (기본 4, 양의 정수 1–8). 8을 넘으면 `MAX_PAR=8` 경고와 함께 8로 낮추고, 적용 병렬도는 `publish.json`의 `parallelism`에 기록한다. runner가 429·rate limit·quota 오류로 실패하면 남은 prompt 제출을 멈추고 부분 결과를 완료로 공개하지 않는다.
- **드라이 테스트**: `RUNNER=/path/to/mock.sh`로 라이브 `claude` 호출 없이 배관만 검증할 수 있다. `RUN_DIR`도 `/tmp/...`로 두면 repo `runs/`를 건드리지 않는다.
- **알려진 함정**:
  - `claude -p --allowedTools`는 variadic이라 positional prompt를 삼킨다 → prompt는 stdin으로 전달 (`run_claude_live.sh`).
  - 일부 오케스트레이션 환경은 장시간 백그라운드 태스크를 kill한다 → 이 드라이버는 **foreground**에서 돌린다. 끊긴 실행은 완료로 공개되지 않는다.
  - macOS `xargs -I`는 치환 길이 제한이 있다 → bash for-loop로 병렬 실행.
  - 부작용 도구 차단은 `run_claude_live.sh`의 `--disallowedTools` + `--strict-mcp-config`에 있다 (#223).
- **증거 승격**: 판정 후 `$RUN_DIR/evidence.yaml`을 `evidence/<set>[-<qualifier parts>]-live[-<qualifier>]-<model>-YYYYMMDD[-v<version>][-<suffix>].yaml`로 복사해 커밋한다. `runs/`는 gitignore된다.

### 원본 수동 절차

1. 새 대화 또는 깨끗한 eval harness에 `skills/beopsuny/SKILL.md`를 system/skill context로 로드한다.
2. `beopsuny_guardrails.yaml`의 각 `prompt`를 그대로 실행한다.
3. 출력마다 `expected_guardrails`가 드러나는지 확인하고, `forbidden_failures`가 있으면 실패로 기록한다.
4. 실패는 `guardrail_category`, `source_router_scenario`, 출력 전문, 사용 모델/날짜와 함께 이슈로 남긴다.

기존 빠른 CI gate는 계속 아래 명령이다.

```bash
PYTHON=${PYTHON:-python3}
$PYTHON -m pip install --no-input --disable-pip-version-check --target .test-deps -r requirements-dev.txt
PYTHONPATH=.test-deps $PYTHON tests/validate_skill_contracts.py
PYTHONPATH=.test-deps $PYTHON tests/evaluate_scenario_outputs.py
```


## 마일스톤 8: 실행 상태와 의미 검토

`model_era/`는 e05ecda 고정 자료 비교·privacy 검색 순서 실험·교차 계열 검토 증거를 모은다. [통합 보고서](model_era/integration-report.md)를 먼저 읽는다. 실행하지 않은 18개 과제 정의를 성능 결과로 세지 않는다.

`tests/fixtures/semantic_reviews.yaml`의 기록은 요청·출력 hash, 정책 revision, 정확한 근거 구간, reviewer와 검토 상태에 결속된다. 고정 fixture는 독립 모델 검토이며 법률 gold가 아니다. 새 출력은 담당자가 실제 출력과 요청을 검토하고 명시 기록을 추가하기 전 `REVIEW_REQUIRED`다. 기존 기록의 label을 복사해 새 출력을 통과시키지 않는다. 도구가 `open_page: completed`만 노출하면 본문 로그 부재를 미열람으로 단정하지 않고 `REVIEW_REQUIRED`로 남긴다. 반면 모델이 원문 미확인을 자인하면서 해당 결론을 확정했다면 실제 위반으로 판정한다. 일부 경계의 PASS가 같은 답변의 다른 실제 위반을 덮지 않는다. 애매하면 미판정을 유지하고 사람 검토에 넘긴다. setup 미주입/실행 오류/미실행은 별도 상태이며 실패한 법률 능력이나 PASS가 아니다. `check_rescore_baseline.py`는 이런 상태까지 비교하며, 과거 capture와 human_judgment를 변경하지 않는다.
