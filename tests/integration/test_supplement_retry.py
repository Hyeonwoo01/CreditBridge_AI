"""보완 자료를 읽지 못하면 학생이 바로 다시 올린다 (FR-08, FR-22).

올린 자료를 실제로 읽었을 때만 보완 요청이 처리됨으로 바뀐다. 읽지 못하면 모두 전 그대로 남아 교직원이 다시 요청할
일이 없다. "다시 올려 주세요"라고 안내한 화면에는 올리는 칸이 있고, 그 칸으로 올린 파일을 서버도 받는다."""

import re
from datetime import timedelta
from typing import Any

import pymupdf
import pytest
from celery.exceptions import OperationalError
from fastapi.testclient import TestClient
from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from backend.db.base import utcnow
from backend.errors import LLMError
from backend.models import (
    BackgroundJob,
    CourseEvaluation,
    MaterialRequest,
    Notification,
    SupplementFile,
    Syllabus,
    TransferRequest,
    User,
)
from backend.schemas.transcription import PageTranscription
from backend.services import analysis, reminders
from backend.services.case_state import is_analyzing
from backend.workers import tasks
from tests.conftest import demo_pdf, login, send_transcript
from tests.fakes import FakeLLM, FakeStorage
from tests.integration.test_auto_refresh import ask_material
from tests.integration.test_course_requests import TRANSCRIPT, course_requests, entry_of
from tests.integration.test_pipeline import latest, new_request, upload
from tests.integration.test_workflow import professor_for, reviewer_of

STUDENT, EVALUATOR, ADMIN = "jiwon@student.example", "rachel@msu.example", "admin@msu.example"
SPARSE, DETAILED = "linear_algebra_sparse.txt", "linear_algebra_detailed.txt"  # MATH 201: 정보 부족 / 직접 인정
FAILED = "보완 자료를 분석하지 못했어요"
RECEIVED = "보완 자료를 받았어요"
UNAVAILABLE = LLMError("unavailable")  # 바로 실패로 끝나는 오류
BUSY = LLMError("Claude API error: RateLimitError")  # 자동으로 다시 시도하는 오류


def send(client: TestClient, syllabus_id: int, token: str, name: str = "plan.pdf", data: bytes | None = None) -> str:
    """학생이 보완 자료를 올린다. 올린 뒤에 보이는 화면을 돌려준다."""
    r = client.post(
        f"/student/syllabi/{syllabus_id}/supplement",
        files={"file": (name, data or demo_pdf(DETAILED), "application/pdf")},
        data={"csrf_token": token},
    )
    assert r.status_code == 200
    return r.text


def has_form(page: str, syllabus_id: int) -> bool:
    return f'action="/student/syllabi/{syllabus_id}/supplement"' in page


def asked_course(client: TestClient, db: Session) -> tuple[CourseEvaluation, User]:
    """심사 중에 담당 교수가 보완 자료를 요청한 과목."""
    ev, professor, token = professor_for(client, db, SPARSE)
    ask_material(client, ev, token)
    return ev, professor


def syllabus_of(db: Session, syllabus_id: int) -> Syllabus:
    db.expire_all()
    syllabus = db.get(Syllabus, syllabus_id)
    assert syllabus is not None
    return syllabus


def request_status(db: Session) -> str:
    db.expire_all()
    return db.scalars(select(MaterialRequest)).one().status


def notices(db: Session, email: str, kind: str) -> list[Notification]:
    db.expire_all()
    user = db.scalars(select(User).where(User.email == email)).one()
    return list(db.scalars(select(Notification).where(Notification.user_id == user.id, Notification.kind == kind)))


def supplement_job(db: Session) -> BackgroundJob:
    db.expire_all()
    stmt = select(BackgroundJob).where(BackgroundJob.job_type == "syllabus.supplement").order_by(BackgroundJob.id)
    job = db.scalars(stmt).first()
    assert job is not None
    return job


def rerun(client: TestClient, job: BackgroundJob) -> None:
    """운영자가 작업 처리 현황에서 '다시 처리'를 누른다."""
    token = login(client, ADMIN)
    r = client.post(f"/admin/jobs/{job.id}/retry", data={"csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303


def added_material(page: str) -> str:
    """'이전 분석과 달라진 점'에서 그 사이 덧붙인 첫 보완 자료의 이름과 글."""
    start = page.index("그 사이 덧붙인 보완 자료")
    return page[start : page.index("</details>", start)]


def fail_comparison(patch: pytest.MonkeyPatch, llm: FakeLLM) -> None:
    """글자는 읽고 정리도 하지만 AI 비교만 실패한다."""
    original = llm.parse

    def parse(prompt: str, output_model: type[BaseModel], **kwargs: Any) -> Any:
        if output_model.__name__ == "EvaluationOutput":
            raise UNAVAILABLE
        return original(prompt, output_model, **kwargs)

    patch.setattr(llm, "parse", parse)


# ---------- 심사 중인 과목 ----------


def test_student_sends_it_again_without_a_new_request(client: TestClient, seeded: Session, fake_llm: FakeLLM) -> None:
    ev, professor = asked_course(client, seeded)
    before = syllabus_of(seeded, ev.syllabus_id)
    original = (before.raw_text, before.content_hash)
    token = login(client, STUDENT)
    fake_llm.fail_with = UNAVAILABLE
    send(client, ev.syllabus_id, token)

    # 읽지 못했다: 원문과 요청은 그대로다. 교수에게 도착했다고 알리지 않고, 올린 학생에게만 알린다
    syllabus = syllabus_of(seeded, ev.syllabus_id)
    assert syllabus.status == "failed" and (syllabus.raw_text, syllabus.content_hash) == original
    assert request_status(seeded) == "open" and latest(seeded, SPARSE).id == ev.id
    assert notices(seeded, professor.email, "material.fulfilled") == []
    [notice] = notices(seeded, STUDENT, "material.failed")
    assert notice.link == f"/student/evaluations/{ev.id}" and "MATH 201" in notice.message

    # 할 일·과목 카드·결과 화면이 모두 올리는 칸으로 이어진다
    assert "MATH 201 보완 자료 제출" in client.get("/student").text
    page = client.get(f"/student/requests/{ev.transfer_request_id}").text
    assert "보완 자료를 요청한 과목이 1개" in page and FAILED in page
    assert f'href="/student/evaluations/{ev.id}#supplement"' in page
    page = client.get(notice.link).text
    assert FAILED in page and "아래는 이전 결과예요." in page and has_form(page, ev.syllabus_id)

    # 바로 다시 올리면 요청이 처리되고, 새 결과가 같은 교수에게 이어진다
    fake_llm.fail_with = None
    assert RECEIVED in send(client, ev.syllabus_id, token)
    new = latest(seeded, SPARSE)
    assert new.id != ev.id and new.recommendation == "direct" and reviewer_of(seeded, new).id == professor.id
    assert request_status(seeded) == "fulfilled"
    assert len(notices(seeded, professor.email, "material.fulfilled")) == 1
    syllabus = syllabus_of(seeded, ev.syllabus_id)
    assert syllabus.raw_text.startswith(original[0]) and syllabus.raw_text.count("[보완 자료: ") == 1
    assert syllabus.content_hash != original[1]
    # 두 파일 모두 이 요청에 답한 자료로 남는다
    assert None not in seeded.scalars(select(SupplementFile.material_request_id)).all()
    assert "MATH 201 보완 자료" not in client.get("/student").text


def test_blank_photo_is_not_counted_as_submitted(
    client: TestClient, seeded: Session, fake_llm: FakeLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    ev, _ = asked_course(client, seeded)
    original = fake_llm.parse

    def nothing_to_read(prompt: str, output_model: type[BaseModel], **kwargs: Any) -> Any:
        result = original(prompt, output_model, **kwargs)
        if output_model is PageTranscription:
            result.output.text = ""
        return result

    monkeypatch.setattr(fake_llm, "parse", nothing_to_read)
    photo = pymupdf.open()
    photo.new_page()
    page = send(client, ev.syllabus_id, login(client, STUDENT), "photo.pdf", photo.tobytes())
    assert "보완 자료에서 글자를 읽지 못했어요. 다시 올려 주세요." in page
    assert syllabus_of(seeded, ev.syllabus_id).status == "failed"
    assert request_status(seeded) == "open" and latest(seeded, SPARSE).id == ev.id


@pytest.mark.parametrize("failing", ["SyllabusExtraction", "EvaluationOutput"])
def test_short_outage_is_retried_quietly(
    client: TestClient, seeded: Session, fake_llm: FakeLLM, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    """AI가 잠깐 안 되면 자동으로 다시 시도한다. 그동안은 '분석 중'이고, 되면 글을 한 번만 덧붙이고 한 번만 알린다."""
    ev, professor = asked_course(client, seeded)
    parse, enqueue = fake_llm.parse, tasks.add_supplement.apply_async
    calls: list[str] = []
    waiting: list[bool] = []

    def busy_twice(prompt: str, output_model: type[BaseModel], **kwargs: Any) -> Any:
        calls.append(output_model.__name__)
        if output_model.__name__ == failing and calls.count(failing) < 3:
            raise BUSY
        return parse(prompt, output_model, **kwargs)

    def retry(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("countdown"):
            waiting.append(is_analyzing(syllabus_of(seeded, ev.syllabus_id), latest(seeded, SPARSE)))
        return enqueue(*args, **kwargs)

    monkeypatch.setattr(fake_llm, "parse", busy_twice)
    monkeypatch.setattr(tasks.add_supplement, "apply_async", retry)
    send(client, ev.syllabus_id, login(client, STUDENT))

    job = supplement_job(seeded)
    assert job.status == "succeeded" and job.attempt_count == 3 and waiting == [True, True]
    assert syllabus_of(seeded, ev.syllabus_id).raw_text.count("[보완 자료: ") == 1
    assert latest(seeded, SPARSE).recommendation == "direct" and request_status(seeded) == "fulfilled"
    assert len(notices(seeded, professor.email, "material.fulfilled")) == 1
    assert notices(seeded, STUDENT, "material.failed") == []


def test_final_failure_is_told_once_and_the_operator_can_rerun_it(
    client: TestClient, seeded: Session, fake_llm: FakeLLM
) -> None:
    ev, _ = asked_course(client, seeded)
    fake_llm.fail_with = BUSY
    send(client, ev.syllabus_id, login(client, STUDENT))
    job = supplement_job(seeded)
    assert job.status == "dead_letter" and job.attempt_count == 3
    assert len(notices(seeded, STUDENT, "material.failed")) == 1 and request_status(seeded) == "open"

    fake_llm.fail_with = None
    rerun(client, job)
    assert latest(seeded, SPARSE).recommendation == "direct" and request_status(seeded) == "fulfilled"


def test_unexpected_errors_do_not_leave_it_analyzing(
    client: TestClient, seeded: Session, fake_llm: FakeLLM, fake_storage: FakeStorage, monkeypatch: pytest.MonkeyPatch
) -> None:
    """파일 저장소나 작업 큐가 끊겨도 '분석 중'에 멈추지 않고 다시 올릴 수 있다."""
    ev, _ = asked_course(client, seeded)
    token = login(client, STUDENT)

    def stopped() -> bool:
        syllabus = syllabus_of(seeded, ev.syllabus_id)
        page = client.get(f"/student/evaluations/{ev.id}").text
        return (syllabus.status, syllabus.error_message) == ("failed", analysis.STOPPED) and has_form(page, syllabus.id)

    def no_storage(key: str) -> bytes:
        raise ConnectionError("storage is down")

    with monkeypatch.context() as patch:
        patch.setattr(fake_storage, "get", no_storage)
        with pytest.raises(ConnectionError):
            send(client, ev.syllabus_id, token)
    assert stopped() and len(notices(seeded, STUDENT, "material.failed")) == 1

    enqueue = tasks.add_supplement.apply_async

    def no_queue(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("countdown"):  # 자동으로 다시 시도하려고 넣는 순간에 끊겼다
            raise OperationalError("queue is down")
        return enqueue(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(tasks.add_supplement, "apply_async", no_queue)
        patch.setattr(fake_llm, "fail_with", BUSY)
        with pytest.raises(OperationalError):
            send(client, ev.syllabus_id, token)
    assert stopped() and len(notices(seeded, STUDENT, "material.failed")) == 2

    assert RECEIVED in send(client, ev.syllabus_id, token)
    assert latest(seeded, SPARSE).recommendation == "direct" and request_status(seeded) == "fulfilled"


def test_when_only_the_comparison_failed(
    client: TestClient, seeded: Session, fake_llm: FakeLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """자료는 읽었지만 AI 비교가 실패했다. 같은 파일을 다시 올리면 글을 또 붙이지 않고 비교만 다시 한다."""
    ev, professor = asked_course(client, seeded)
    token = login(client, STUDENT)
    with monkeypatch.context() as patch:
        fail_comparison(patch, fake_llm)
        send(client, ev.syllabus_id, token)
    failed = latest(seeded, SPARSE)
    assert failed.id != ev.id and failed.status == "failed" and request_status(seeded) == "fulfilled"
    assert "MATH 201 보완 자료 다시 올리기" in client.get("/student").text
    page = client.get(f"/student/evaluations/{failed.id}").text
    assert "AI 분석에 실패했어요" in page and has_form(page, ev.syllabus_id)

    # 교직원 화면: '분석 중'이라고 하지 않고, 이 상태에서 서버가 받지 않는 처리는 보여 주지 않는다
    login(client, professor.email)
    home = client.get("/professor").text
    assert "분석 실패" in home and "분석 중" not in home
    for email, base, forms in (
        (professor.email, "/professor", {"notes"}),
        (EVALUATOR, "/review", {"notes", "supplement"}),
    ):
        login(client, email)
        page = client.get(f"{base}/evaluations/{failed.id}").text
        assert "학생이 바로 다시 올릴 수 있고" in page
        assert set(re.findall(r'<form[^>]*action="[^"]*/evaluations/\d+/([a-z-]+)"', page)) == forms

    assert RECEIVED in send(client, ev.syllabus_id, login(client, STUDENT))
    new = latest(seeded, SPARSE)
    assert new.recommendation == "direct" and reviewer_of(seeded, new).id == professor.id
    assert syllabus_of(seeded, ev.syllabus_id).raw_text.count("[보완 자료: ") == 1


def test_course_submitted_without_a_result_is_not_stuck(
    client: TestClient, seeded: Session, fake_llm: FakeLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """예전에는 AI 비교가 실패한 채로도 심사를 요청할 수 있었다. 그런 과목도 같은 파일을 다시 올리면 다시 비교한다."""
    token = login(client, STUDENT)
    rid = new_request(client, seeded, token)
    with monkeypatch.context() as patch:
        fail_comparison(patch, fake_llm)
        upload(client, rid, token, DETAILED)
    syllabus_id = latest(seeded, DETAILED, rid).syllabus_id
    seeded.execute(
        update(TransferRequest).where(TransferRequest.id == rid).values(status="submitted", submitted_at=utcnow())
    )
    seeded.commit()
    page = client.get(f"/student/requests/{rid}").text
    assert f'href="/student/syllabi/{syllabus_id}#supplement"' in page and 'href="#upload"' not in page
    assert has_form(client.get(f"/student/syllabi/{syllabus_id}").text, syllabus_id)
    assert RECEIVED in send(client, syllabus_id, token)
    assert latest(seeded, DETAILED, rid).recommendation == "direct"
    assert "[보완 자료: " not in syllabus_of(seeded, syllabus_id).raw_text


def test_staff_upload_that_could_not_be_read(client: TestClient, seeded: Session, fake_llm: FakeLLM) -> None:
    """심사관이 메일로 받은 자료를 대신 올렸다 (보완 요청 없음). 읽지 못하면 학생이 직접 올릴 수도 있다."""
    ev, _, _ = professor_for(client, seeded, SPARSE)
    token = login(client, EVALUATOR)
    fake_llm.fail_with = UNAVAILABLE
    r = client.post(
        f"/review/evaluations/{ev.id}/supplement",
        files={"file": ("mail.pdf", demo_pdf(DETAILED), "application/pdf")},
        data={"csrf_token": token},
    )
    assert r.status_code == 200
    [notice] = notices(seeded, EVALUATOR, "material.failed")
    assert notice.link == f"/review/evaluations/{ev.id}" and notices(seeded, STUDENT, "material.failed") == []
    assert "보완 요청을 다시 보내지 않아도 학생이 바로 다시 올릴 수 있어요." in client.get(notice.link).text

    fake_llm.fail_with = None
    token = login(client, STUDENT)
    assert "MATH 201 보완 자료 다시 올리기" in client.get("/student").text
    assert has_form(client.get(f"/student/evaluations/{ev.id}").text, ev.syllabus_id)
    assert RECEIVED in send(client, ev.syllabus_id, token)
    new = latest(seeded, SPARSE)
    assert new.recommendation == "direct"
    # 새 결과가 나왔으면 다시 요청이 있을 때만 받는다. 화면에도 올리는 칸이 없다
    assert not has_form(client.get(f"/student/evaluations/{new.id}").text, ev.syllabus_id)
    assert "보완 자료 요청이 있을 때만" in send(client, ev.syllabus_id, token)


def test_official_papers_are_accepted_while_authenticity_is_checked(client: TestClient, seeded: Session) -> None:
    """진위를 확인하는 동안 공식 자료를 보완 자료로 올려 달라고 안내한다. 요청이 없어도 받고, 확인하던 심사관에게
    알린다."""
    ev, _, _ = professor_for(client, seeded, SPARSE)
    token = login(client, EVALUATOR)
    r = client.post(
        f"/review/evaluations/{ev.id}/evidence-status",
        data={
            "source_kind": "student_uploaded",
            "authenticity": "suspicious",
            "verification_method": "출신 대학 포털과 대조",
            "verification_note": "주차 구성이 달라요",
            "csrf_token": token,
        },
        follow_redirects=False,
    )
    assert r.status_code == 303 and syllabus_of(seeded, ev.syllabus_id).authenticity == "suspicious"

    token = login(client, STUDENT)
    page = client.get(f"/student/evaluations/{ev.id}").text
    assert "공식 자료를 보완 자료로 올려 주시면" in page and has_form(page, ev.syllabus_id)
    assert RECEIVED in send(client, ev.syllabus_id, token)
    assert len(notices(seeded, EVALUATOR, "material.fulfilled")) == 1


# ---------- 판정이 끝났거나 새 자료가 온 뒤 ----------


def test_open_request_ends_with_the_decision(client: TestClient, seeded: Session, fake_llm: FakeLLM) -> None:
    """자료를 읽지 못한 채 이전 결과로 판정하면, 열려 있던 요청은 더 이상 학생의 할 일이 아니다."""
    ev, professor = asked_course(client, seeded)
    fake_llm.fail_with = UNAVAILABLE
    send(client, ev.syllabus_id, login(client, STUDENT))
    fake_llm.fail_with = None
    seeded.execute(update(MaterialRequest).values(created_at=utcnow() - timedelta(days=30)))
    seeded.commit()
    assert professor.institution_id is not None
    assert reminders.plan(seeded, professor.institution_id).materials  # 아직 받지 못했으므로 기한 알림이 이어진다

    token = login(client, professor.email)
    r = client.post(
        f"/professor/evaluations/{ev.id}/decision",
        data={"action": "reject", "reason_codes": ["no_lab"], "acknowledge_conflict": "true", "csrf_token": token},
        follow_redirects=False,
    )
    assert r.status_code == 303
    seeded.expire_all()
    assert not reminders.plan(seeded, professor.institution_id).materials

    token = login(client, STUDENT)
    assert "MATH 201 보완 자료" not in client.get("/student").text
    page = client.get(f"/student/requests/{ev.transfer_request_id}").text
    assert "보완 자료를 요청한 과목이" not in page and FAILED not in page and "불인정" in page
    page = client.get(f"/student/evaluations/{ev.id}").text
    assert "자료 없이 끝남" in page and FAILED not in page and not has_form(page, ev.syllabus_id)
    assert "판정이 끝난 과목이에요" in send(client, ev.syllabus_id, token)

    # 운영자가 실패했던 작업을 뒤늦게 다시 처리해도, 판정한 과목이 다시 심사를 기다리지 않는다
    rerun(client, supplement_job(seeded))
    assert latest(seeded, SPARSE).id == ev.id and syllabus_of(seeded, ev.syllabus_id).status == "ready"


def test_rerunning_an_old_job_does_not_bring_back_an_old_file(
    client: TestClient, seeded: Session, fake_llm: FakeLLM
) -> None:
    ev, _ = asked_course(client, seeded)
    token = login(client, STUDENT)
    fake_llm.fail_with = UNAVAILABLE
    send(client, ev.syllabus_id, token, "first.pdf")
    fake_llm.fail_with = None
    send(client, ev.syllabus_id, token, "second.pdf")
    new = latest(seeded, SPARSE)

    rerun(client, supplement_job(seeded))
    assert latest(seeded, SPARSE).id == new.id
    assert "first.pdf" not in syllabus_of(seeded, ev.syllabus_id).raw_text


def test_version_comparison_lists_only_files_that_were_read(
    client: TestClient, seeded: Session, fake_llm: FakeLLM
) -> None:
    """읽지 못한 파일은 덧붙인 자료로 나오지 않고, 이름이 같은 파일끼리 글이 뒤바뀌지 않는다."""
    ev, professor = asked_course(client, seeded)
    token = login(client, STUDENT)
    fake_llm.fail_with = UNAVAILABLE
    send(client, ev.syllabus_id, token)
    fake_llm.fail_with = None
    send(client, ev.syllabus_id, token)
    second = latest(seeded, SPARSE)
    page = client.get(f"/student/evaluations/{second.id}").text
    assert "보완 자료 1개 덧붙임" in page and "plan.pdf" in added_material(page)

    ask_material(client, second, login(client, professor.email))
    extra = "Week 16: Jordan canonical form project"
    send(client, ev.syllabus_id, login(client, STUDENT), data=demo_pdf(DETAILED, extra))
    third = latest(seeded, SPARSE)
    page = client.get(f"/student/evaluations/{third.id}").text
    assert third.id != second.id and "보완 자료 1개 덧붙임" in page
    assert "Jordan canonical form project" in added_material(page)


# ---------- 심사를 요청하기 전 ----------


def test_draft_supplement_can_be_sent_again(client: TestClient, seeded: Session, fake_llm: FakeLLM) -> None:
    token = login(client, STUDENT)
    rid = new_request(client, seeded, token)
    upload(client, rid, token, SPARSE)
    ev = latest(seeded, SPARSE, rid)
    fake_llm.fail_with = UNAVAILABLE
    send(client, ev.syllabus_id, token)
    page = client.get(f"/student/evaluations/{ev.id}").text
    assert FAILED in page and has_form(page, ev.syllabus_id)
    fake_llm.fail_with = None
    assert RECEIVED in send(client, ev.syllabus_id, token)
    assert latest(seeded, SPARSE, rid).recommendation == "direct"


def test_unreadable_syllabus_is_replaced_by_the_next_file(
    client: TestClient, seeded: Session, fake_llm: FakeLLM, fake_storage: FakeStorage
) -> None:
    """성적표 과목 요청은 강의계획서를 한 건만 받는다. 읽지 못한 파일은 새 파일로 바꿀 수 있다."""
    token = login(client, STUDENT)
    send_transcript(client, token, TRANSCRIPT)
    math = course_requests(seeded)["code:MATH101"]
    base = f"/student/requests/{math.id}"
    form = f'action="{base}/syllabi"'
    fake_llm.fail_with = UNAVAILABLE
    page = upload(client, math.id, token, "calculus.txt")
    unread = seeded.scalars(select(Syllabus).where(Syllabus.transfer_request_id == math.id)).one()
    key = unread.source_file_key
    assert "이 과목의 강의계획서 다시 올리기" in page and form in page and key in fake_storage.objects
    home = client.get("/student").text  # 읽지 못한 파일은 준비된 서류로 세지 않는다
    assert "MATH 101 강의계획서 다시 올리기" in home and "100%" not in home
    # 과목 이름을 누르면 이유와 함께 올리는 칸으로 간다
    r = client.get(f"/student/syllabi/{unread.id}", follow_redirects=False)
    assert r.headers["location"] == f"{base}#upload" and "문서를 분석하지 못했어요" in client.get(base).text
    # 심사할 결과가 없으면 심사를 요청할 수 없다 (버튼도 눌리지 않는다)
    assert re.search(r"<button[^>]* disabled>학사처에 심사 요청", page) and "진행 중" not in page
    r = client.post(f"{base}/submit", data={"csrf_token": token})
    assert "분석한 결과가 없어 심사를 요청할 수 없어요" in r.text
    assert seeded.scalar(select(TransferRequest.status).where(TransferRequest.id == math.id)) == "draft"

    fake_llm.fail_with = None
    page = upload(client, math.id, token, "calculus.txt", extra="Office hours: Monday")
    seeded.expire_all()
    rows = seeded.scalars(select(Syllabus).where(Syllabus.transfer_request_id == math.id).order_by(Syllabus.id)).all()
    assert [s.status for s in rows] == ["deleted", "ready"] and key not in fake_storage.objects
    assert entry_of(seeded, math.id).syllabus_id == rows[1].id and form not in page
    assert latest(seeded, "calculus.txt", math.id).recommendation == "direct"
    assert "이 과목에는 강의계획서를 한 건만 올려요" in upload(client, math.id, token, "data_structures.txt")


def test_draft_keeps_the_supplement_when_only_the_comparison_failed(
    client: TestClient, seeded: Session, fake_llm: FakeLLM, monkeypatch: pytest.MonkeyPatch
) -> None:
    """비교만 실패했을 때: 강의계획서뿐이면 같은 파일을 다시 올리고, 보완 자료를 덧붙인 뒤면 보완 자료를 다시 올린다
    (강의계획서를 바꾸면 덧붙인 자료까지 사라지므로)."""
    token = login(client, STUDENT)
    send_transcript(client, token, TRANSCRIPT)
    math = course_requests(seeded)["code:MATH101"]
    base = f"/student/requests/{math.id}"
    form = f'action="{base}/syllabi"'
    with monkeypatch.context() as patch:
        fail_comparison(patch, fake_llm)
        assert form in upload(client, math.id, token, SPARSE)
    assert "분석하지 못했던 문서를 다시 분석해요" in upload(client, math.id, token, SPARSE)
    syllabus_id = latest(seeded, SPARSE, math.id).syllabus_id

    with monkeypatch.context() as patch:
        fail_comparison(patch, fake_llm)
        page = send(client, syllabus_id, token)
    assert form not in page and f'href="/student/syllabi/{syllabus_id}#supplement"' in page
    assert "이 과목에는 강의계획서를 한 건만 올려요" in upload(client, math.id, token, "calculus.txt")
    r = client.post(f"{base}/submit", data={"csrf_token": token})
    assert "분석한 결과가 없어 심사를 요청할 수 없어요" in r.text
    assert has_form(client.get(f"/student/syllabi/{syllabus_id}").text, syllabus_id)

    assert RECEIVED in send(client, syllabus_id, token)
    assert latest(seeded, SPARSE, math.id).recommendation == "direct"
    assert syllabus_of(seeded, syllabus_id).raw_text.count("[보완 자료: ") == 1
    count = select(func.count()).select_from(Syllabus).where(Syllabus.transfer_request_id == math.id)
    assert seeded.scalar(count) == 1
