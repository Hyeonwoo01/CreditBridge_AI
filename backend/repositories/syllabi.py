from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from backend.models import Course, Syllabus, SyllabusChunk

# syllabi.extracted_json 안에 함께 두는 칸: 후보 과목을 고르는 물음마다 AI가 고른 답
# {단계: {"key": 질문의 해시, "picked": [학과 이름이나 과목 코드]}}
CHOICES = "candidate_choices"


def get(session: Session, syllabus_id: int) -> Syllabus | None:
    return session.get(Syllabus, syllabus_id)


def of_request(session: Session, request_id: int) -> list[Syllabus]:
    stmt = (
        select(Syllabus)
        .where(Syllabus.transfer_request_id == request_id, Syllabus.status != "deleted")
        .order_by(Syllabus.created_at, Syllabus.id)
    )
    return list(session.scalars(stmt))


def count_of_request(session: Session, request_id: int) -> int:
    stmt = (
        select(func.count())
        .select_from(Syllabus)
        .where(Syllabus.transfer_request_id == request_id, Syllabus.status != "deleted")
    )
    return int(session.scalar(stmt) or 0)


def add(session: Session, syllabus: Syllabus) -> Syllabus:
    session.add(syllabus)
    session.flush()
    return syllabus


def replace_chunks(session: Session, syllabus_id: int, chunks: list[SyllabusChunk]) -> None:
    session.execute(delete(SyllabusChunk).where(SyllabusChunk.syllabus_id == syllabus_id))
    session.add_all(chunks)
    session.flush()


def chunks_of(session: Session, syllabus_id: int) -> list[SyllabusChunk]:
    stmt = select(SyllabusChunk).where(SyllabusChunk.syllabus_id == syllabus_id).order_by(SyllabusChunk.id)
    return list(session.scalars(stmt))


def reference_concepts(session: Session, course_ids: list[int]) -> dict[int, list[SyllabusChunk]]:
    """대상 과목별 기준 강의계획서의 개념 청크."""
    if not course_ids:
        return {}
    stmt = (
        select(Course.id, SyllabusChunk)
        .join(SyllabusChunk, SyllabusChunk.syllabus_id == Course.reference_syllabus_id)
        .where(Course.id.in_(course_ids))
        .order_by(SyllabusChunk.id)
    )
    out: dict[int, list[SyllabusChunk]] = {cid: [] for cid in course_ids}
    for course_id, chunk in session.execute(stmt):
        out[course_id].append(chunk)
    return out


def in_request_with_hash(session: Session, request_id: int, content_hash: str) -> Syllabus | None:
    stmt = select(Syllabus).where(Syllabus.transfer_request_id == request_id, Syllabus.content_hash == content_hash)
    return session.scalars(stmt).first()


def analyzed_with_hash(session: Session, content_hash: str, exclude_id: int) -> Syllabus | None:
    """같은 원본으로 이미 추출을 마친 강의계획서 (LLM 재호출 없이 결과를 재사용할 출처)."""
    stmt = (
        select(Syllabus)
        .where(
            Syllabus.content_hash == content_hash,
            Syllabus.id != exclude_id,
            Syllabus.status == "ready",
            Syllabus.extracted_json.is_not(None),
        )
        .order_by(Syllabus.id)
        .limit(1)
    )
    return session.scalars(stmt).first()


def saved_choice(session: Session, content_hash: str, step: str, key: str) -> list[str] | None:
    """같은 원본에 같은 질문(key)으로 AI가 이미 고른 답. 물은 적이 없으면 None."""
    choice = Syllabus.extracted_json[CHOICES][step]
    stmt = select(choice["picked"]).where(Syllabus.content_hash == content_hash, choice["key"].astext == key).limit(1)
    return session.scalars(stmt).first()


def latest_reference_uploads(session: Session, institution_id: int) -> dict[str, Syllabus]:
    """과목 코드별 가장 최근에 올린 기준 강의계획서 (학생 문서는 요청에 묶여 있어 제외된다)."""
    stmt = (
        select(Syllabus)
        .where(Syllabus.institution_id == institution_id, Syllabus.transfer_request_id.is_(None))
        .order_by(Syllabus.id)
    )
    return {s.course_code: s for s in session.scalars(stmt)}


def without_page_offsets(session: Session) -> list[Syllabus]:
    """원본 파일은 있는데 페이지 위치표가 없는 문서 (0007 이전 업로드)."""
    return list(
        session.scalars(
            select(Syllabus)
            .where(Syllabus.page_offsets.is_(None), Syllabus.source_file_key.is_not(None), Syllabus.raw_text != "")
            .order_by(Syllabus.id)
        )
    )


def by_ids(session: Session, syllabus_ids: list[int]) -> list[Syllabus]:
    if not syllabus_ids:
        return []
    return list(session.scalars(select(Syllabus).where(Syllabus.id.in_(syllabus_ids))))
