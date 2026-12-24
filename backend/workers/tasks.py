"""오래 걸리는 AI 처리. 작업당 DB 세션 하나."""

import logging
from collections.abc import Callable
from typing import Any

from celery.exceptions import OperationalError, SoftTimeLimitExceeded
from sqlalchemy.orm import Session

from backend.ai.llm_client import get_llm
from backend.db.session import SessionLocal
from backend.documents.storage import get_storage
from backend.errors import LLMError
from backend.models.enums import JobStatus
from backend.services import analysis, auth, institution_data, jobs, materials, notifications, push, reminders
from backend.workers.celery_app import celery_app

logger = logging.getLogger(__name__)


def _deliver(session: Session) -> None:
    """분석 뒤 자동 배정으로 쌓인 교수 알림을 메일·푸시로도 보낸다 (설정이 없으면 아무것도 하지 않는다)."""
    notifications.deliver_pending(session)
    push.deliver_pending(session)


def _tracked(
    task: Any,
    session: Session,
    subject: tuple[str, int],
    job_id: int | None,
    body: Callable[[], object],
    on_stop: Callable[[str], object],
    retry_args: tuple[Any, ...],
    on_retry: Callable[[], object] = lambda: None,
    on_failure: Callable[[], object] = lambda: None,
) -> None:
    """작업 기록(리뷰 v3 P1-3)과 함께 실행한다. 시간 제한(celery_app.TASK_SOFT_LIMIT)이나 예상하지 못한 오류로 멈추면
    on_stop으로 실패를 표시하고(그대로 두면 화면이 '분석 중'에 멈춘다), 일시 오류면 on_retry 뒤 같은 작업 기록으로
    간격을 두고 다시 넣는다. 더는 다시 시도하지 않는 실패면 on_failure를 부른다."""
    job = jobs.start(session, task.name, subject[0], subject[1], job_id, list(retry_args))
    timed_out = False
    try:
        body()
    except SoftTimeLimitExceeded:
        timed_out = True
        on_stop(analysis.TIMED_OUT)
    except Exception as exc:
        jobs.note_error(exc)
        jobs.finish(session, job)
        on_stop(analysis.STOPPED)
        on_failure()
        _deliver(session)
        raise
    delay = jobs.finish(session, job, timed_out=timed_out)
    if delay is not None:
        on_retry()
        try:
            task.apply_async(args=retry_args, kwargs={"job_id": job.id}, countdown=delay)
        except OperationalError:  # 작업 큐(Redis)가 끊겼다. '분석 중'에 멈추지 않게 실패로 돌려놓는다
            on_stop(analysis.STOPPED)
            on_failure()
            raise
    elif job.status != JobStatus.SUCCEEDED:
        on_failure()


@celery_app.task(name="syllabus.process")
def process_syllabus(syllabus_id: int, job_id: int | None = None) -> None:
    with SessionLocal() as session:
        _tracked(
            process_syllabus,
            session,
            ("syllabus", syllabus_id),
            job_id,
            lambda: analysis.process_syllabus(session, syllabus_id, llm=get_llm(), storage=get_storage()),
            lambda message: analysis.mark_stopped(session, syllabus_id, message),
            (syllabus_id,),
            on_retry=lambda: analysis.mark_retrying(session, syllabus_id),
        )
        _deliver(session)


@celery_app.task(name="syllabus.supplement")
def add_supplement(syllabus_id: int, file_key: str, uploaded_by: int | None = None, job_id: int | None = None) -> None:
    with SessionLocal() as session:
        _tracked(
            add_supplement,
            session,
            ("syllabus", syllabus_id),
            job_id,
            lambda: analysis.add_supplement(
                session, syllabus_id, file_key, uploaded_by, llm=get_llm(), storage=get_storage()
            ),
            lambda message: analysis.mark_stopped(session, syllabus_id, message),
            (syllabus_id, file_key, uploaded_by),
            on_retry=lambda: analysis.mark_retrying(session, syllabus_id),
            on_failure=lambda: materials.notify_failed(session, syllabus_id, uploaded_by),
        )
        _deliver(session)


@celery_app.task(name="syllabus.evaluate")
def evaluate_syllabus(syllabus_id: int, job_id: int | None = None) -> None:
    with SessionLocal() as session:
        _tracked(
            evaluate_syllabus,
            session,
            ("syllabus", syllabus_id),
            job_id,
            lambda: analysis.evaluate_syllabus(session, syllabus_id, llm=get_llm()),
            lambda message: analysis.mark_stopped(session, syllabus_id, message),
            (syllabus_id,),
            on_retry=lambda: analysis.mark_retrying(session, syllabus_id),
        )
        _deliver(session)


@celery_app.task(name="transcript.process_student")
def process_student_transcript(student_id: int, job_id: int | None = None) -> None:
    def body() -> None:
        try:
            analysis.process_student_transcript(session, student_id, llm=get_llm(), storage=get_storage())
        except LLMError as exc:  # 성적표 상태는 서비스가 '읽지 못함'으로 남겼다
            jobs.note_error(exc)
            logger.warning(
                "transcript processing failed", extra={"student_id": student_id, "error": type(exc).__name__}
            )

    with SessionLocal() as session:
        _tracked(
            process_student_transcript,
            session,
            ("student", student_id),
            job_id,
            body,
            lambda _: analysis.mark_transcript_stopped(session, student_id),
            (student_id,),
        )


@celery_app.task(name="notifications.deliver")
def deliver_notifications() -> None:
    with SessionLocal() as session:
        notifications.deliver_pending(session)
        push.deliver_pending(session)


@celery_app.task(name="reference.process")
def process_reference(syllabus_id: int, course_id: int, job_id: int | None = None) -> None:
    with SessionLocal() as session:
        _tracked(
            process_reference,
            session,
            ("syllabus", syllabus_id),
            job_id,
            lambda: institution_data.process_reference(
                session, syllabus_id, course_id, llm=get_llm(), storage=get_storage()
            ),
            lambda message: analysis.mark_stopped(session, syllabus_id, message),  # 이전 기준 강의계획서는 그대로 쓴다
            (syllabus_id, course_id),
        )


# 운영자가 다시 처리할 때 작업 이름 → 작업 (P10 작업 처리 현황)
REQUEUEABLE = {
    t.name: t
    for t in (process_syllabus, add_supplement, evaluate_syllabus, process_student_transcript, process_reference)
}


@celery_app.task(name="auth.password_reset_email")
def send_password_reset(user_id: int, kind: str = "reset") -> None:
    # 토큰은 작업 안에서 만든다: 작업 큐(Redis)에는 사용자 id와 메일 종류만 지나간다
    with SessionLocal() as session:
        auth.send_reset_email(session, user_id, kind=kind)


@celery_app.task(name="reminders.daily")
def send_daily_reminders() -> None:
    """매일 한 번 (celery beat, Settings.reminder_hour_utc): 기한 알림을 쌓고 메일 설정이 있으면 바로 보낸다."""
    with SessionLocal() as session:
        sent = reminders.send_daily(session)
        logger.info("daily reminders", extra={"notifications": sent})
        notifications.deliver_pending(session)
        push.deliver_pending(session)
