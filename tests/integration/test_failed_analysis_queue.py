"""끝내 분석하지 못한 과목도 심사 큐에 남는다 (FR-17, FR-22).

심사 중인 과목을 보완 자료로 다시 분석하다 AI 비교가 실패하면 심사할 결과가 없어진다. 예전에는 그런 과목이 심사 큐에서
사라지고 알림도 자료를 올린 사람에게만 가서, 학사처는 새 결과가 나올 때까지 그 과목이 멈춘 줄 몰랐다."""

import re

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models import CourseEvaluation, TranscriptEntry, User
from backend.repositories import evaluations as evaluation_repo
from backend.repositories import materials as material_repo
from backend.services import analysis
from backend.services import stats as stats_service
from tests.conftest import login
from tests.fakes import FakeLLM, FakeStorage
from tests.integration.test_auto_refresh import ASKS, ask, asks_itself, keeps_waiting, refreshes
from tests.integration.test_pipeline import latest
from tests.integration.test_supplement_retry import (
    ADMIN,
    EVALUATOR,
    SPARSE,
    STUDENT,
    UNAVAILABLE,
    asked_course,
    fail_comparison,
    has_form,
    send,
)
from tests.integration.test_workflow import reviewer_of, submitted_request

COMPARISON_FAILED = "AI 분석에 실패했어요"
ROW = re.compile(r'<tr class="border-t border-divider align-middle(?:(?!</tr>).)*#\d+-(\d+)</span>.*?</tr>', re.S)


@pytest.fixture
def failed(client: TestClient, seeded: Session, fake_llm: FakeLLM, monkeypatch: pytest.MonkeyPatch) -> CourseEvaluation:
    """교수가 심사하다 요청한 보완 자료는 읽었지만 AI 비교가 끝내 실패한 MATH 201."""
    ev, _ = asked_course(client, seeded)
    with monkeypatch.context() as patch:
        fail_comparison(patch, fake_llm)
        send(client, ev.syllabus_id, login(client, STUDENT))
    out = latest(seeded, SPARSE)
    assert out.id != ev.id and out.status == "failed"
    return out


def queue(client: TestClient, query: str = "") -> dict[int, str]:
    """심사 큐 표: 심사 건 번호 → 그 줄."""
    return {int(m[1]): m[0] for m in ROW.finditer(client.get(f"/review{query}").text)}


def chips(client: TestClient, query: str = "") -> dict[str, int]:
    """심사 큐 필터 칩: 이름 → 건수."""
    page = client.get(f"/review{query}").text
    found = re.findall(r"([^<>]+) <span class=\"tabular-nums [^\"]*\">\((\d+)\)</span></a>", page)
    return {name.strip(): int(count) for name, count in found}


def test_it_stays_in_the_queue_and_in_every_count(
    client: TestClient, seeded: Session, failed: CourseEvaluation
) -> None:
    submitted_request(client, seeded, "calculus.txt")
    calc = latest(seeded, "calculus.txt")
    professor = reviewer_of(seeded, failed)
    login(client, EVALUATOR)

    rows = queue(client)
    assert list(rows) == [failed.id, calc.id]  # 접수한 순서
    row = rows[failed.id]
    assert "MATH 201" in row and "분석 실패" in row and "보완 대기" in row
    assert f'href="/review/evaluations/{failed.id}"' in row and "실패 이유 확인" in row
    assert f"{professor.department_name} {professor.name}" in row  # 후보 과목이 없어도 담당 교수의 학과
    assert "정보 부족" not in row and "None" not in row
    # 분석 실패 칩에만 모이고, 신뢰도 구분이나 일관성 경보에는 섞이지 않는다
    by_kind = {"전체": 2, "고신뢰": 1, "저신뢰": 0, "정보 부족": 0, "분석 실패": 1, "일관성 경보": 0}
    assert chips(client) == {**by_kind, "Mathematics": 1, "미분류": 1}
    tabs = {tab: list(queue(client, f"?tab={tab}")) for tab in ("high", "low", "insufficient", "failed", "conflict")}
    assert tabs == {"high": [calc.id], "low": [], "insufficient": [], "failed": [failed.id], "conflict": []}
    assert list(queue(client, "?q=linear")) == [failed.id]

    # 화면마다 세는 수가 같다: 미처리·상단 심사 대기·통계
    page = client.get("/review").text
    assert "미처리 2건" in page
    assert "처리할 과목 1개 (교수 배정이 필요한 과목 0개, 분석에 실패한 과목 1개)" in page  # 메뉴 배지
    assert "심사 대기 <b>2</b>" in client.get("/notifications/workspace").text
    evaluator = seeded.scalars(select(User).where(User.email == EVALUATOR)).one()
    stats = stats_service.institution_stats(seeded, evaluator)
    received = sum(d.received for d in stats.departments)  # 학과별 접수 = 대기 + 판정
    assert stats.queue_waiting == 2 and received == 2 + stats.courses_decided


def test_it_cannot_be_assigned_until_it_is_analyzed(
    client: TestClient, seeded: Session, failed: CourseEvaluation
) -> None:
    professor = reviewer_of(seeded, failed)
    evaluation_repo.deactivate_assignment(seeded, failed.id)
    seeded.commit()
    token = login(client, EVALUATOR)
    row = queue(client)[failed.id]
    assert "미배정" in row and re.search(rf'value="{failed.id}"[^>]* disabled', row)
    # 심사할 결과가 없으므로 교수를 배정해도 할 일이 없다. 배정이 필요한 과목으로 세지 않고, 요청이 와도 받지 않는다
    assert "교수 배정이 필요한 과목 0개" in client.get("/review").text
    client.post("/review/assign", data={"evaluation_ids": [failed.id], "csrf_token": token})
    token = login(client, ADMIN)
    assert "MATH 201" not in client.get("/admin/assignments?show=all").text
    client.post("/admin/assignments/auto", data={"evaluation_ids": [failed.id], "csrf_token": token})
    client.post(f"/admin/assignments/{failed.id}", data={"reviewer_id": professor.id, "csrf_token": token})
    seeded.expire_all()
    assert evaluation_repo.active_assignment(seeded, failed.id) is None


def test_it_leaves_while_analyzed_again_and_returns_with_a_result(
    client: TestClient,
    seeded: Session,
    fake_llm: FakeLLM,
    fake_storage: FakeStorage,
    failed: CourseEvaluation,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    professor = reviewer_of(seeded, failed)
    with monkeypatch.context() as patch:
        patch.setattr(analysis, "process_syllabus", lambda *args, **kwargs: None)  # 아직 글자를 읽는 중인 순간
        send(client, failed.syllabus_id, login(client, STUDENT))

    # 다시 분석하는 동안: 큐에서 빠지고, 열어 둔 화면은 예전 실패 대신 기다린다고 알린다
    screens = {STUDENT: "/student", professor.email: "/professor", EVALUATOR: "/review"}
    for email, base in screens.items():
        login(client, email)
        path = f"{base}/evaluations/{failed.id}"
        page = client.get(path).text
        assert "AI가 강의계획서를 대상 과목과 비교하고 있어요" in page and COMPARISON_FAILED not in page, email
        assert asks_itself(client, path) and keeps_waiting(ask(client, path)), email
    page = client.get("/review").text
    assert queue(client) == {} and "다시 분석하고 있는 과목이 1개" in page and "분석에 실패한 과목" not in page

    # 끝났다: 새 결과로 돌아오고, 실패한 분석을 열어 둔 화면도 새 결과로 이어진다
    newest = material_repo.latest_file(seeded, failed.syllabus_id)
    assert newest is not None
    analysis.add_supplement(seeded, failed.syllabus_id, newest.file_key, llm=fake_llm, storage=fake_storage)
    new = latest(seeded, SPARSE)
    assert new.id != failed.id and new.status == "done"
    assert list(queue(client)) == list(queue(client, "?tab=high")) == [new.id] and queue(client, "?tab=failed") == {}
    assert "분석에 실패한 과목" not in client.get("/review").text and reviewer_of(seeded, new).id == professor.id
    # 실패한 과목이 없으면 칩도 없다. 그 칩을 보고 있던 화면에만 (0)으로 남는다
    assert "분석 실패" not in chips(client) and chips(client, "?tab=failed")["분석 실패"] == 0
    for email, base in screens.items():
        login(client, email)
        old_page, new_page = f"{base}/evaluations/{failed.id}", f"{base}/evaluations/{new.id}"
        assert refreshes(ask(client, old_page)) and client.get(old_page).url.path == new_page, email
        assert ASKS not in client.get(new_page).text, email

    # 학생의 이전 분석 기록: 끝난 분석만 남는다. 실패한 분석은 열어도 볼 결과가 없다
    login(client, STUDENT)
    page = client.get(f"/student/evaluations/{new.id}").text
    first = min(e.id for e in evaluation_repo.history_for_syllabus(seeded, failed.syllabus_id))
    assert re.findall(r'href="/student/evaluations/(\d+)"', page[page.index("이전 분석 기록") :]) == [str(first)]
    assert client.get(f"/student/evaluations/{first}").url.path == f"/student/evaluations/{first}"


def test_case_page_tells_why_the_last_try_failed(
    client: TestClient, seeded: Session, fake_llm: FakeLLM, failed: CourseEvaluation
) -> None:
    """AI 비교가 실패한 뒤 다시 올린 자료는 글자도 읽지 못했다. 이전 이유가 아니라 지금 고쳐야 할 이유를 알린다."""
    professor = reviewer_of(seeded, failed)
    login(client, EVALUATOR)
    page = client.get(f"/review/evaluations/{failed.id}").text
    assert COMPARISON_FAILED in page
    assert re.search(r'<details id="supplement"[^>]* open>', page)  # 심사관이 할 수 있는 일은 펼쳐 둔다

    fake_llm.fail_with = UNAVAILABLE
    send(client, failed.syllabus_id, login(client, STUDENT))
    assert latest(seeded, SPARSE).id == failed.id
    for email, base in ((STUDENT, "/student"), (professor.email, "/professor"), (EVALUATOR, "/review")):
        login(client, email)
        page = client.get(f"{base}/evaluations/{failed.id}").text
        assert "보완 자료를 분석하지 못했어요" in page and COMPARISON_FAILED not in page, email
    assert list(queue(client, "?tab=failed")) == [failed.id]
    login(client, STUDENT)
    assert has_form(client.get(f"/student/evaluations/{failed.id}").text, failed.syllabus_id)


def test_course_below_the_grade_minimum_is_left_out(
    client: TestClient, seeded: Session, failed: CourseEvaluation
) -> None:
    seeded.add(
        TranscriptEntry(
            transfer_request_id=failed.transfer_request_id,
            syllabus_id=failed.syllabus_id,
            code="MATH 201",
            title="Linear Algebra",
            grade="D",
            link_confirmed=True,
        )
    )
    seeded.commit()
    login(client, EVALUATOR)
    page = client.get("/review").text
    assert queue(client) == {} and "미처리 0건" in page and "분석에 실패한 과목" not in page
