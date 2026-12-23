"""기다리는 학생 화면: 성적표 읽기·AI 분석이 끝나면 화면 전체가 스스로 새로고침된다.
화면은 4초마다 다시 묻고(HTMX), 끝났으면 서버가 HX-Refresh로 화면을 새로 부르게 한다."""

import re

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.models import CourseEvaluation, StudentTranscript, Syllabus, User
from backend.services import analysis
from tests.conftest import login
from tests.integration.test_pipeline import latest, new_request, upload

ASKS = 'hx-trigger="every 4s"'


def ask(client: TestClient, path: str) -> httpx.Response:
    """화면이 4초마다 보내는 요청. 화면과 같은 주소라, 답이 저장되면 뒤로 가기 때 화면 대신 나온다."""
    r = client.get(path, headers={"HX-Request": "true"})
    assert r.headers["cache-control"] == "no-store"
    return r


def refreshes(r: httpx.Response) -> bool:
    return r.status_code == 204 and r.headers.get("hx-refresh") == "true"


def keeps_waiting(r: httpx.Response) -> bool:
    return r.status_code in (200, 204) and "hx-refresh" not in r.headers


def can_submit(page: str) -> bool:
    button = re.search(r"<button([^>]*)>학사처에 심사 요청</button>", page)
    assert button
    return "disabled" not in button.group(1)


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


def test_course_page_refreshes_itself_for_student_only(client: TestClient, seeded: Session) -> None:
    token = login(client, "jiwon@student.example")
    rid = new_request(client, seeded, token)
    upload(client, rid, token, "calculus.txt")
    client.post(f"/student/requests/{rid}/submit", data={"csrf_token": token})
    evaluation = latest(seeded, "calculus.txt", rid)
    path = f"/student/evaluations/{evaluation.id}"

    evaluation.status = "running"
    seeded.commit()
    assert f'hx-get="{path}" {ASKS}' in client.get(path).text and keeps_waiting(ask(client, path))
    login(client, "rachel@msu.example")
    staff = client.get(
        f"/review/evaluations/{evaluation.id}"
    ).text  # 심사관도 같은 조각을 쓰지만 학생 주소를 묻지 않는다
    assert "비교하고 있어요" in staff and ASKS not in staff

    evaluation.status = "done"
    seeded.commit()
    login(client, "jiwon@student.example")
    assert refreshes(ask(client, path)) and ASKS not in client.get(path).text
