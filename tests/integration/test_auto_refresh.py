"""기다리는 화면: 성적표 읽기·AI 분석이 끝나면 화면 전체가 스스로 새로고침된다.
화면은 4초마다 다시 묻고(HTMX), 끝났으면 서버가 HX-Refresh로 화면을 새로 부르게 한다.
화면이 묻는 조건과 서버의 답이 어긋나면 새로고침이 끝나지 않으므로, 끝난 뒤의 화면은 더 묻지 않는지도 함께 본다."""

import re

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.errors import LLMError
from backend.models import CourseEvaluation, Notification, StudentTranscript, Syllabus, User
from backend.models.enums import EvaluationStatus, SyllabusStatus
from backend.repositories import evaluations as evaluation_repo
from backend.services import analysis
from backend.services.case_state import is_analyzing
from tests.conftest import demo_pdf, login
from tests.fakes import FakeLLM
from tests.integration.test_pipeline import latest, new_request, upload
from tests.integration.test_workflow import professor_for

ASKS = 'hx-trigger="every 4s"'
SUBMIT_TODO = "학사처에 심사 요청하기"


def ask(client: TestClient, path: str) -> httpx.Response:
    """화면이 4초마다 보내는 요청. 화면과 같은 주소라, 답이 저장되면 뒤로 가기 때 화면 대신 나온다."""
    r = client.get(path, headers={"HX-Request": "true"})
    assert r.headers["cache-control"] == "no-store"
    return r


def asks_itself(client: TestClient, path: str) -> bool:
    return f'hx-get="{path}" {ASKS}' in client.get(path).text


def refreshes(r: httpx.Response) -> bool:
    return r.status_code == 204 and r.headers.get("hx-refresh") == "true"


def keeps_waiting(r: httpx.Response) -> bool:
    return r.status_code in (200, 204) and "hx-refresh" not in r.headers


def can_submit(page: str) -> bool:
    button = re.search(r"<button([^>]*)>학사처에 심사 요청</button>", page)
    assert button
    return "disabled" not in button.group(1)


# ---------- 학생 화면 ----------


def test_request_page_refreshes_itself_when_analysis_ends(client: TestClient, seeded: Session) -> None:
    token = login(client, "jiwon@student.example")
    rid = new_request(client, seeded, token)
    path = f"/student/requests/{rid}"
    upload(client, rid, token, "calculus.txt")
    evaluation = latest(seeded, "calculus.txt", rid)

    evaluation.status = "running"
    seeded.commit()
    page = client.get(path).text
    assert ASKS in page and not can_submit(page)
    courses = ask(client, path)  # 기다리는 동안에는 과목 목록만 바꾼다
    assert keeps_waiting(courses) and "AI 분석 중" in courses.text and ASKS in courses.text
    assert "<html" not in courses.text

    evaluation.status = "done"
    seeded.commit()
    assert refreshes(ask(client, path))
    page = client.get(path).text  # 스스로 새로고침된 화면: 진행 단계와 버튼까지 바뀌고 더는 묻지 않는다
    assert "과목별 개념·근거 구절 추출 완료" in page and can_submit(page) and ASKS not in page


def test_moment_between_reading_and_comparing_is_not_the_end(
    client: TestClient, seeded: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """글자를 다 읽고 AI 비교를 시작하기 직전에는 분석 결과가 아직 없다. 이때 물어도 끝났다고 답하지 않는다."""
    token = login(client, "jiwon@student.example")
    rid = new_request(client, seeded, token)
    path = f"/student/requests/{rid}"
    monkeypatch.setattr(analysis, "evaluate_syllabus", lambda *args, **kwargs: None)
    upload(client, rid, token, "calculus.txt")
    syllabus = seeded.scalars(select(Syllabus).where(Syllabus.transfer_request_id == rid)).one()
    assert syllabus.status == "ready"
    assert seeded.scalars(select(CourseEvaluation).where(CourseEvaluation.syllabus_id == syllabus.id)).first() is None
    courses = ask(client, path)
    assert keeps_waiting(courses) and "AI 분석 중" in courses.text

    syllabus.status = "failed"  # 글자를 읽지 못해 비교까지 가지 않은 과목은 끝난 것이다
    seeded.commit()
    assert refreshes(ask(client, path)) and ASKS not in client.get(path).text


def test_transcript_pages_refresh_themselves_when_courses_are_read(client: TestClient, seeded: Session) -> None:
    login(client, "jiwon@student.example")
    student = seeded.scalars(select(User).where(User.email == "jiwon@student.example")).one()
    transcript = seeded.scalars(select(StudentTranscript).where(StudentTranscript.student_id == student.id)).one()
    pages = ("/student", "/student/transcript")

    transcript.status = "processing"
    seeded.commit()
    for path in pages:
        page = client.get(path).text
        assert f'hx-get="/student/transcript" {ASKS}' in page and "새로고침해 주세요" not in page
    assert keeps_waiting(ask(client, "/student/transcript"))

    for status in ("ready", "failed"):
        transcript.status = status
        seeded.commit()
        assert refreshes(ask(client, "/student/transcript"))
        assert not any(ASKS in client.get(path).text for path in pages)


def test_home_offers_submission_only_after_the_analysis(client: TestClient, seeded: Session) -> None:
    """AI가 비교하는 동안에는 '심사 요청하기'를 할 일로 보여 주지 않고, 끝나면 홈이 스스로 바뀌어 나온다."""
    token = login(client, "jiwon@student.example")
    rid = new_request(client, seeded, token)
    upload(client, rid, token, "calculus.txt")
    evaluation = latest(seeded, "calculus.txt", rid)

    evaluation.status = "running"
    seeded.commit()
    home = client.get("/student").text
    assert SUBMIT_TODO not in home and "제출할 준비가 됐어요" not in home
    assert "AI가 강의계획서 1개를 분석하고 있어요" in home and asks_itself(client, "/student")
    assert keeps_waiting(ask(client, "/student"))

    evaluation.status = "done"
    seeded.commit()
    assert refreshes(ask(client, "/student"))
    home = client.get("/student").text
    assert SUBMIT_TODO in home and "제출할 준비가 됐어요" in home and ASKS not in home


def test_student_course_page_refreshes_itself(client: TestClient, seeded: Session) -> None:
    token = login(client, "jiwon@student.example")
    rid = new_request(client, seeded, token)
    upload(client, rid, token, "calculus.txt")
    evaluation = latest(seeded, "calculus.txt", rid)
    path = f"/student/evaluations/{evaluation.id}"

    evaluation.status = "running"
    seeded.commit()
    assert asks_itself(client, path) and keeps_waiting(ask(client, path))
    evaluation.status = "done"
    seeded.commit()
    assert refreshes(ask(client, path)) and ASKS not in client.get(path).text


# ---------- 심사관·교수 화면: 보완 자료로 다시 분석할 때 ----------


def ask_material(client: TestClient, evaluation: CourseEvaluation, token: str) -> None:
    r = client.post(
        f"/professor/evaluations/{evaluation.id}/materials",
        data={"items": ["주차별 상세 강의 계획"], "note": "", "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def send_material(client: TestClient, evaluation: CourseEvaluation) -> None:
    token = login(client, "jiwon@student.example")
    r = client.post(
        f"/student/syllabi/{evaluation.syllabus_id}/supplement",
        files={"file": ("plan.pdf", demo_pdf("linear_algebra_detailed.txt"), "application/pdf")},
        data={"csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303


def test_staff_screens_follow_a_reanalysis(
    client: TestClient, seeded: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """보완 자료로 다시 분석하는 동안 심사 큐·교수 홈·심사 건 화면이 기다리고, 끝나면 스스로 새 결과로 바뀐다."""
    old, professor, token = professor_for(client, seeded, "linear_algebra_sparse.txt")
    ask_material(client, old, token)
    monkeypatch.setattr(analysis, "process_syllabus", lambda *args, **kwargs: None)  # 아직 글자를 읽는 중인 순간
    send_material(client, old)
    seeded.expire_all()
    syllabus = seeded.get(Syllabus, old.syllabus_id)
    assert syllabus is not None and syllabus.status == "uploaded"
    screens = {"rachel@msu.example": "/review", professor.email: "/professor"}

    # ① 글자를 읽는 중: 이전 결과 위에 알린다. 지금 서버가 받지 않는 처리는 보여 주지 않고 내부 메모만 남길 수 있다
    for email, base in screens.items():
        login(client, email)
        case = f"{base}/evaluations/{old.id}"
        for path in (base, case):
            assert asks_itself(client, path) and keeps_waiting(ask(client, path)), path
        page = client.get(case).text
        assert "보완 자료를 받아 다시 분석하고 있어요" in page and 'data-case-state="analyzing"' in page
        assert set(re.findall(r'<form[^>]*action="[^"]*/evaluations/\d+/([a-z-]+)"', page)) == {"notes"}

    # ② AI가 비교하는 중: 새 결과가 생기고 배정이 옮겨 갔다. 옛 주소로 묻거나 열어도 새 결과 화면으로 이어진다
    new = CourseEvaluation(transfer_request_id=old.transfer_request_id, syllabus_id=syllabus.id, status="running")
    evaluation_repo.add(seeded, new)
    evaluation_repo.carry_assignment(seeded, old.id, new.id)
    syllabus.status = "ready"
    seeded.commit()
    for email, base in screens.items():
        login(client, email)
        old_case, new_case = f"{base}/evaluations/{old.id}", f"{base}/evaluations/{new.id}"
        assert client.get(old_case).url.path == new_case and keeps_waiting(ask(client, old_case))
        for path in (base, new_case):
            assert asks_itself(client, path) and keeps_waiting(ask(client, path)), path
    assert "AI 분석 중" in client.get("/professor").text

    # ③ 끝남: 모두 새로고침되고, 새로고침된 화면은 더 묻지 않는다
    new.status, new.recommendation, new.confidence = "done", "elective", "low"
    seeded.commit()
    for email, base in screens.items():
        login(client, email)
        for path in (base, f"{base}/evaluations/{old.id}", f"{base}/evaluations/{new.id}"):
            assert refreshes(ask(client, path)) and ASKS not in client.get(path).text, path


def test_staff_learn_when_the_reanalysis_failed(client: TestClient, seeded: Session, fake_llm: FakeLLM) -> None:
    """보완 자료를 읽지 못하면 이전 결과가 그대로 남는다. 새 결과로 오해하지 않게 알리고, 판정은 전처럼 할 수 있다."""
    old, professor, token = professor_for(client, seeded, "linear_algebra_sparse.txt")
    ask_material(client, old, token)
    fake_llm.fail_with = LLMError("unavailable")
    send_material(client, old)
    for email, base in (("rachel@msu.example", "/review"), (professor.email, "/professor")):
        login(client, email)
        path = f"{base}/evaluations/{old.id}"
        assert refreshes(ask(client, path)) and refreshes(ask(client, base))
        page = client.get(path).text
        assert "보완 자료로 다시 분석하지 못했어요. 아래는 이전 결과예요." in page and ASKS not in page
    assert 'id="decision"' in page


def test_professor_opens_new_result_from_material_notice(client: TestClient, seeded: Session) -> None:
    """'보완 자료가 도착했어요' 알림은 요청할 때의 심사 건을 가리킨다. 배정이 새 결과로 옮겨 가도 그 결과가 열린다."""
    old, professor, token = professor_for(client, seeded, "linear_algebra_sparse.txt")
    ask_material(client, old, token)
    send_material(client, old)
    seeded.expire_all()
    new = latest(seeded, "linear_algebra_sparse.txt")
    notice = seeded.scalars(
        select(Notification).where(Notification.user_id == professor.id, Notification.kind == "material.fulfilled")
    ).one()
    token = login(client, professor.email)
    opened = client.get(notice.link)
    assert opened.status_code == 200 and opened.url.path == f"/professor/evaluations/{new.id}" != notice.link

    # 자료가 오기 전에 열어 둔 화면에서 판정하면: 저장하지 않고 최신 결과가 있다고 알리며, 적은 메모는 남아 있다
    r = client.post(
        f"/professor/evaluations/{old.id}/decision",
        data={"action": "reject", "reason_codes": ["no_lab"], "reason_memo": "실습이 없어요", "csrf_token": token},
    )
    assert r.status_code == 422 and "다시 분석한 최신 결과가 있어요" in r.text and "실습이 없어요" in r.text

    login(client, "mbrown@msu.example")  # 담당이 아닌 교수는 이전 분석도 새 결과도 볼 수 없다
    assert client.get(notice.link).status_code == 403
    assert client.get(f"/professor/evaluations/{new.id}").status_code == 403


def test_one_and_many_use_the_same_rule(client: TestClient, seeded: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """한 건씩 볼 때의 규칙(is_analyzing)과 여러 건을 세는 SQL이 모든 상태에서 같은 답을 낸다."""
    token = login(client, "jiwon@student.example")
    rid = new_request(client, seeded, token)
    monkeypatch.setattr(analysis, "evaluate_syllabus", lambda *args, **kwargs: None)
    upload(client, rid, token, "calculus.txt")
    syllabus = seeded.scalars(select(Syllabus).where(Syllabus.transfer_request_id == rid)).one()

    def same(evaluation: CourseEvaluation | None) -> bool:
        seeded.flush()
        return evaluation_repo.analyzing_of_student(seeded, syllabus.owner_id) == int(
            is_analyzing(syllabus, evaluation)
        )

    for reading in SyllabusStatus:
        syllabus.status = reading
        assert same(None), reading
    evaluation = evaluation_repo.add(seeded, CourseEvaluation(transfer_request_id=rid, syllabus_id=syllabus.id))
    for reading in SyllabusStatus:
        for comparing in EvaluationStatus:
            syllabus.status, evaluation.status = reading, comparing
            assert same(evaluation), (reading, comparing)
