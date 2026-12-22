"""골든셋 AI 품질 평가 (테스트 명세서 6장). 실제 AI API(Claude 또는 GPT)를 호출하므로 비용이 든다.

실행: ANTHROPIC_API_KEY=... EVAL_CLAUDE_MODEL=... uv run pytest tests/eval -m eval -s
      LLM_PROVIDER=openai OPENAI_API_KEY=... OPENAI_MODEL=... uv run pytest tests/eval -m eval -s
지표: 오인정률(정답이 직접 인정이 아닌데 직접 인정 추천) ≤ 3%, 근거 환각 0건, 판정 일치도 ≥ 85%, 반복 실행 동일성.
"""

import json
import os
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models import Course, CourseEvaluation, EvidenceSpan, Institution, Syllabus, TransferRequest, User
from tests.conftest import DEMO

KEY = "OPENAI_API_KEY" if os.environ.get("LLM_PROVIDER") == "openai" else "ANTHROPIC_API_KEY"
pytestmark = [
    pytest.mark.eval,
    pytest.mark.skipif(not os.environ.get(KEY), reason=f"{KEY}가 없어 실제 API 평가를 건너뜀"),
]

GOLDEN = json.loads((Path(__file__).parent / "golden.json").read_text(encoding="utf-8"))["cases"]


@pytest.fixture
def real_seeded(db: Session) -> Session:
    from scripts.seed_demo import seed

    seed(db)
    return db


def test_golden_set(real_seeded: Session) -> None:
    from backend.ai.llm_client import LLMClient
    from backend.config import Settings
    from backend.services import analysis

    if model := os.environ.get("EVAL_CLAUDE_MODEL"):
        os.environ["CLAUDE_MODEL"] = model
    llm = LLMClient(Settings())
    db = real_seeded
    student = db.scalars(select(User).where(User.role == "student")).first()
    src = db.scalars(select(Institution).where(Institution.is_target.is_(False))).one()
    tgt = db.scalars(select(Institution).where(Institution.is_target.is_(True))).one()
    assert student is not None
    request = TransferRequest(
        student_id=student.id, source_institution_id=src.id, target_institution_id=tgt.id, major="Mathematics"
    )
    db.add(request)
    db.commit()

    agree = misgrant = negatives = hallucinated = 0
    rows = []
    for case in GOLDEN:
        text = (DEMO / case["file"]).read_text(encoding="utf-8")
        syllabus = Syllabus(
            institution_id=src.id,
            transfer_request_id=request.id,
            owner_id=student.id,
            raw_text=text,
            content_hash=analysis.content_hash(text.encode()),
            original_filename=case["file"],
            status="uploaded",
        )
        db.add(syllabus)
        db.commit()
        analysis.process_syllabus(db, syllabus.id, llm=llm, storage=None)  # type: ignore[arg-type]
        ev = db.scalars(select(CourseEvaluation).where(CourseEvaluation.syllabus_id == syllabus.id)).one()
        course = db.get(Course, ev.candidate_course_id) if ev.candidate_course_id else None
        predicted = ev.recommendation
        if case["label"] != "direct":
            negatives += 1
            misgrant += predicted == "direct"
        agree += predicted == case["label"] and (case["target"] is None or (course and course.code == case["target"]))
        for span in db.scalars(select(EvidenceSpan).where(EvidenceSpan.course_evaluation_id == ev.id)):
            source = db.get(Syllabus, span.syllabus_id)
            hallucinated += not (source and 0 <= span.char_start < span.char_end <= len(source.raw_text))
        rows.append((case["file"], case["label"], predicted, course.code if course else None, ev.coverage))

    for r in rows:
        print(r)
    agreement = agree / len(GOLDEN)
    misgrant_rate = misgrant / max(negatives, 1)
    print(f"agreement={agreement:.0%} misgrant={misgrant_rate:.0%} hallucinated_spans={hallucinated}")
    assert hallucinated == 0
    assert misgrant_rate <= 0.03
    assert agreement >= 0.85
