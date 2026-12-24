from datetime import datetime

from sqlalchemy import ColumnElement, select
from sqlalchemy.orm import Session

from backend.models import CourseEvaluation, Decision, MaterialRequest, SupplementFile, Syllabus, TransferRequest
from backend.models.enums import MaterialRequestStatus, SyllabusStatus


def add(session: Session, request: MaterialRequest) -> MaterialRequest:
    session.add(request)
    session.flush()
    return request


def for_syllabi(session: Session, syllabus_ids: list[int]) -> list[MaterialRequest]:
    if not syllabus_ids:
        return []
    stmt = select(MaterialRequest).where(MaterialRequest.syllabus_id.in_(syllabus_ids)).order_by(MaterialRequest.id)
    return list(session.scalars(stmt))


def open_for_syllabus(session: Session, syllabus_id: int) -> list[MaterialRequest]:
    stmt = (
        select(MaterialRequest)
        .where(MaterialRequest.syllabus_id == syllabus_id, MaterialRequest.status == "open")
        .order_by(MaterialRequest.id)
    )
    return list(session.scalars(stmt))


def _waiting() -> tuple[ColumnElement[bool], ...]:
    """학생이 아직 내야 하는 요청의 조건 (Syllabus와 함께 조회할 때). 요청은 올린 자료를 실제로 읽었을 때 처리됨으로
    바뀌므로, 그 자료를 읽는 동안과 자료 없이 판정이 난 뒤에는 열려 있어도 학생이 할 일이 아니다."""
    decided = (
        select(Decision.id)
        .join(CourseEvaluation, CourseEvaluation.id == Decision.course_evaluation_id)
        .where(CourseEvaluation.syllabus_id == Syllabus.id, CourseEvaluation.is_latest.is_(True))
    )
    return (
        MaterialRequest.status == MaterialRequestStatus.OPEN,
        Syllabus.status.in_((SyllabusStatus.READY, SyllabusStatus.FAILED)),
        ~decided.exists(),
    )


def waiting(session: Session, syllabus_ids: list[int]) -> list[MaterialRequest]:
    """이 과목들에서 학생이 아직 내야 하는 보완 자료 요청."""
    if not syllabus_ids:
        return []
    stmt = (
        select(MaterialRequest)
        .join(Syllabus, Syllabus.id == MaterialRequest.syllabus_id)
        .where(MaterialRequest.syllabus_id.in_(syllabus_ids), *_waiting())
        .order_by(MaterialRequest.id)
    )
    return list(session.scalars(stmt))


def add_file(session: Session, file: SupplementFile) -> None:
    session.add(file)
    session.flush()


def latest_file(session: Session, syllabus_id: int) -> SupplementFile | None:
    """그 과목에 가장 나중에 올린 보완 자료."""
    stmt = (
        select(SupplementFile)
        .where(SupplementFile.syllabus_id == syllabus_id)
        .order_by(SupplementFile.id.desc())
        .limit(1)
    )
    return session.scalars(stmt).first()


def files_of(session: Session, syllabus_ids: list[int]) -> list[SupplementFile]:
    if not syllabus_ids:
        return []
    return list(session.scalars(select(SupplementFile).where(SupplementFile.syllabus_id.in_(syllabus_ids))))


def waiting_since(
    session: Session, target_institution_id: int, before: datetime
) -> list[tuple[MaterialRequest, Syllabus]]:
    """그 대상 대학에서 before보다 먼저 보냈는데 아직 학생이 답하지 않은 보완 자료 요청."""
    stmt = (
        select(MaterialRequest, Syllabus)
        .join(Syllabus, Syllabus.id == MaterialRequest.syllabus_id)
        .join(TransferRequest, TransferRequest.id == Syllabus.transfer_request_id)
        .where(
            TransferRequest.target_institution_id == target_institution_id,
            MaterialRequest.created_at < before,
            *_waiting(),
        )
        .order_by(MaterialRequest.id)
    )
    return [(m, s) for m, s in session.execute(stmt)]
