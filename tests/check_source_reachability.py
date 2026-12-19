#!/usr/bin/env python3
"""소스 도달성 헬스체크 (기본 도구 / 로컬 미러 / 법망 API / law.go.kr 링크).

다섯 축을 점검한다:
0. 기본 도구 경로 — legalize 데이터(GitHub 저장소 4개 + PyPI `legalize-cli`)와
   korean-law-mcp(원격 `/health` + npm 패키지). GitHub API 한도(403/429)는
   도구 고장이 아니라 판정 보류(WARN)다.
1. 로컬 미러 동기화 — legalize-kr, precedent-kr, admrule-kr, ordinance-kr
   (upstream HEAD 해시 비교; 커밋 날짜는 정보용 — precedent-kr은 판례
   선고일을 커밋 날짜로 쓰는 합성 히스토리라 날짜 기반 판정이 무의미하다)
2. 법망 API 가용성 — search endpoint 응답
3. law.go.kr 링크 rot — 법령·판례 대표 링크 HTTP 상태

릴리즈 전 또는 필요 시 수동 실행. 네트워크 의존이므로 O1/O2 정적 게이트에
포함하지 않는다. 실패는 "조회 실패"이며 "개정 없음"이 아니다.

`--dns-links`: CI 등 국외 vantage용. 한국 정부 사이트는 국외에서 HTTP가
timeout/거부될 수 있어(실측: GitHub 러너에서 law.go.kr timeout, 법망 410)
링크 축은 DNS 해석만 판정하고(glaw류 도메인 사망은 DNS로 전 세계에서 감지됨)
법망 축의 연결·HTTP 실패는 WARN으로 낮춘다. 수용 기한 만료는 그 보류에
넣지 않는다 — 공지를 읽은 뒤의 정책 판정이라 CI에서도 FAIL이다. 구분은
detail 문구가 아니라 명시적 reason이다. 사용자 vantage(국내) 판정은 로컬 실행이 기준.

CI vs 로컬 커버리지 — 이 도크스트링이 이 계약의 집이다 (#286). 다른 표면은
포인터만 둔다 (`README.md` 릴리즈 체크리스트 2번 ·
`.github/workflows/source-reachability.yml` cron·이슈 메커닉).
- CI (`--dns-links`, 미러 clone 안 함): ① 미러 축은 항상 `NOT_INSTALLED`
  (FAIL 아님, 조용히 넘어감). ② 법망 축은 서비스가 공지한 중단 동안 자기만료
  WARN (아래 `BEOPMANG_PAUSE_ACCEPTED_UNTIL`). 기한 경과 FAIL은 국외 보류로
  내리지 않는다. ③ 링크 축은 DNS 해석만.
  ④ 기본 도구 축(GitHub·PyPI·npm·korean-law-mcp 원격)은 국외 호스팅이라 CI에서도
  HTTP로 돈다. 러너가 IP를 공유해 GitHub API 한도에 걸리면 WARN(판정 보류)이다.
  그러므로 CI의 그린은 "기본 도구 FAIL 없음(한도 초과는 판정 보류) + law.go.kr 도메인 생존"이지 전 축 정상이
  아니다 — 법망 수용 기한 `2027-06-30`까지 이 상태가 유지된다. 이 워크플로의 원래
  목적인 glaw류 도메인 사망 감지는 그대로다.
- 로컬 릴리즈 체크 (`README.md` `### 릴리즈 체크리스트` 2번, 미러 설치된 국내
  vantage): 모든 축이 실제로 돈다(미러 축은 설치된 경우). 릴리즈 전 도달성
  판정은 이 경로가 기준이다.
- 미러 축을 CI에서 돌릴지: **돌리지 않는다** — clone 비용·weekly cron 시간
  예산이 크고, CI의 역할은 도메인 사망 감지(DNS로 충분)이지 미러 freshness가
  아니다. 미러 staleness는 로컬 릴리즈 체크가 담당한다. 번복하려면 clone 비용과
  cron 예산을 함께 다시 판단한다.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date
from pathlib import Path
from typing import Any

from git_env import _git_env


SOURCE_FAMILIES = ("legalize-kr", "precedent-kr", "admrule-kr", "ordinance-kr")
GIT_TIMEOUT = 60
HTTP_TIMEOUT = 15
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
GITHUB_API_REPOS = "https://api.github.com/repos/legalize-kr"
LEGALIZE_CLI_PYPI_URL = "https://pypi.org/pypi/legalize-cli/json"
KOREAN_LAW_MCP_HEALTH_URL = "https://mcp.gomdori.app/health"
KOREAN_LAW_MCP_NPM_URL = "https://registry.npmjs.org/korean-law-mcp/latest"
BEOPMANG_SEARCH_URL = (
    "https://api.beopmang.org/law?action=search&q="
    + urllib.parse.quote("개인정보보호법")
)
LINK_CHECKS = (
    (
        "law.go.kr 법령",
        "https://www.law.go.kr/"
        + urllib.parse.quote("법령/개인정보보호법", safe="/"),
    ),
    (
        "law.go.kr 판례",
        "https://www.law.go.kr/LSW/precInfoP.do?precSeq=233797",
    ),
)

STATUS_WIDTH = 15

# 서비스가 스스로 공지한 중단은 원인불명 실패와 다르다 — 대체 경로로 내려가면
# 되는 알려진 조건이고, 릴리즈마다 손으로 넘겨야 하는 빨간불이면 게이트를 아무도
# 읽지 않게 된다. 그래서 WARN으로 낮추되 freshness_debt의 `overdue_resolve_by`와
# 같은 자기만료를 준다: 아래 날짜가 지나면 서비스가 여전히 공지 중이어도 FAIL로
# 돌아간다. 무기한 WARN은 조용한 영속화다. 날짜를 연장하지 말고 그때 다시 판단한다.
#
# 수용 기한(2027-06-30)이 복구 예상(estimated_recovery 2027-Q1)보다 약 2분기
# 뒤인 것은 의도다 (#286) — 복구가 예상보다 늦어지는 날 한 번에 WARN→FAIL로
# 뒤집히면 그 지연이 즉시 빨간불이 되어 게이트를 아무도 읽지 않는다. 버퍼가
# 있어야 "재판단 시점"이 의미 있다. 기한을 미루는 것이 아니라, 지난 뒤에
# 다시 판단하게 두는 것 — 바로 위 자기만료 문장의 연장선이다.
BEOPMANG_PAUSE_ACCEPTED_UNTIL = "2027-06-30"
BEOPMANG_PAUSE_TRACKED_ISSUE = "https://github.com/sungjunlee/beopsuny-skill/issues/268"
# 국외 vantage 보류와 구별하는 명시적 이유. detail 문구로 추정하지 않는다 (#369).
BEOPMANG_REASON_ACCEPTANCE_EXPIRED = "acceptance_expired"


def data_root() -> Path:
    root = os.environ.get("BEOPSUNY_DATA_ROOT", str(Path.home() / ".beopsuny"))
    return Path(root).expanduser() / "data"


def run_git(repo: Path, *args: str) -> tuple[int, str]:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            env=_git_env(),
            timeout=GIT_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        return 1, f"timeout after {GIT_TIMEOUT}s"
    if result.returncode != 0:
        return result.returncode, (result.stderr or result.stdout).strip()
    return 0, result.stdout.removesuffix("\n")


def check_mirror(family: str) -> dict[str, Any]:
    axis = f"로컬 미러/{family}"
    path = data_root() / family
    if not path.is_dir():
        return {
            "status": "NOT_INSTALLED",
            "axis": axis,
            "detail": "degradation 경로 사용 (실패 아님)",
        }

    code, head = run_git(path, "rev-parse", "HEAD")
    if code != 0 or not head:
        return {
            "status": "FAIL",
            "axis": axis,
            "detail": f"git rev-parse 실패: {head or 'empty'}",
        }

    # staleness 판정은 upstream HEAD 해시 비교로 한다. 커밋 날짜는 정보용 —
    # precedent-kr은 판례 선고일을 커밋 날짜로 쓰는 합성 히스토리라(최신
    # HEAD가 1999년) 날짜 기반 판정이 무의미하다. upstream이 히스토리를
    # 재생성(diverge)해도 해시 불일치로 동일하게 잡힌다.
    _, iso = run_git(path, "log", "-1", "--format=%cI")
    code, remote = run_git(path, "ls-remote", "origin", "HEAD")
    if code != 0 or not remote:
        return {
            "status": "FAIL",
            "axis": axis,
            "detail": f"ls-remote 실패 (원격 도달 불가): {remote or 'empty'}",
        }

    # ls-remote의 HEAD 패턴은 refs/remotes/origin/HEAD 등도 반환한다.
    heads = re.findall(r"^([0-9a-f]{40})\tHEAD$", remote, re.MULTILINE)
    if len(heads) != 1:
        return {"status": "FAIL", "axis": axis, "detail": "ls-remote HEAD 응답 형식 오류"}
    remote_head = heads[0]
    if remote_head == head:
        return {
            "status": "OK",
            "axis": axis,
            "detail": f"upstream 일치 (HEAD {head[:11]}, last_commit={iso})",
        }
    return {
        "status": "WARN",
        "axis": axis,
        "detail": (
            f"upstream 불일치 — 재동기화 필요: 로컬 미러 절차를 따른다 "
            f"(pull --ff-only 선행, 실패해도 자동으로 덮어쓰지 않으며 "
            f"사용자 승인 후에만 재설정 — source-access.md '로컬 미러' 참조; "
            f"local {head[:11]}, upstream {remote_head[:11]}, last_commit={iso})"
        ),
    }


def http_get(
    url: str, timeout: int = HTTP_TIMEOUT, max_bytes: int | None = 4096
) -> tuple[int | None, bytes, str]:
    """Return (status_or_None, body_or_empty, error_reason)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            # 링크 rot 검사는 본문 일부면 된다. JSON 축은 max_bytes=None으로 전체를 읽는다.
            return resp.getcode(), resp.read(max_bytes), ""
    except urllib.error.HTTPError as exc:
        body = exc.read() if exc.fp is not None else b""
        return exc.code, body, f"HTTP {exc.code}"
    except urllib.error.URLError as exc:
        return None, b"", f"connection error: {exc.reason}"
    except TimeoutError:
        return None, b"", "timeout"
    except Exception as exc:  # noqa: BLE001 — 헬스체크는 모든 네트워크 예외를 FAIL로
        return None, b"", f"{type(exc).__name__}: {exc}"


def declared_outage(text: str, today: str) -> dict[str, str] | None:
    """서비스가 스스로 공지한 중단이면 판정을 돌려주고, 아니면 None.

    `error` 값이 아니라 **응답 shape**으로 알아본다 — 벤더는 코드 이름을 바꾸고
    (`service_maintenance` → `service_paused`, #268), 코드를 열거하는 판정은 그때마다
    조용히 빗나간다. 사람이 읽을 공지(`service_notice`)를 담은 `ok: false` 응답이
    "서비스가 자기 입으로 밝힌 중단"의 구조다.
    """
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("ok") is not False:
        return None
    notice = payload.get("service_notice")
    if not isinstance(notice, dict):
        return None

    recovery = notice.get("estimated_recovery") or payload.get("estimated_recovery") or "미공지"
    detail = f"서비스 공지 중단 (복구 예상 {recovery}, 조회 실패 ≠ 개정 없음)"
    if today > BEOPMANG_PAUSE_ACCEPTED_UNTIL:
        return {
            "status": "FAIL",
            "reason": BEOPMANG_REASON_ACCEPTANCE_EXPIRED,
            "detail": (
                f"{detail} — 수용 기한 {BEOPMANG_PAUSE_ACCEPTED_UNTIL} 경과. "
                f"경로 유지 여부를 다시 판단한다: {BEOPMANG_PAUSE_TRACKED_ISSUE}"
            ),
        }
    return {"status": "WARN", "detail": f"{detail}, {BEOPMANG_PAUSE_ACCEPTED_UNTIL}까지 수용"}


def check_beopmang(today: str | None = None) -> dict[str, Any]:
    # 조회 실패는 개정 없음이 아니다 — 이 헬스체크는 스킬 계약의 실패 의미론을 따른다.
    axis = "법망 API"
    today = today or date.today().isoformat()
    # JSON 축은 본문 전체를 읽는다. 기본 4096에서 자르면 정상 응답이 non-JSON이 된다 (#369).
    status, body, err = http_get(BEOPMANG_SEARCH_URL, max_bytes=None)
    text = body.decode("utf-8", errors="replace")

    if err == "timeout" or "timeout" in err.lower():
        return {"status": "FAIL", "axis": axis, "detail": "timeout (조회 실패)"}
    if status is None:
        return {"status": "FAIL", "axis": axis, "detail": f"{err} (조회 실패)"}
    outage = declared_outage(text, today)
    if outage:
        result: dict[str, Any] = {
            "status": outage["status"],
            "axis": axis,
            "detail": outage["detail"],
        }
        reason = outage.get("reason")
        if reason:
            result["reason"] = reason
        return result
    if status >= 500:
        return {
            "status": "FAIL",
            "axis": axis,
            "detail": f"HTTP {status} (조회 실패)",
        }
    if status != 200:
        return {"status": "FAIL", "axis": axis, "detail": f"HTTP {status}"}

    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return {"status": "FAIL", "axis": axis, "detail": "non-JSON body (조회 실패)"}

    # 200 + `ok: false`는 공지 없이 실패한 응답이다. 계약 문서가 규정한 실패 구조
    # 그대로이므로, 공지 shape이 아니라는 이유로 그린이 되면 안 된다 — WARN은
    # 서비스가 스스로 밝힌 중단에만 준다 (PR #269 codex 리뷰).
    if isinstance(payload, dict) and payload.get("ok") is False:
        reason = payload.get("error") or "사유 미상"
        return {"status": "FAIL", "axis": axis, "detail": f"ok: false ({reason}) — 조회 실패"}

    summary = summarize_beopmang(payload)
    return {"status": "OK", "axis": axis, "detail": summary}


def summarize_beopmang(payload: Any) -> str:
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, dict) and "total" in data:
            return f"200 + JSON, total={data['total']}"
        results = payload.get("results")
        if isinstance(results, list):
            return f"200 + JSON, results={len(results)}"
        if isinstance(data, dict) and isinstance(data.get("results"), list):
            return f"200 + JSON, results={len(data['results'])}"
    return "200 + JSON"


def get_json(url: str) -> tuple[int | None, Any, str]:
    status, body, err = http_get(url, max_bytes=None)
    if status is None:
        return None, None, err
    try:
        return status, json.loads(body.decode("utf-8", errors="replace")), err
    except json.JSONDecodeError:
        return status, None, err or "non-JSON body"


def check_legalize_data() -> dict[str, Any]:
    """기본 경로 1: legalize 도구가 읽는 GitHub 저장소와 배포 패키지."""
    axis = "기본 도구/legalize 데이터"
    pushed = []
    deferred = ""
    for family in SOURCE_FAMILIES:
        status, payload, err = get_json(f"{GITHUB_API_REPOS}/{family}")
        message = str(payload.get("message", "")) if isinstance(payload, dict) else ""
        if status == 429 or (status == 403 and "rate limit" in message.lower()):
            # 한도는 판정 보류다. 독립적인 PyPI 축은 그래도 확인해야 패키지 장애를 놓치지 않는다.
            deferred = f"GitHub API 한도 ({family}, HTTP {status}) — 판정 보류, 조회 실패 ≠ 데이터 없음"
            break
        if status != 200 or not isinstance(payload, dict):
            return {"status": "FAIL", "axis": axis, "detail": f"{family}: {err or f'HTTP {status}'} (조회 실패)"}
        if payload.get("archived") or payload.get("disabled"):
            return {"status": "FAIL", "axis": axis, "detail": f"{family}: archived/disabled — 기본 경로 재검토"}
        pushed.append(f"{family} {str(payload.get('pushed_at', '?'))[:10]}")

    status, payload, err = get_json(LEGALIZE_CLI_PYPI_URL)
    if status != 200 or not isinstance(payload, dict):
        return {"status": "FAIL", "axis": axis, "detail": f"PyPI legalize-cli: {err or f'HTTP {status}'}"}
    info = payload.get("info")
    if not isinstance(info, dict):
        return {"status": "FAIL", "axis": axis, "detail": "PyPI legalize-cli: 예상 밖 응답 형태 (info)"}
    version = info.get("version", "?")
    if deferred:
        return {"status": "WARN", "axis": axis, "detail": f"legalize-cli {version}; {deferred}"}
    return {"status": "OK", "axis": axis, "detail": f"legalize-cli {version}; pushed " + ", ".join(pushed)}


def check_korean_law_mcp() -> dict[str, Any]:
    """기본 경로 2: korean-law-mcp 원격 서버와 로컬 실행용 npm 패키지."""
    axis = "기본 도구/korean-law-mcp"
    status, payload, err = get_json(KOREAN_LAW_MCP_HEALTH_URL)
    if status != 200 or not isinstance(payload, dict) or payload.get("status") != "ok":
        return {"status": "FAIL", "axis": axis, "detail": f"원격 /health: {err or f'HTTP {status}'} (조회 실패)"}
    status, payload, err = get_json(KOREAN_LAW_MCP_NPM_URL)
    if status != 200 or not isinstance(payload, dict):
        return {"status": "FAIL", "axis": axis, "detail": f"npm korean-law-mcp: {err or f'HTTP {status}'}"}
    return {"status": "OK", "axis": axis, "detail": f"원격 health ok; npm {payload.get('version', '?')}"}


def check_link(label: str, url: str, dns_only: bool = False) -> dict[str, Any]:
    axis = f"링크/{label}"
    if dns_only:
        host = urllib.parse.urlsplit(url).hostname or ""
        try:
            socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
        except OSError as exc:
            return {
                "status": "FAIL",
                "axis": axis,
                "detail": f"DNS 미해석 — 도메인 사망 의심: {exc} ({host})",
            }
        return {"status": "OK", "axis": axis, "detail": f"DNS resolved ({host})"}
    status, _body, err = http_get(url)
    if status == 200:
        return {"status": "OK", "axis": axis, "detail": f"HTTP 200 ({url})"}
    if status is None:
        return {"status": "FAIL", "axis": axis, "detail": f"{err} ({url})"}
    return {"status": "FAIL", "axis": axis, "detail": f"HTTP {status} ({url})"}


def format_line(check: dict[str, Any]) -> str:
    tag = f"[{check['status']}]"
    return f"{tag:<{STATUS_WIDTH + 2}} {check['axis']:<28} {check['detail']}"


def summarize(checks: list[dict[str, Any]]) -> tuple[str, int]:
    counts = {"OK": 0, "WARN": 0, "FAIL": 0, "NOT_INSTALLED": 0}
    for check in checks:
        counts[check["status"]] = counts.get(check["status"], 0) + 1
    if counts["FAIL"]:
        result = "FAIL"
        exit_code = 1
    elif counts["WARN"]:
        result = "WARN"
        exit_code = 0
    else:
        result = "OK"
        exit_code = 0
    line = (
        f"RESULT: {result} "
        f"(ok={counts['OK']} warn={counts['WARN']} "
        f"fail={counts['FAIL']} not_installed={counts['NOT_INSTALLED']})"
    )
    return line, exit_code


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="소스 도달성 헬스체크 (기본 도구 / 미러 / 법망 / 링크)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="리포트 끝에 machine-readable JSON 출력",
    )
    parser.add_argument(
        "--dns-links",
        action="store_true",
        help=(
            "국외 vantage(CI)용: 링크 축은 DNS 해석만, 법망 연결·HTTP 실패는 WARN. "
            "수용 기한 만료는 FAIL 유지"
        ),
    )
    return parser.parse_args(argv)


def run_checks(dns_links: bool = False, today: str | None = None) -> list[dict[str, Any]]:
    checks = [check_legalize_data(), check_korean_law_mcp()]
    checks.extend(check_mirror(family) for family in SOURCE_FAMILIES)
    beopmang = check_beopmang(today=today)
    if (
        dns_links
        and beopmang["status"] == "FAIL"
        and beopmang.get("reason") != BEOPMANG_REASON_ACCEPTANCE_EXPIRED
    ):
        # 국외 vantage의 연결·HTTP 판정은 신뢰 불가(geo 차이) — 보류.
        # 수용 기한 만료는 reason으로만 구분한다. detail 문구로 추정하지 않는다 (#369).
        beopmang = {
            "status": "WARN",
            "axis": beopmang["axis"],
            "detail": f"{beopmang['detail']} — 국외 vantage, 판정 보류",
        }
    checks.append(beopmang)
    checks.extend(check_link(label, url, dns_only=dns_links) for label, url in LINK_CHECKS)
    return checks


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    checks = run_checks(dns_links=args.dns_links)
    for check in checks:
        print(format_line(check))
    summary_line, exit_code = summarize(checks)
    print(summary_line)
    if args.json:
        print(
            json.dumps(
                {
                    "result": summary_line.split()[1],
                    "checks": checks,
                    "summary": summary_line,
                },
                ensure_ascii=False,
            )
        )
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
