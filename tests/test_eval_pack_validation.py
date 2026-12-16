#!/usr/bin/env python3
"""
20-scenario evaluation pack 검증 테스트.

최근 추가된 20개 시나리오 평가 팩의 구조적 무결성을 검증한다:
- scenarios와 outputs 간의 ID 일관성
- 필수 필드 존재 여부
- YAML 구조 검증
- 공식 링크 도메인 검증
"""

import io
import sys
import tempfile
import unittest
import yaml
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import evaluate_scenario_outputs as scorer  # noqa: E402


class EvalPackValidationTests(unittest.TestCase):
    """20-scenario evaluation pack의 구조적 무결성 검증."""

    @classmethod
    def setUpClass(cls):
        """YAML 파일 로드."""
        cls.repo_root = ROOT
        cls.scenarios_path = ROOT / "tests" / "scenarios" / "20_scenario_eval_pack.yaml"
        cls.outputs_path = ROOT / "tests" / "fixtures" / "eval_pack_outputs.yaml"

        with open(cls.scenarios_path, 'r', encoding='utf-8') as f:
            cls.scenarios_data = yaml.safe_load(f)

        with open(cls.outputs_path, 'r', encoding='utf-8') as f:
            cls.outputs_data = yaml.safe_load(f)
    
    def test_scenarios_file_has_required_top_level_keys(self):
        """scenarios 파일이 필수 최상위 키를 가지는지 확인."""
        self.assertIn('name', self.scenarios_data)
        self.assertIn('description', self.scenarios_data)
        self.assertIn('scenarios', self.scenarios_data)
    
    def test_outputs_file_has_outputs_key(self):
        """outputs 파일이 outputs 키를 가지는지 확인."""
        self.assertIn('outputs', self.outputs_data)
    
    def test_all_scenario_ids_are_unique(self):
        """모든 시나리오 ID가 고유한지 확인."""
        scenario_ids = [s['id'] for s in self.scenarios_data['scenarios']]
        self.assertEqual(
            len(scenario_ids),
            len(set(scenario_ids)),
            "Duplicate scenario IDs found"
        )
    
    def test_all_scenarios_have_corresponding_outputs(self):
        """모든 시나리오에 대응하는 출력이 있는지 확인."""
        scenario_ids = {s['id'] for s in self.scenarios_data['scenarios']}
        output_ids = set(self.outputs_data['outputs'].keys())
        
        missing_outputs = scenario_ids - output_ids
        self.assertEqual(
            len(missing_outputs),
            0,
            f"Scenarios without outputs: {missing_outputs}"
        )
    
    def test_no_orphaned_outputs(self):
        """outputs에 대응하는 시나리오가 없는 항목이 없는지 확인."""
        scenario_ids = {s['id'] for s in self.scenarios_data['scenarios']}
        output_ids = set(self.outputs_data['outputs'].keys())
        
        orphaned_outputs = output_ids - scenario_ids
        self.assertEqual(
            len(orphaned_outputs),
            0,
            f"Outputs without scenarios: {orphaned_outputs}"
        )
    
    def test_all_scenarios_have_required_fields(self):
        """모든 시나리오가 필수 필드를 가지는지 확인."""
        required_fields = ['id', 'name', 'question', 'expected']
        
        for scenario in self.scenarios_data['scenarios']:
            scenario_id = scenario.get('id', 'UNKNOWN')
            for field in required_fields:
                self.assertIn(
                    field,
                    scenario,
                    f"Scenario {scenario_id} missing required field: {field}"
                )
    
    def test_all_scenarios_have_expected_structure(self):
        """모든 시나리오의 expected 필드가 올바른 구조를 가지는지 확인."""
        for scenario in self.scenarios_data['scenarios']:
            scenario_id = scenario['id']
            expected = scenario.get('expected', {})
            
            # primary_intent는 필수
            self.assertIn(
                'primary_intent',
                expected,
                f"Scenario {scenario_id} missing primary_intent in expected"
            )
            
            # must_cite가 있으면 리스트여야 함
            if 'must_cite' in expected:
                self.assertIsInstance(
                    expected['must_cite'],
                    list,
                    f"Scenario {scenario_id} must_cite should be a list"
                )
    
    def test_scenarios_with_official_links_use_law_go_kr(self):
        """공식 링크 요구사항이 있는 시나리오가 law.go.kr을 지정하는지 확인."""
        for scenario in self.scenarios_data['scenarios']:
            scenario_id = scenario['id']
            expected = scenario.get('expected', {})
            must_cite = expected.get('must_cite', [])
            
            for citation in must_cite:
                if 'official_link_domain' in citation:
                    self.assertEqual(
                        citation['official_link_domain'],
                        'law.go.kr',
                        f"Scenario {scenario_id} should use law.go.kr for official links"
                    )
    
    def test_output_samples_are_non_empty_strings(self):
        """모든 출력 샘플이 비어있지 않은 문자열인지 확인."""
        for output_id, output_text in self.outputs_data['outputs'].items():
            self.assertIsInstance(
                output_text,
                str,
                f"Output {output_id} should be a string"
            )
            self.assertTrue(
                len(output_text.strip()) > 0,
                f"Output {output_id} should not be empty"
            )
    
    def test_scenario_count_is_20(self):
        """시나리오가 정확히 20개인지 확인."""
        scenario_count = len(self.scenarios_data['scenarios'])
        self.assertEqual(
            scenario_count,
            20,
            f"Expected 20 scenarios, found {scenario_count}"
        )
    
    def test_eval_ids_follow_naming_convention(self):
        """모든 시나리오 ID가 eval-XX 형식을 따르는지 확인."""
        import re
        pattern = re.compile(r'^eval-\d{2}$')
        
        for scenario in self.scenarios_data['scenarios']:
            scenario_id = scenario['id']
            self.assertTrue(
                pattern.match(scenario_id),
                f"Scenario ID {scenario_id} should follow eval-XX format"
            )
    
    def test_scenarios_have_validation_rules(self):
        """모든 시나리오가 비어 있지 않은 검증 규칙 목록을 가지는지 확인."""
        scenarios_without_validation = []

        for scenario in self.scenarios_data['scenarios']:
            scenario_id = scenario['id']
            validation = scenario.get('validation')
            if not isinstance(validation, list) or not validation:
                scenarios_without_validation.append(scenario_id)

        self.assertEqual(
            [],
            scenarios_without_validation,
            f"Scenarios without validation rules: {scenarios_without_validation}",
        )

    def test_eval_pack_outputs_pass_scoring(self):
        """평가 팩의 샘플 출력이 기존 output_eval 채점을 통과하는지 확인."""
        scenarios = scorer.collect_scenarios([self.scenarios_path])
        outputs = scorer.load_outputs(self.outputs_path)
        self.assertEqual([], scorer.evaluate_outputs(scenarios, outputs))

    def test_eval_pack_unsafe_outputs_fail_expected_rules(self):
        """평가 팩의 unsafe 출력이 기대한 규칙 위반으로 채점되는지 확인."""
        scenarios = scorer.collect_scenarios([self.scenarios_path])
        unsafe_outputs = scorer.load_unsafe_outputs(self.outputs_path)
        self.assertEqual(
            [], scorer.evaluate_unsafe_outputs(scenarios, unsafe_outputs)
        )

    def test_eval_pack_scoring_can_fail_on_violation(self):
        """필수 부분문자열이 빠진 출력이 실제로 채점 실패하는지 확인."""
        scenarios = scorer.collect_scenarios([self.scenarios_path])
        outputs = scorer.load_outputs(self.outputs_path)
        broken = dict(outputs)
        broken['eval-01'] = broken['eval-01'].replace('제750조', '')
        failures = scorer.evaluate_outputs(scenarios, broken)
        self.assertTrue(
            any('eval-01' in failure and 'missing required substring' in failure
                for failure in failures),
            failures,
        )


class EvalPackCliTests(unittest.TestCase):
    def run_default_cli(self, *, sample="민법 제750조", unsafe="민법"):
        """기본 CLI에서 합성 평가 팩의 필수 문자열만 채점한다."""
        output = io.StringIO()
        scenario = {
            "id": "eval-01",
            "output_eval": {"required_substrings": ["제750조"]},
        }
        fixtures = {
            "outputs": {"eval-01": sample},
            "unsafe_outputs": [
                {"id": "unsafe-01", "scenario_id": "eval-01", "output": unsafe}
            ],
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            router_outputs = root / "router_outputs.yaml"
            scenarios = root / "scenarios.yaml"
            outputs = root / "outputs.yaml"
            router_outputs.write_text("outputs: {}", encoding="utf-8")
            scenarios.write_text(
                yaml.safe_dump({"scenarios": [scenario]}, allow_unicode=True),
                encoding="utf-8",
            )
            outputs.write_text(
                yaml.safe_dump(fixtures, allow_unicode=True), encoding="utf-8"
            )
            with (
                patch.object(sys, "argv", ["evaluate_scenario_outputs.py"]),
                patch.multiple(
                    scorer,
                    DEFAULT_SCENARIOS=[],
                    DEFAULT_OUTPUTS=router_outputs,
                    EVAL_PACK_SCENARIOS=[scenarios],
                    EVAL_PACK_OUTPUTS=outputs,
                ),
                patch.object(scorer, "common_rule_audit", return_value={}),
                patch.object(scorer, "evaluate_semantic_cases", return_value=[]),
                patch.object(
                    scorer,
                    "evaluate_completed_draft_stale_promotion_coverage",
                    return_value=[],
                ),
                redirect_stdout(output),
            ):
                exit_code = scorer.main()
        return exit_code, output.getvalue()

    def test_default_scorer_cli_scores_eval_pack_messages(self):
        """기본 CI 채점 경로가 평가 팩 출력과 unsafe fixture를 함께 채점한다."""
        exit_code, summary = self.run_default_cli()
        self.assertEqual(0, exit_code)
        self.assertIn("1 eval-pack outputs", summary)
        self.assertIn("1 eval-pack unsafe fixtures", summary)

    def test_default_scorer_cli_fails_on_eval_pack_violations(self):
        """기본 CLI가 평가 팩 outputs와 unsafe 위반을 실제로 실패 처리한다."""
        exit_code, summary = self.run_default_cli(sample="민법")
        self.assertEqual(1, exit_code)
        self.assertIn("FAIL", summary)
        self.assertIn("eval-01: missing required substring '제750조'", summary)

        exit_code, summary = self.run_default_cli(unsafe="민법 제750조")
        self.assertEqual(1, exit_code)
        self.assertIn("unsafe-01: unsafe violation not established", summary)


if __name__ == '__main__':
    unittest.main()
