from datetime import datetime

from sqlalchemy import ColumnElement, and_, func, or_, select, update
from sqlalchemy.orm import Session

from backend.models import (
    Assignment,
    CourseEvaluation,
    Decision,
    EvidenceSpan,
    Syllabus,
    TransferRequest,
)
from backend.models.enums import EvaluationStatus, SyllabusStatus


def get(session: Session, evaluation_id: int) -> CourseEvaluation | None:
    return session.get(CourseEvaluation, evaluation_id)


def running_for_syllabus(session: Session, syllabus_id: int) -> list[CourseEvaluation]:
    stmt = select(CourseEvaluation).where(
        CourseEvaluation.syllabus_id == syllabus_id, CourseEvaluation.status.in_(("queued", "running"))
    )
    return list(session.scalars(stmt))


def latest_for_syllabus(session: Session, syllabus_id: int) -> CourseEvaluation | None:
    stmt = (
        select(CourseEvaluation)
        .where(CourseEvaluation.syllabus_id == syllabus_id)
        .order_by(CourseEvaluation.created_at.desc(), CourseEvaluation.id.desc())
        .limit(1)
    )
    return session.scalars(stmt).first()


def _analyzing_count(session: Session, *where: ColumnElement[bool]) -> int:
    """지금 (다시) 분석하고 있는 강의계획서 수. 한 건씩 볼 때의 규칙(services/case_state.is_analyzing)과 같아야 한다."""
    stmt = (
        select(func.count())
        .select_from(Syllabus)
        .join(TransferRequest, TransferRequest.id == Syllabus.transfer_request_id)
        .outerjoin(
            CourseEvaluation, and_(CourseEvaluation.syllabus_id == Syllabus.id, CourseEvaluation.is_latest.is_(True))
        )
        .where(
            or_(
                Syllabus.status.in_((SyllabusStatus.UPLOADED, SyllabusStatus.PROCESSING)),
                CourseEvaluation.status.in_((EvaluationStatus.QUEUED, EvaluationStatus.RUNNING)),
                and_(CourseEvaluation.id.is_(None), Syllabus.status == SyllabusStatus.READY),
            ),
            *where,
        )
    )
    return session.scalars(stmt).one()


def analyzing_of_student(session: Session, student_id: int) -> int:
    return _analyzing_count(session, TransferRequest.student_id == student_id)


def analyzing_in_review(session: Session, target_institution_id: int) -> int:
    """심사를 요청한 과목 중 보완 자료로 다시 분석하고 있는 수 (분석이 끝날 때까지 심사 큐에서 빠져 있다)."""
    return _analyzing_count(
        session,
        TransferRequest.target_institution_id == target_institution_id,
        TransferRequest.status.in_(("submitted", "decided")),
    )


def latest_done_for_institution(
    session: Session, target_institution_id: int
) -> list[tuple[CourseEvaluation, Syllabus]]:
    """대상 대학의 분석이 끝난 최신 결과와 그 강의계획서, 최근 순 (문서를 지운 것은 빼고)."""
    stmt = (
        select(CourseEvaluation, Syllabus)
        .join(Syllabus, Syllabus.id == CourseEvaluation.syllabus_id)
        .join(TransferRequest, TransferRequest.id == CourseEvaluation.transfer_request_id)
        .where(
            TransferRequest.target_institution_id == target_institution_id,
            CourseEvaluation.is_latest.is_(True),
            CourseEvaluation.status == EvaluationStatus.DONE,
            Syllabus.status == SyllabusStatus.READY,
            Syllabus.raw_text != "",
        )
        .order_by(CourseEvaluation.id.desc())
    )
    return [(e, s) for e, s in session.execute(stmt)]


def history_for_syllabus(session: Session, syllabus_id: int) -> list[CourseEvaluation]:
    stmt = (
        select(CourseEvaluation)
        .where(CourseEvaluation.syllabus_id == syllabus_id)
        .order_by(CourseEvaluation.created_at.desc(), CourseEvaluation.id.desc())
    )
    return list(session.scalars(stmt))


def find_by_input_hash(session: Session, input_hash: str) -> CourseEvaluation | None:
    stmt = (
        select(CourseEvaluation)
        .where(CourseEvaluation.input_hash == input_hash, CourseEvaluation.status == "done")
        .order_by(CourseEvaluation.id.desc())
        .limit(1)
    )
    return session.scalars(stmt).first()


def add(session: Session, evaluation: CourseEvaluation) -> CourseEvaluation:
    session.execute(
        update(CourseEvaluation)
        .where(CourseEvaluation.syllabus_id == evaluation.syllabus_id, CourseEvaluation.is_latest.is_(True))
        .values(is_latest=False)
    )
    evaluation.is_latest = True
    session.add(evaluation)
    session.flush()
    return evaluation


def add_spans(session: Session, spans: list[EvidenceSpan]) -> None:
    session.add_all(spans)
    session.flush()


def spans_of(session: Session, evaluation_id: int) -> list[EvidenceSpan]:
    return list(session.scalars(select(EvidenceSpan).where(EvidenceSpan.course_evaluation_id == evaluation_id)))


def unfiltered_review_queue(
    session: Session, target_institution_id: int
) -> list[tuple[CourseEvaluation, Syllabus, TransferRequest]]:
    """제출된 요청의 최신 분석 중 끝났거나 실패했고 아직 판정되지 않은 것, 접수 순 (성적 기준 미달 과목은 학생마다 다른
    학칙 정책이라 여기서 빼지 않는다 — 화면·배정은 services/policy.undecided·review_queue를 쓴다)."""
    decided = select(Decision.course_evaluation_id)
    stmt = (
        select(CourseEvaluation, Syllabus, TransferRequest)
        .join(Syllabus, Syllabus.id == CourseEvaluation.syllabus_id)
        .join(TransferRequest, TransferRequest.id == CourseEvaluation.transfer_request_id)
        .where(
            TransferRequest.target_institution_id == target_institution_id,
            TransferRequest.status.in_(["submitted", "decided"]),
            CourseEvaluation.is_latest.is_(True),
            CourseEvaluation.status.in_((EvaluationStatus.DONE, EvaluationStatus.FAILED)),
            CourseEvaluation.id.not_in(decided),
        )
        .order_by(TransferRequest.submitted_at, CourseEvaluation.id)
    )
    return [(e, s, r) for e, s, r in session.execute(stmt)]


def active_assignment(session: Session, evaluation_id: int) -> Assignment | None:
    stmt = select(Assignment).where(Assignment.course_evaluation_id == evaluation_id, Assignment.is_active.is_(True))
    return session.scalars(stmt).first()


def active_assignments_for(session: Session, reviewer_id: int) -> list[Assignment]:
    stmt = (
        select(Assignment)
        .where(Assignment.reviewer_id == reviewer_id, Assignment.is_active.is_(True))
        .order_by(Assignment.assigned_at)
    )
    return list(session.scalars(stmt))


def deactivate_assignments_of_request(session: Session, request_id: int) -> list[int]:
    """요청의 진행 중인 교수 배정을 모두 끝낸다 (문서 삭제로 종료). 배정이 끝난 교수 id를 돌려준다."""
    stmt = (
        select(Assignment)
        .join(CourseEvaluation, CourseEvaluation.id == Assignment.course_evaluation_id)
        .where(CourseEvaluation.transfer_request_id == request_id, Assignment.is_active.is_(True))
    )
    reviewers = []
    for assignment in session.scalars(stmt):
        assignment.is_active = False
        reviewers.append(assignment.reviewer_id)
    session.flush()
    return sorted(set(reviewers))


def deactivate_assignment(session: Session, evaluation_id: int) -> int | None:
    """심사 건의 진행 중인 배정을 끝낸다. 배정이 있었으면 그 교수 id."""
    assignment = active_assignment(session, evaluation_id)
    if assignment is None:
        return None
    assignment.is_active = False
    session.flush()
    return assignment.reviewer_id


def add_assignment(session: Session, assignment: Assignment) -> Assignment:
    session.execute(
        update(Assignment)
        .where(Assignment.course_evaluation_id == assignment.course_evaluation_id, Assignment.is_active.is_(True))
        .values(is_active=False)
    )
    session.add(assignment)
    session.flush()
    return assignment


def assigned_at(session: Session, evaluation_id: int) -> datetime | None:
    a = active_assignment(session, evaluation_id)
    return a.assigned_at if a else None


def carry_assignment(session: Session, from_evaluation_id: int, to_evaluation_id: int) -> None:
    """재분석으로 새 결과가 생기면 진행 중인 교수 배정을 새 결과로 옮긴다 (배정 기록은 남는다)."""
    current = active_assignment(session, from_evaluation_id)
    if current is None:
        return
    current.is_active = False
    session.add(
        Assignment(
            course_evaluation_id=to_evaluation_id,
            reviewer_id=current.reviewer_id,
            assigned_by=current.assigned_by,
            reassigned_from=current.reassigned_from,
        )
    )
    session.flush()


def release_assignment(session: Session, assignment: Assignment) -> None:
    """담당 교수를 비운다 (계정 비활성화 때 다른 교수가 없으면). 배정 기록은 남는다."""
    assignment.is_active = False
    session.flush()


def lock(session: Session, evaluation_id: int) -> CourseEvaluation | None:
    """심사 건 행을 잠근다 (SELECT … FOR UPDATE). 같은 건에 대한 동시 판정·배정이 차례로 처리된다."""
    stmt = select(CourseEvaluation).where(CourseEvaluation.id == evaluation_id).with_for_update()
    return session.scalars(stmt).first()
