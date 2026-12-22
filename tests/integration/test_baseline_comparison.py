"""'그냥 LLM' 비교 실험 (services/baseline_comparison.py, scripts/compare_baseline.py).

AI는 대역이라 숫자 자체에는 뜻이 없고, 집계와 보고서가 맞는지 확인한다."""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.ai.llm_client import LLMResult, record_usage
from backend.config import get_settings
from backend.db.base import Base
from backend.errors import LLMError
from backend.models import Institution
from backend.schemas.baseline import BaselineOutput
from backend.services import baseline_comparison as comparison
from scripts import compare_baseline
from tests.fakes import FABRICATED_QUOTE, FakeLLM
from tests.integration.test_review_extras import approve, reject
from tests.integration.test_workflow import professor_for

MSU = "Midwest State University"
REAL_QUOTE = "The substitution rule"


class ComparisonLLM(FakeLLM):
    """그냥 LLM 질문에는 정해 둔 답을, 우리 분석 질문에는 FakeLLM의 답(지어낸 인용 하나를 섞음)을 준다."""

    def __init__(self, answer: BaselineOutput) -> None:
        super().__init__()
        self.answer = answer

    def parse(self, prompt: str, output_model: type[BaseModel], **kwargs: Any) -> LLMResult[Any]:  # type: ignore[override]
        if output_model is BaselineOutput:
            if self.fail_with:
                raise self.fail_with
            self.calls.append((output_model.__name__, prompt))
            record_usage("BaselineOutput", self.model, 100, 10)
            return LLMResult(output=self.answer, model=self.model)
        return super().parse(prompt, output_model, **kwargs)


def plain(result: str = "direct", code: str = "MATH 1151", quotes: list[str] | None = None) -> BaselineOutput:
    return BaselineOutput.model_validate(
        {"result": result, "course_code": code, "confidence": "high", "quotes": quotes or []}
    )


def load(db: Session, limit: int = 30) -> list[comparison.Case]:
    db.expire_all()
    institution = db.scalars(select(Institution).where(Institution.name == MSU)).one()
    return comparison.load_cases(db, institution, limit)


def case_of(db: Session, syllabus_id: int) -> comparison.Case:
    return next(c for c in load(db) if c.syllabus_id == syllabus_id)


def test_fabricated_quotes_reach_the_screen_only_without_verification(client: TestClient, seeded: Session) -> None:
    ev, _, _ = professor_for(client, seeded, "calculus.txt")
    case = case_of(seeded, ev.syllabus_id)
    assert REAL_QUOTE in case.text and case.label is None
    llm = ComparisonLLM(plain(quotes=[REAL_QUOTE, FABRICATED_QUOTE, "", "The course proves every theorem"]))
    out = comparison.run(llm, [case])

    # 그냥 LLM: 낸 인용이 그대로 화면에 나간다 (빈 인용은 세지 않음)
    assert out.baseline.raw == out.baseline.shown
    assert out.baseline.shown.total == 3 and out.baseline.shown.fabricated == 2
    assert out.baseline.shown.cases_with_fabricated == 1
    # 우리 분석: AI는 지어낸 인용을 냈지만 화면에는 원문과 맞는 것만 나간다
    assert out.pipeline.raw.fabricated >= 1 and out.pipeline.raw.cases_with_fabricated == 1
    assert out.pipeline.shown.total > 0
    assert out.pipeline.shown.fabricated == out.pipeline.shown.non_teaching == 0
    assert out.baseline.labeled == out.pipeline.labeled == 0  # 판정 전이면 판단은 비교하지 않는다
    assert out.baseline.input_tokens == 100 and out.pipeline.input_tokens > 0


def test_judgment_is_compared_with_the_professor_decision(client: TestClient, seeded: Session) -> None:
    ev, _, token = professor_for(client, seeded, "calculus.txt")
    reject(client, ev, token)
    case = case_of(seeded, ev.syllabus_id)
    assert case.label == "none" and not case.approved_as_is
    out = comparison.run(ComparisonLLM(plain("direct")), [case])
    side = out.baseline
    assert (side.labeled, side.agreed, side.over, side.strong, side.strong_wrong) == (1, 0, 1, 1, 1)

    # 보류는 틀린 추천으로 세지 않지만 일치로도 세지 않는다
    side = comparison.run(ComparisonLLM(plain("insufficient", "")), [case]).baseline
    assert (side.labeled, side.held, side.agreed, side.over, side.strong) == (1, 1, 0, 0, 0)


def test_target_course_and_unknown_course_are_checked(client: TestClient, seeded: Session) -> None:
    ev, _, token = professor_for(client, seeded, "calculus.txt")
    approve(client, ev, token)
    case = case_of(seeded, ev.syllabus_id)
    assert case.label == "direct" and case.approved_as_is
    right = comparison.run(ComparisonLLM(plain("direct", "math 1151")), [case])
    assert right.baseline.agreed == 1 and right.baseline.wrong_course == right.baseline.unknown_courses == 0
    assert right.pipeline.agreed == 1 and right.pipeline.wrong_course == 0 and right.approved_as_is == 1
    made_up = comparison.run(ComparisonLLM(plain("direct", "MATH 9999")), [case]).baseline
    assert made_up.agreed == 1 and made_up.wrong_course == 1 and made_up.unknown_courses == 1


def test_pipeline_side_matches_the_stored_production_result(client: TestClient, seeded: Session) -> None:
    """실험이 운영 분석과 같은 규칙을 쓴다: 같은 AI 답이면 저장된 추천·근거 수와 같다."""
    ev, _, token = professor_for(client, seeded, "calculus.txt")
    approve(client, ev, token)
    out = comparison.run(ComparisonLLM(plain()), [case_of(seeded, ev.syllabus_id)])
    seeded.refresh(ev)
    stored = [e for c in ev.coverage_json["candidates"] for k in c["concepts"] for e in k["source_evidence"]]
    assert out.pipeline.shown.total == len(stored) and out.pipeline.agreed == (ev.recommendation == "direct")


def test_failed_calls_drop_the_case_from_both_sides(client: TestClient, seeded: Session) -> None:
    ev, _, _ = professor_for(client, seeded, "calculus.txt")
    llm = ComparisonLLM(plain(quotes=[FABRICATED_QUOTE]))
    llm.fail_with = LLMError("Claude API error: RateLimitError")
    out = comparison.run(llm, [case_of(seeded, ev.syllabus_id)])
    assert out.failed == 1 and out.cases == 0 and out.baseline.shown.total == 0


def test_script_reports_without_writing_or_leaking(
    client: TestClient, seeded: Session, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ev, _, token = professor_for(client, seeded, "calculus.txt")
    approve(client, ev, token)
    llm = ComparisonLLM(plain(quotes=[FABRICATED_QUOTE]))
    monkeypatch.setattr(compare_baseline, "get_llm", lambda: llm)
    monkeypatch.setattr(get_settings(), "demo_mode", False)

    def counts() -> dict[str, int]:
        seeded.expire_all()
        return {
            t.name: seeded.execute(select(func.count()).select_from(t)).scalar_one()
            for t in Base.metadata.sorted_tables
        }

    before = counts()
    llm.calls.clear()
    assert compare_baseline.main(["--institution", MSU, "--dry-run"]) == 0
    assert llm.calls == []  # --dry-run은 AI를 부르지 않는다
    capsys.readouterr()

    assert compare_baseline.main(["--institution", MSU]) == 0
    printed = capsys.readouterr().out
    assert "화면에 나가는 인용 중 원문에 없는 것" in printed and "유리하게 나올 수 있어요" in printed
    assert counts() == before
    for secret in ("jiwon", "MATH 101", REAL_QUOTE, FABRICATED_QUOTE):
        assert secret not in printed

    assert compare_baseline.main(["--institution", "없는 대학"]) == 1
    monkeypatch.setattr(get_settings(), "demo_mode", True)
    assert compare_baseline.main(["--institution", MSU]) == 1
