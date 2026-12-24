"""학생 서비스: 편입 요청, 문서 업로드, 성적표 연결, 보완 자료, 심사 제출, 진행 상황 (FR-01, 02, 08, 15, 21)."""

import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from backend.config import get_settings
from backend.db.base import utcnow
from backend.documents import text as doc_text
from backend.documents.storage import ObjectStorage
from backend.errors import CreditBridgeError, NotFoundError, PermissionDeniedError, UploadRejectedError
from backend.i18n import N_
from backend.i18n import gettext as tr
from backend.models import (
    Appeal,
    CourseEvaluation,
    Decision,
    MaterialRequest,
    StudentTranscript,
    SupplementFile,
    Syllabus,
    TranscriptEntry,
    TransferRequest,
    User,
)
from backend.models.enums import (
    DecisionResult,
    PolicyRuleType,
    RequestStatus,
    Role,
    SyllabusStatus,
    TranscriptStatus,
)
from backend.repositories import allocations as allocation_repo
from backend.repositories import appeals as appeal_repo
from backend.repositories import audit as audit_repo
from backend.repositories import catalog as catalog_repo
from backend.repositories import decisions as decision_repo
from backend.repositories import evaluations as evaluation_repo
from backend.repositories import materials as material_repo
from backend.repositories import requests as request_repo
from backend.repositories import syllabi as syllabus_repo
from backend.repositories import transcripts as transcript_repo
from backend.repositories import users as user_repo
from backend.security.permissions import ensure_can_view_evaluation
from backend.services import analysis, audit, evidence_status, materials, notifications, privacy
from backend.services import credits as credit_service
from backend.services import policy as policy_service
from backend.services.case_state import failure_reason, is_analyzing, without_result
from backend.services.versions import SUPPLEMENT_MARK


@dataclass(frozen=True)
class UploadedFile:
    filename: str
    data: bytes


def get_own_request(session: Session, student: User, request_id: int) -> TransferRequest:
    request = request_repo.get(session, request_id)
    if request is None:
        raise NotFoundError(tr("편입 요청을 찾을 수 없어요."))
    if request.student_id != student.id:
        raise PermissionDeniedError(tr("본인의 편입 요청만 볼 수 있어요."))
    return request


def has_transcript(request: TransferRequest) -> bool:
    """요청에 성적표가 있는지: 계정 성적표를 복사했거나, 예전처럼 이 요청에 따로 올렸거나."""
    return bool(request.transcript_copied_at or request.transcript_file_key)


def is_empty_draft(session: Session, request: TransferRequest) -> bool:
    """아직 아무 서류도 올리지 않은 초안 (계정 성적표에서 복사한 과목 목록은 서류로 치지 않는다).
    잘못 눌러 만든 요청은 이 상태로 남는다."""
    return (
        request.status == RequestStatus.DRAFT
        and not request.course_key  # 성적표 과목 요청은 모두 내야 하므로 지우지 않는다
        and not request.transcript_file_key
        and not syllabus_repo.of_request(session, request.id)
    )


def create_request(session: Session, student: User) -> tuple[TransferRequest, bool]:
    """MVP의 학생은 입학이 확정되어 대상 대학에 소속된 학생이다. 편입 대학(소속 대학)·출신 대학·편입 전공은
    학교가 계정을 만들 때 정한 값을 쓰고 학생이 고르지 않는다. 요청에는 그때의 값을 남긴다
    (나중에 계정이 바뀌어도 보존). 빈 초안이 있으면 그 요청을 돌려준다: (요청, 새로 만들었는지)."""
    target = catalog_repo.get_institution(session, student.institution_id) if student.institution_id else None
    if target is None or not target.is_target:
        raise CreditBridgeError(tr("입학이 확정된 대학에 소속된 학생 계정만 편입 요청을 만들 수 있어요."))
    source = student.source_institution
    major = student.department_name
    if source is None or source.is_target or not major:
        raise CreditBridgeError(
            tr("계정에 출신 대학·편입 전공이 아직 없어요. 학사처(기관 관리자)에 등록을 요청해 주세요.")
        )
    transcript = transcript_repo.for_student(session, student.id)
    if transcript is None:
        raise CreditBridgeError(tr(TRANSCRIPT_REQUIRED))
    # 빈 초안이 이미 있으면 새로 만들지 않고 그 요청을 쓴다 (버튼을 잘못 눌러 빈 요청이 쌓이지 않게)
    for existing in request_repo.of_student(session, student.id):
        if is_empty_draft(session, existing):
            return existing, False
    request = request_repo.add(
        session,
        TransferRequest(
            student_id=student.id, source_institution_id=source.id, target_institution_id=target.id, major=major
        ),
    )
    analysis.copy_account_transcript(session, transcript, request)  # 아직 분석 중이면 끝난 뒤 복사된다
    audit.record(session, student, "request.create", "transfer_request", str(request.id), target=target.id, major=major)
    session.commit()
    return request, True


# ---------- 계정 성적표: 처음 들어오면 먼저 올리고, 모든 요청이 함께 쓴다 ----------

TRANSCRIPT_REQUIRED = N_("성적표를 먼저 올려 주세요. 한 번 올리면 모든 편입 요청에 함께 쓰여요.")


def account_transcript(session: Session, student: User) -> StudentTranscript | None:
    return transcript_repo.for_student(session, student.id)


def course_key(code: str | None, title: str | None) -> str:
    """성적표 과목을 알아보는 키: 과목 코드(공백 없이 대문자), 없으면 과목명."""
    normalized = "".join((code or "").split()).upper()
    if normalized:
        return f"code:{normalized}"[:300]
    name = " ".join((title or "").split()).lower()
    return f"title:{name}"[:300] if name else ""


def sync_course_requests(session: Session, student: User, transcript: StudentTranscript | None) -> int:
    """학칙 정책의 인정 최저 성적을 넘긴 성적표 과목마다 편입 요청을 만든다 (학생이 '새 요청'을 누르지 않는다).

    만든 수를 돌려준다. 이미 있는 과목 요청은 다시 만들지 않고,
    아직 제출하지 않았으면 성적표 줄(성적·학점)을 새 값으로 바꾼다.
    새 성적표에서 빠졌거나 최저 성적 미달이 된 과목은 강의계획서를 올리기 전이면 요청을 지운다."""
    if transcript is None or transcript.status != TranscriptStatus.READY:
        return 0
    target = catalog_repo.get_institution(session, student.institution_id) if student.institution_id else None
    source = student.source_institution
    major = student.department_name
    if target is None or not target.is_target or source is None or source.is_target or not major:
        return 0  # 계정에 소속·출신 대학·편입 전공이 생기면 다음에 성적표를 올릴 때 만든다
    # 문서 삭제로 끝난 과목은 성적표를 다시 올리면 새 요청으로 만든다
    existing = {
        r.course_key: r
        for r in request_repo.of_student(session, student.id)
        if r.course_key and r.status != RequestStatus.CLOSED
    }
    seen: set[str] = set()
    created = 0
    policy = policy_service.for_student(session, student, target.id)
    for line in transcript.lines or []:
        key = course_key(line.get("code"), line.get("title"))
        if not key or key in seen or policy.grade_failed(line.get("grade")):
            continue
        seen.add(key)
        request = existing.get(key)
        if request is None:
            request = request_repo.add(
                session,
                TransferRequest(
                    student_id=student.id,
                    source_institution_id=source.id,
                    target_institution_id=target.id,
                    major=major,
                    course_key=key,
                ),
            )
            created += 1
            audit.record(
                session, student, "request.create", "transfer_request", str(request.id), target=target.id, auto=True
            )
        if request.status == RequestStatus.DRAFT:
            _copy_course_line(session, transcript, request, line)
    for key, request in existing.items():
        if (
            key not in seen
            and request.status == RequestStatus.DRAFT
            and not syllabus_repo.of_request(session, request.id)
        ):
            request_repo.delete(session, request)
    return created


def reopen_course(session: Session, closed: TransferRequest) -> TransferRequest | None:
    """문서 삭제로 끝난 과목 요청 자리에 같은 과목의 새 요청을 준비한다 (과목 카드가 목록에서 사라지지 않게).
    계정 성적표에 그 과목이 C 이상으로 있을 때만. 삭제된 이전 요청은 기록으로 남는다."""
    if not closed.course_key:
        return None
    transcript = transcript_repo.for_student(session, closed.student_id)
    if transcript is None or transcript.status != TranscriptStatus.READY:
        return None
    student = user_repo.get_by_id(session, closed.student_id)
    if student is None:
        return None
    policy = policy_service.for_student(session, student, closed.target_institution_id)
    line = next(
        (
            ln
            for ln in transcript.lines or []
            if course_key(ln.get("code"), ln.get("title")) == closed.course_key
            and not policy.grade_failed(ln.get("grade"))
        ),
        None,
    )
    if line is None:
        return None
    fresh = request_repo.add(
        session,
        TransferRequest(
            student_id=closed.student_id,
            source_institution_id=closed.source_institution_id,
            target_institution_id=closed.target_institution_id,
            major=closed.major,
            course_key=closed.course_key,
            counted=closed.counted,
        ),
    )
    _copy_course_line(session, transcript, fresh, line)
    return fresh


def course_order(transcript: StudentTranscript | None) -> dict[str, int]:
    """과목 키 → 성적표에 적힌 순서 (학생 홈에서 과목 카드를 늘 같은 자리에 두기 위해)."""
    order: dict[str, int] = {}
    for index, line in enumerate(transcript.lines or [] if transcript else []):
        order.setdefault(course_key(line.get("code"), line.get("title")), index)
    return order


def _copy_course_line(session: Session, transcript: StudentTranscript, request: TransferRequest, line: dict) -> None:
    """과목 요청의 성적표 줄 하나를 새 성적표 값으로 맞춘다 (강의계획서 연결은 그대로)."""
    entries = request_repo.transcript_entries(session, request.id)
    entry = entries[0] if entries else TranscriptEntry(transfer_request_id=request.id, title="")
    entry.title = str(line.get("title") or "")[:255]
    entry.code = line.get("code") or None
    entry.credits = line.get("credits")
    entry.grade = line.get("grade") or None
    entry.term = line.get("term") or None
    if not entries:
        session.add(entry)
    request.transcript_masked_name = transcript.masked_name
    request.transcript_copied_at = utcnow()
    session.flush()


def needs_transcript(session: Session, student: User) -> bool:
    """학생이 아직 성적표를 올리지 않았는지 (학생 홈·요청 만들기 앞에서 성적표 화면으로 보낸다)."""
    return student.role == Role.STUDENT and transcript_repo.for_student(session, student.id) is None


# 악용 방지: 학생 한 명이 24시간 동안 올릴 수 있는 횟수 (AI 비용과 공용 작업 대기열 보호). 감사 로그로 센다
DAILY_UPLOAD_LIMITS = {"transcript.upload": 10, "syllabus.upload": 60, "syllabus.supplement": 30}


def _check_daily_limit(session: Session, student: User, action: str, adding: int = 1) -> None:
    limit = DAILY_UPLOAD_LIMITS[action]
    used = audit_repo.count_since(session, student.id, action, utcnow() - timedelta(days=1))
    if used + adding > limit:
        raise UploadRejectedError(
            tr("하루에 올릴 수 있는 횟수({limit}건)를 넘었어요. 내일 다시 올려 주세요.", limit=limit)
        )


def upload_account_transcript(
    session: Session, storage: ObjectStorage, student: User, file: UploadedFile
) -> StudentTranscript:
    """계정 성적표를 올리거나 바꾼다. 과목 목록은 작업 큐에서 뽑고(analysis.process_student_transcript),
    끝나면 아직 제출하지 않은 요청에만 복사한다. 제출한 요청은 그때의 목록을 그대로 쓴다."""
    ensure_student(student)
    _check_daily_limit(session, student, "transcript.upload")
    ext = doc_text.validate_upload(file.filename, file.data, get_settings().max_upload_mb)
    transcript = transcript_repo.for_student(session, student.id)
    if transcript is None:
        transcript = transcript_repo.add(session, StudentTranscript(student_id=student.id, uploaded_at=utcnow()))
    elif transcript.file_key:
        storage.delete(transcript.file_key)
    key = storage.new_key("transcripts", file.filename, student.institution_id)
    storage.put(key, file.data, doc_text.CONTENT_TYPES[ext])
    transcript.file_key = key
    transcript.status = TranscriptStatus.PROCESSING
    transcript.error_message = None
    transcript.uploaded_at = utcnow()
    audit.record(session, student, "transcript.upload", "user", str(student.id))
    session.commit()
    return transcript


def delete_empty_request(session: Session, student: User, request_id: int) -> None:
    """학생이 서류를 하나도 올리지 않은 초안을 지운다. 서류가 있거나 심사를 요청한 요청은 지우지 않는다
    (문서 삭제는 개인정보 삭제 요청 절차로)."""
    request = get_own_request(session, student, request_id)
    if not is_empty_draft(session, request):
        raise CreditBridgeError(tr("서류를 올렸거나 심사를 요청한 요청은 지울 수 없어요."))
    request_repo.delete(session, request)
    audit.record(session, student, "request.delete", "transfer_request", str(request_id))
    session.commit()


def supplement_block(
    request: TransferRequest, syllabus: Syllabus, latest: CourseEvaluation | None, *, decided: bool, asked: bool
) -> str | None:
    """학생이 이 과목에 보완 자료를 올릴 수 없는 이유 (화면에서 | t). 올릴 수 있으면 None (FR-08, FR-22).

    제출 전에는 언제든, 제출 뒤에는 자료가 필요할 때만 받는다: 심사관·교수가 요청했거나(asked), 진위를 확인하려고
    공식 자료를 기다리거나, 먼저 올린 자료로 다시 분석하지 못했을 때. 화면의 올리는 칸·버튼과 서버의 검사가 이 규칙을
    함께 써서, 올리라고 안내해 놓고 받지 않는 일이 없게 한다."""
    if syllabus.status == SyllabusStatus.DELETED or is_analyzing(syllabus, latest):
        return N_("분석이 끝난 강의계획서에만 보완 자료를 올릴 수 있어요.")
    if decided:
        return N_("판정이 끝난 과목이에요. 결과에 이의가 있으면 이의 신청을 해 주세요.")
    failed = failure_reason(syllabus, latest) is not None
    needed = asked or failed or syllabus.authenticity in evidence_status.HOLD
    if request.status != RequestStatus.DRAFT and not needed:
        return N_("심사 중인 과목은 학사처나 교수의 보완 자료 요청이 있을 때만 자료를 올릴 수 있어요.")
    return None


def needs_syllabus(syllabus: Syllabus, latest: CourseEvaluation | None) -> bool:
    """강의계획서부터 다시 올려야 하는지: 끝내 분석하지 못해 심사할 결과가 없을 때. 단, 보완 자료를 덧붙인 뒤 AI 비교만
    실패했으면 강의계획서를 바꿀 때 그 자료까지 사라지므로, 보완 자료를 다시 올리게 한다 (supplement_block)."""
    return without_result(syllabus, latest) and SUPPLEMENT_MARK.search(syllabus.raw_text) is None


@dataclass(frozen=True)
class UploadResult:
    created: list[Syllabus]
    duplicates: list[Syllabus]  # 이 요청에 이미 올린 같은 문서 (저장된 분석 결과를 그대로 쓴다)
    # 분석에 실패했던 같은 문서: 다시 올리면 다시 분석한다 (글자 읽기부터 / AI 비교만)
    reprocess: list[Syllabus] = field(default_factory=list)
    reevaluate: list[Syllabus] = field(default_factory=list)


def add_syllabi(
    session: Session, storage: ObjectStorage, student: User, request: TransferRequest, files: list[UploadedFile]
) -> UploadResult:
    """파일을 검증해 객체 스토리지에 저장하고 강의계획서 행을 만든다. 분석 작업 등록은 호출자가 한다."""
    settings = get_settings()
    if request.status == RequestStatus.CLOSED:
        raise CreditBridgeError(tr("문서를 삭제해 종료된 요청이에요. 새 요청을 만들어 주세요."))
    if request.status != RequestStatus.DRAFT:
        raise CreditBridgeError(tr("심사에 제출한 요청에는 과목을 추가할 수 없어요."))
    _check_daily_limit(session, student, "syllabus.upload", len(files))
    replaced: list[Syllabus] = []
    if request.course_key:
        # 성적표 과목 하나로 만든 요청: 그 과목의 강의계획서 한 건만. 끝내 분석하지 못한 파일은 새 파일로 바꾼다
        uploaded = syllabus_repo.of_request(session, request.id)
        replaced = [s for s in uploaded if needs_syllabus(s, evaluation_repo.latest_for_syllabus(session, s.id))]
        fresh = [
            f
            for f in files
            if syllabus_repo.in_request_with_hash(session, request.id, analysis.content_hash(f.data)) is None
        ]
        if len(uploaded) - len(replaced) + len(fresh) > 1:
            raise UploadRejectedError(
                tr("이 과목에는 강의계획서를 한 건만 올려요. 자료가 더 있으면 과목 화면에서 보완 자료로 내 주세요.")
            )
    elif syllabus_repo.count_of_request(session, request.id) + len(files) > settings.max_syllabi_per_request:
        raise UploadRejectedError(
            tr(
                "강의계획서는 요청당 최대 {max_syllabi_per_request}건까지 올릴 수 있어요.",
                max_syllabi_per_request=settings.max_syllabi_per_request,
            )
        )
    validated = [(f, doc_text.validate_upload(f.filename, f.data, settings.max_upload_mb)) for f in files]
    result = UploadResult(created=[], duplicates=[])
    for f, ext in validated:
        digest = analysis.content_hash(f.data)
        existing = syllabus_repo.in_request_with_hash(session, request.id, digest)
        if existing is not None:
            latest = evaluation_repo.latest_for_syllabus(session, existing.id)
            if existing.status == SyllabusStatus.FAILED:
                existing.status, existing.error_message = SyllabusStatus.UPLOADED, None
                result.reprocess.append(existing)
            elif existing.status == SyllabusStatus.READY and latest is not None and latest.status == "failed":
                result.reevaluate.append(existing)
            else:
                result.duplicates.append(existing)
                continue
            audit.record(session, student, "syllabus.retry", "syllabus", str(existing.id), request=request.id)
            continue
        key = storage.new_key("syllabi", f.filename, request.target_institution_id)
        storage.put(key, f.data, doc_text.CONTENT_TYPES[ext])
        syllabus = syllabus_repo.add(
            session,
            Syllabus(
                institution_id=request.source_institution_id,
                transfer_request_id=request.id,
                owner_id=student.id,
                source_file_key=key,
                content_hash=digest,
                original_filename=f.filename[:255],
                course_title=f.filename[:255],
                status=SyllabusStatus.UPLOADED,
            ),
        )
        result.created.append(syllabus)
        audit.record(session, student, "syllabus.upload", "syllabus", str(syllabus.id), request=request.id)
    if request.course_key and result.created:
        # 어느 과목의 강의계획서인지 이미 알므로 성적표 줄을 바로 연결한다
        for entry in request_repo.transcript_entries(session, request.id):
            entry.syllabus_id, entry.link_confirmed = result.created[0].id, True
        for old in replaced:
            privacy.erase_syllabus(session, storage, old)
    session.commit()
    return result


def confirm_link(
    session: Session, student: User, request: TransferRequest, entry_id: int, syllabus_id: int | None
) -> TranscriptEntry:
    entry = request_repo.get_entry(session, entry_id)
    if entry is None or entry.transfer_request_id != request.id:
        raise NotFoundError(tr("성적표 항목을 찾을 수 없어요."))
    if request.status != RequestStatus.DRAFT:
        raise CreditBridgeError(tr("심사에 제출한 요청은 성적표 연결을 바꿀 수 없어요."))
    if syllabus_id:
        syllabus = syllabus_repo.get(session, syllabus_id)
        if syllabus is None or syllabus.transfer_request_id != request.id:
            raise NotFoundError(tr("강의계획서를 찾을 수 없어요."))
        entry.syllabus_id = syllabus.id
    else:
        entry.syllabus_id = None
    entry.link_confirmed = True
    audit.record(session, student, "transcript.link", "transfer_request", str(request.id), entry=entry.id)
    session.commit()
    from backend.services import review  # review → decisions → appeals → student 순환을 피해 여기서 불러온다

    review.release_grade_failed(session, request)
    return entry


def store_supplement(
    session: Session, storage: ObjectStorage, student: User, syllabus: Syllabus, file: UploadedFile
) -> str:
    """보완 자료 파일을 저장한다. 텍스트 추출과 재분석은 작업 큐(syllabus.supplement)가 맡는다 (FR-08, FR-22).
    언제 올릴 수 있는지는 supplement_block 한 곳에서 정한다."""
    if syllabus.owner_id != student.id:
        raise PermissionDeniedError(tr("본인의 강의계획서만 보완할 수 있어요."))
    request = request_repo.get(session, syllabus.transfer_request_id) if syllabus.transfer_request_id else None
    if request is None:
        raise NotFoundError(tr("편입 요청을 찾을 수 없어요."))
    latest = evaluation_repo.latest_for_syllabus(session, syllabus.id)
    block = supplement_block(
        request,
        syllabus,
        latest,
        decided=latest is not None and decision_repo.for_evaluation(session, latest.id) is not None,
        asked=bool(materials.open_for_syllabus(session, syllabus.id)),
    )
    if block is not None:
        raise CreditBridgeError(tr(block))
    _check_daily_limit(session, student, "syllabus.supplement")
    key = _save_supplement(session, storage, syllabus, file)
    audit.record(session, student, "syllabus.supplement", "syllabus", str(syllabus.id))
    session.commit()
    return key


def store_supplement_by_staff(
    session: Session, storage: ObjectStorage, evaluator: User, evaluation_id: int, file: UploadedFile
) -> tuple[Syllabus, str]:
    """심사관이 학생 대신 보완 자료를 올린다 (권한 매트릭스: 문서 업로드는 심사관 소속 기관 전체).

    학생이 메일·종이로 낸 자료를 심사관이 받은 경우. 심사 중(제출 뒤)·판정 전 과목만. 학생에게 알림이 가고, 열린 보완
    요청은 자료를 읽은 뒤 처리됨으로 바뀐다. 재분석은 작업 큐(syllabus.supplement)가 맡는다."""
    if evaluator.role != Role.EVALUATOR:
        raise PermissionDeniedError(tr("심사관 계정만 학생 대신 자료를 올릴 수 있어요."))
    evaluation = evaluation_repo.get(session, evaluation_id)
    if evaluation is None:
        raise NotFoundError(tr("심사 건을 찾을 수 없어요."))
    ensure_can_view_evaluation(session, evaluator, evaluation)
    syllabus = syllabus_repo.get(session, evaluation.syllabus_id)
    request = request_repo.get(session, evaluation.transfer_request_id) if evaluation.transfer_request_id else None
    if syllabus is None or request is None:
        raise NotFoundError(tr("심사 건을 찾을 수 없어요."))
    latest = evaluation_repo.latest_for_syllabus(session, syllabus.id)
    if latest is None or latest.id != evaluation.id:
        raise CreditBridgeError(tr("최신 분석 화면에서 올려 주세요."))
    if decision_repo.for_evaluation(session, evaluation.id) is not None:
        raise CreditBridgeError(tr("판정이 끝난 과목에는 자료를 올릴 수 없어요. 이의 신청으로 다시 심사해요."))
    if syllabus.status == SyllabusStatus.DELETED or is_analyzing(syllabus, latest):
        raise CreditBridgeError(tr("분석이 끝난 강의계획서에만 보완 자료를 올릴 수 있어요."))
    key = _save_supplement(session, storage, syllabus, file)
    notifications.notify(
        session,
        [u for u in [user_repo.get_by_id(session, request.student_id)] if u is not None],
        "material.uploaded_by_staff",
        N_("학사처가 {course} 보완 자료를 대신 올렸어요. 다시 분석한 결과가 나오면 화면에 반영돼요.").format(
            course=(syllabus.course_code or syllabus.course_title or N_("강의계획서")).strip()
        ),
        f"/student/requests/{request.id}",
    )
    audit.record(session, evaluator, "syllabus.supplement", "syllabus", str(syllabus.id), by_staff=True)
    session.commit()
    return syllabus, key


def _tenant_of(session: Session, syllabus: Syllabus) -> int | None:
    """파일을 소유한 대상 대학 (학생 강의계획서는 요청의 대상 대학, 기준 강의계획서는 그 대학)."""
    if syllabus.transfer_request_id:
        request = request_repo.get(session, syllabus.transfer_request_id)
        if request is not None:
            return request.target_institution_id
    return syllabus.institution_id


def _save_supplement(session: Session, storage: ObjectStorage, syllabus: Syllabus, file: UploadedFile) -> str:
    """파일을 저장하고 다시 분석하는 중으로 바꾼다. 원문·내용 해시·보완 요청은 자료를 실제로 읽은 뒤에 바뀐다
    (analysis.add_supplement). 읽지 못하면 모두 그대로 남아 바로 다시 올릴 수 있다."""
    ext = doc_text.validate_upload(file.filename, file.data, get_settings().max_upload_mb)
    key = storage.new_key("supplements", file.filename, _tenant_of(session, syllabus))
    storage.put(key, file.data, doc_text.CONTENT_TYPES[ext])
    asked = materials.open_for_syllabus(session, syllabus.id)
    material_repo.add_file(
        session,
        SupplementFile(syllabus_id=syllabus.id, file_key=key, material_request_id=asked[0].id if asked else None),
    )
    syllabus.status, syllabus.error_message = SyllabusStatus.UPLOADED, None
    return key


def submit_request(session: Session, student: User, request: TransferRequest) -> int:
    """학사처에 심사를 요청한다. 정보가 충분한 과목은 바로 학과 교수에게 배정하고 그 건수를 돌려준다."""
    if request.status != RequestStatus.DRAFT:
        raise CreditBridgeError(tr("이미 제출한 요청이에요."))
    syllabi = syllabus_repo.of_request(session, request.id)
    if not syllabi:
        raise CreditBridgeError(tr("강의계획서를 한 건 이상 올려 주세요."))
    latest = {s.id: evaluation_repo.latest_for_syllabus(session, s.id) for s in syllabi}
    if any(is_analyzing(s, latest[s.id]) for s in syllabi):
        raise CreditBridgeError(tr("분석이 끝난 뒤에 제출할 수 있어요."))
    if all(without_result(s, latest[s.id]) for s in syllabi):
        raise CreditBridgeError(tr("분석한 결과가 없어 심사를 요청할 수 없어요. 파일을 다시 올려 주세요."))
    if not has_transcript(request):
        transcript = transcript_repo.for_student(session, student.id)
        if transcript is not None and transcript.status == TranscriptStatus.PROCESSING:
            raise CreditBridgeError(tr("성적표 분석이 끝난 뒤에 제출할 수 있어요."))
        raise CreditBridgeError(tr(TRANSCRIPT_REQUIRED))
    request.status = RequestStatus.SUBMITTED
    request.submitted_at = utcnow()
    audit.record(session, student, "request.submit", "transfer_request", str(request.id), courses=len(syllabi))
    session.commit()
    from backend.services import review  # review → decisions → appeals → student 순환을 피해 여기서 불러온다

    return review.assign_ready(session, request)


# ---------- 진행 상황 포털 (FR-21) ----------

STAGES = [N_("접수"), N_("AI 분석"), N_("교수 검토"), N_("확정")]


def analyzing_count(session: Session, student: User) -> int:
    """지금 분석하고 있는 이 학생의 강의계획서 수. 학생 홈이 보여 주고, 0이 될 때까지 4초마다 다시 묻는다."""
    return evaluation_repo.analyzing_of_student(session, student.id)


@dataclass(frozen=True)
class CourseRow:
    syllabus: Syllabus
    evaluation: CourseEvaluation | None
    decision: Decision | None
    stage: int  # STAGES 인덱스
    expected_done: datetime | None
    candidate_code: str | None
    candidate_credits: float | None
    transcript_grade: str | None
    appeal: Appeal | None = None
    open_materials: list[MaterialRequest] = field(default_factory=list)
    candidate_title: str | None = None
    candidate_department: str | None = None
    reviewer: User | None = None  # 판정했으면 판정 교수, 아니면 배정된 교수
    failed_grade: bool = False  # 학생의 학칙 정책(인정 최저 성적)으로 본 성적 기준 미달
    conversion: credit_service.Conversion | None = None  # 출신 학점을 대상 대학 단위로 환산한 결과
    # 승인된 배분 원장에서 이 과목에 배정된 학점 (없으면 None). 다른 과목과 합쳐 인정됐으면 그 대상 과목 코드
    allocated: float | None = None
    combined_into: str | None = None
    can_supplement: bool = False  # 지금 보완 자료를 올릴 수 있는지 (supplement_block)

    @property
    def analyzing(self) -> bool:
        return is_analyzing(self.syllabus, self.evaluation)

    @property
    def failure(self) -> str | None:
        """마지막 분석이 실패한 이유 (화면에서 | t). 이전 결과로 이미 판정했으면 학생이 할 일이 없으므로 None."""
        return None if self.decision is not None else failure_reason(self.syllabus, self.evaluation)

    @property
    def without_result(self) -> bool:
        return without_result(self.syllabus, self.evaluation)

    @property
    def needs_syllabus(self) -> bool:
        return needs_syllabus(self.syllabus, self.evaluation)

    @property
    def grade_failed(self) -> bool:
        """성적이 학칙 정책의 인정 최저 성적 미달이라 심사 대상에서 빠진 과목 (판정 전일 때 화면에 '성적 기준 미달')."""
        return self.failed_grade

    @property
    def group(self) -> str:
        """학생 화면 필터: approved(인정 확정) / supplement(보완 필요) / review(심사 중) / other."""
        if self.decision is None and self.combined_into:
            return "approved"  # 다른 과목과 합쳐 인정됨
        if self.decision is None and self.grade_failed:
            return "other"
        if self.decision is not None and not (self.appeal and self.appeal.status in ("submitted", "accepted")):
            return "approved" if self.decision.result in ("direct", "elective") else "other"
        if self.open_materials or (self.evaluation and self.evaluation.recommendation == "insufficient"):
            return "supplement"
        return "review"


def course_rows(session: Session, request: TransferRequest) -> list[CourseRow]:
    sla = timedelta(days=get_settings().review_sla_days)
    syllabi = syllabus_repo.of_request(session, request.id)
    grades = {e.syllabus_id: e.grade for e in request_repo.transcript_entries(session, request.id) if e.syllabus_id}
    evaluations = {s.id: evaluation_repo.latest_for_syllabus(session, s.id) for s in syllabi}
    decisions = decision_repo.for_evaluations(session, [e.id for e in evaluations.values() if e])
    courses = catalog_repo.courses_by_ids(
        session, [e.candidate_course_id for e in evaluations.values() if e and e.candidate_course_id]
    )
    appeals = appeal_repo.latest_for_evaluations(session, [e.id for e in evaluations.values() if e])
    open_materials: dict[int, list[MaterialRequest]] = {}
    for m in materials.waiting(session, [s.id for s in syllabi]):
        open_materials.setdefault(m.syllabus_id, []).append(m)
    converter = credit_service.for_request(session, request)
    owner = user_repo.get_by_id(session, request.student_id)
    policy = policy_service.for_student(session, owner, request.target_institution_id) if owner else None
    failed = {sid for sid, grade in grades.items() if policy is not None and policy.grade_failed(grade)}
    allocated: dict[int, float] = {}
    combined_into: dict[int, str] = {}
    # 과목마다 자기 심사 건의 판정 id (원장 줄이 다른 판정에서 왔으면 '다른 과목과 합쳐 인정')
    own_decision = {
        sid: decisions[ev.id].id for sid, ev in evaluations.items() if ev is not None and ev.id in decisions
    }
    ledger = allocation_repo.active_for_student(session, request.student_id)
    ledger_targets = catalog_repo.courses_by_ids(session, [a.target_course_id for a, _ in ledger if a.target_course_id])
    for a, _ in ledger:
        allocated[a.syllabus_id] = round(allocated.get(a.syllabus_id, 0.0) + a.credits, 2)
        if a.decision_id != own_decision.get(a.syllabus_id):  # 다른 심사 건의 판정이 이 과목 학점을 합쳐 썼다
            course = ledger_targets.get(a.target_course_id) if a.target_course_id else None
            combined_into[a.syllabus_id] = course.code if course else ""
    rows = []
    for s in syllabi:
        ev = evaluations[s.id]
        decision = decisions.get(ev.id) if ev else None
        assigned = evaluation_repo.assigned_at(session, ev.id) if ev else None
        expected: datetime | None
        appeal = appeals.get(ev.id) if ev else None
        if decision and appeal is not None and appeal.status == "accepted":
            stage, expected = 2, (assigned or appeal.created_at) + sla  # 이의 신청 재판정 대기
        elif decision:
            stage, expected = 3, decision.decided_at
        elif s.id in failed:
            stage, expected = 3, None  # 성적 기준 미달: 심사 없이 제외로 끝남
        elif assigned:
            stage, expected = 2, assigned + sla
        elif ev and ev.status == "done":
            stage = 1
            expected = request.submitted_at + sla + timedelta(days=2) if request.submitted_at else None
        else:
            stage, expected = (1 if s.status == SyllabusStatus.READY else 0), None
        course = courses.get(ev.candidate_course_id) if ev and ev.candidate_course_id else None
        assignment = evaluation_repo.active_assignment(session, ev.id) if ev else None
        reviewer_id = decision.decided_by if decision else (assignment.reviewer_id if assignment else None)
        rows.append(
            CourseRow(
                syllabus=s,
                evaluation=ev,
                decision=decision,
                stage=stage,
                expected_done=expected,
                candidate_code=course.code if course else None,
                candidate_credits=course.credits if course else None,
                transcript_grade=grades.get(s.id),
                appeal=appeals.get(ev.id) if ev else None,
                open_materials=open_materials.get(s.id, []),
                candidate_title=course.title if course else None,
                candidate_department=course.department_name if course else None,
                reviewer=user_repo.get_by_id(session, reviewer_id) if reviewer_id else None,
                conversion=converter.convert(s),
                failed_grade=s.id in failed,
                allocated=allocated.get(s.id),
                combined_into=combined_into.get(s.id) if decision is None and s.id in combined_into else None,
                can_supplement=supplement_block(
                    request, s, ev, decided=decision is not None, asked=s.id in open_materials
                )
                is None,
            )
        )
    return rows


# ---------- 사전 시뮬레이션 (FR-15) ----------


@dataclass(frozen=True)
class Simulation:
    """예상치 (대상 대학 학점 단위). 학점 단위·환산 규칙을 모르는 과목은 숫자를 지어내지 않고 빼고 unknown에 센다."""

    credits_low: float
    credits_high: float
    semesters_low: int | None  # 졸업 학점·학기당 이수 학점 정책이 미정이면 None (계산하지 않음)
    semesters_high: int | None
    extra_cost_low: int
    extra_cost_high: int
    source_credits: float
    degree_credits: int | None
    tuition_per_credit: int
    unknown: int = 0  # 환산하지 못해 계산에서 뺀 과목 수
    unknown_reason: str | None = None  # 그중 첫 과목의 이유 (화면에서 | t)
    credits_per_semester: int | None = None


def _semesters(degree_credits: int | None, gained: float, per_semester: int | None) -> int | None:
    if degree_credits is None or not per_semester:
        return None
    return math.ceil(max(degree_credits - gained, 0) / per_semester)


def simulate(
    rows: list[CourseRow],
    degree_credits: int | None,
    tuition_per_credit: int,
    credits_per_semester: int | None,
    ai_estimates: bool = True,
) -> Simulation:
    """예상 인정 학점·남은 학기·미인정 학점의 추가 비용을 범위값으로 계산한다 (예상치).

    - 교수가 인정 학점을 확정했으면 그 값을 그대로 쓴다 (판정 화면·리포트·내보내기와 같은 값).
    - 그 밖에는 승인된 환산 규칙으로 바꾼 출신 학점만 쓴다. 학점이 없거나 환산할 수 없으면 기본값을 쓰지 않고 뺀다.
    - 성적 기준 미달로 심사에서 빠진 과목은 출신 학점 합계에도 넣지 않는다.
    """
    low = high = source_total = 0.0
    unknown = 0
    unknown_reason: str | None = None
    for row in rows:
        ev, decision, conv = row.evaluation, row.decision, row.conversion
        if decision is None and row.grade_failed:
            continue
        accepted = decision is not None and decision.result in (DecisionResult.DIRECT, DecisionResult.ELECTIVE)
        # 확정 인정 학점은 승인된 배분 원장의 합계만 센다 (합쳐 인정한 과목도 원장 기준이라 두 번 세지 않음)
        if row.allocated is not None or (decision is not None and decision.accepted_credits is not None):
            gained = row.allocated or 0.0
            low += gained
            high += gained
            source_total += conv.value if conv is not None and conv.value is not None else gained
            continue
        if conv is None or conv.value is None:
            unknown += 1
            unknown_reason = unknown_reason or (conv.reason if conv else None)
            continue
        source = conv.value
        source_total += source
        if ev is None or ev.status != "done":
            continue
        if decision is None and not ai_estimates:  # AI 추천 범위 제한 중: 확정 전 과목은 추정하지 않는다 (P1-7)
            continue
        credit = min(source, row.candidate_credits) if row.candidate_credits else source
        if decision is not None:  # 0009 이전 판정: 인정 학점이 저장돼 있지 않아 같은 규칙으로 계산
            gained = (credit if decision.result == DecisionResult.DIRECT else source) if accepted else 0.0
            low += gained
            high += gained
        elif ev.recommendation == "direct":
            high += credit
            low += credit if ev.confidence == "high" else 0.0
        elif ev.recommendation == "elective":
            high += source
            low += source if ev.confidence == "high" else 0.0
        elif ev.recommendation == "insufficient":
            high += credit
    return Simulation(
        credits_low=low,
        credits_high=high,
        semesters_low=_semesters(degree_credits, high, credits_per_semester),
        semesters_high=_semesters(degree_credits, low, credits_per_semester),
        extra_cost_low=round(max(source_total - high, 0) * tuition_per_credit),
        extra_cost_high=round(max(source_total - low, 0) * tuition_per_credit),
        source_credits=source_total,
        degree_credits=degree_credits,
        tuition_per_credit=tuition_per_credit,
        unknown=unknown,
        unknown_reason=unknown_reason,
        credits_per_semester=credits_per_semester,
    )


def merged_rows(groups: list[list[CourseRow]]) -> list[CourseRow]:
    """여러 편입 요청의 과목을 합친다 (학생 홈 전체 합계). groups는 최근 요청부터.

    같은 과목(같은 출신 대학의 같은 과목 코드, 코드가 없으면 같은 파일)을 여러 요청에 올렸으면 한 번만 센다:
    판정이 난 행을 쓰고, 없으면 가장 최근 요청의 행을 쓴다.
    """
    chosen: dict[str, CourseRow] = {}
    for rows in groups:
        for row in rows:
            code = "".join(row.syllabus.course_code.split()).upper()
            key = f"{row.syllabus.institution_id}:{code}" if code else f"hash:{row.syllabus.content_hash}"
            kept = chosen.get(key)
            if kept is None or (kept.decision is None and row.decision is not None):
                chosen[key] = row
    return list(chosen.values())


def cap_simulation(sim: Simulation, cap: int | None) -> Simulation:
    """편입 학점 상한(학칙 정책)을 넘는 인정 학점은 졸업 학점에 넣지 않는다. 상한 정책이 미정이면 자르지 않는다."""
    if cap is None:
        return sim
    low, high = min(sim.credits_low, float(cap)), min(sim.credits_high, float(cap))
    return replace(
        sim,
        credits_low=low,
        credits_high=high,
        semesters_low=_semesters(sim.degree_credits, high, sim.credits_per_semester),
        semesters_high=_semesters(sim.degree_credits, low, sim.credits_per_semester),
    )


def plan_values(policy: policy_service.StudentPolicy) -> tuple[int | None, int | None, int | None]:
    """학생 정책에서 (졸업 학점, 학기당 이수 학점, 편입 학점 상한). 미정·충돌이면 None."""
    return (
        policy.get(PolicyRuleType.DEGREE_CREDITS).credits,
        policy.get(PolicyRuleType.SEMESTER_LOAD).credits,
        policy.get(PolicyRuleType.TRANSFER_CAP).credits,
    )


def set_counted(session: Session, student: User, request_id: int, counted: bool) -> TransferRequest:
    """편입 학점 상한을 넘을 때 이 과목(요청)을 졸업 학점에 넣을지 학생이 고른다.
    지도교수와 상의해 전공 필수·핵심 교양처럼 유리한 과목을 먼저 넣는다."""
    request = get_own_request(session, student, request_id)
    if request.status == RequestStatus.CLOSED:
        raise CreditBridgeError(tr("문서를 삭제해 종료된 요청이에요. 새 요청을 만들어 주세요."))
    request.counted = counted
    audit.record(session, student, "request.count", "transfer_request", str(request.id), counted=counted)
    session.commit()
    return request


def ensure_student(user: User) -> None:
    if user.role != Role.STUDENT:
        raise PermissionDeniedError(tr("학생 계정으로 로그인해 주세요."))


# ---------- 대시보드: 할 일과 서류 준비율 ----------


@dataclass(frozen=True)
class Todo:
    kind: str  # missing: 학생이 채워야 할 서류(앰버) / action: 다음 단계(파랑)
    label: str
    href: str
    group: str | None = None  # 학생 홈 할 일에서 한 줄로 묶을 종류 (course_syllabus: 과목 요청의 강의계획서 올리기)


@dataclass(frozen=True)
class Readiness:
    """편입 요청 하나의 서류 준비 상태. 준비율은 제출 전(초안)에만 센다."""

    request: TransferRequest
    done: int
    total: int
    todos: list[Todo]
    analyzing: bool = False  # 서류는 다 찼지만 AI가 아직 분석하는 중 (끝나야 심사를 요청할 수 있다)

    @property
    def percent(self) -> int | None:
        return round(self.done * 100 / self.total) if self.total else None

    @property
    def missing(self) -> int:
        return sum(1 for t in self.todos if t.kind == "missing")


def readiness(session: Session, request: TransferRequest) -> Readiness:
    """할 일: 보완 자료 요청과 다시 올리기, (초안이면) 성적표·강의계획서 누락과 연결 확인, 분석 실패, 심사 요청."""
    base = f"/student/requests/{request.id}"
    draft = request.status == RequestStatus.DRAFT
    syllabi = syllabus_repo.of_request(session, request.id)
    latest = {s.id: evaluation_repo.latest_for_syllabus(session, s.id) for s in syllabi}
    decided = decision_repo.for_evaluations(session, [e.id for e in latest.values() if e])
    asked = {m.syllabus_id for m in materials.waiting(session, [s.id for s in syllabi])}
    todos: list[Todo] = []
    unread: set[int] = set()  # 분석하지 못해 강의계획서부터 다시 올려야 하는 파일. 준비된 서류로 세지 않는다
    for s in syllabi:
        ev = latest[s.id]
        course = (s.course_code or s.course_title or s.original_filename).strip()
        if s.id in asked:
            todos.append(Todo("missing", tr("{course} 보완 자료 제출", course=course), f"/student/syllabi/{s.id}"))
        elif draft and needs_syllabus(s, ev):
            unread.add(s.id)
        elif ev is not None and ev.id not in decided and failure_reason(s, ev) is not None:
            todos.append(
                Todo("missing", tr("{course} 보완 자료 다시 올리기", course=course), f"/student/syllabi/{s.id}")
            )
    done = total = 0
    analyzing = False
    if draft:
        entries = request_repo.transcript_entries(session, request.id)
        total += 1
        if has_transcript(request):
            done += 1
        else:
            todos.append(Todo("missing", tr("성적표 올리기"), "/student/transcript"))
        if entries:
            # 강의계획서 없이 확인한 과목(인정 신청하지 않는 과목)은 준비된 것으로 본다
            unlinked = sum(1 for e in entries if e.syllabus_id is None and not e.link_confirmed)
            unconfirmed = sum(1 for e in entries if e.syllabus_id is not None and not e.link_confirmed)
            total += len(entries)
            done += len(entries) - unlinked - unconfirmed
            done -= sum(1 for e in entries if e.link_confirmed and e.syllabus_id in unread)
            if unlinked and request.course_key:
                course = (entries[0].code or entries[0].title).strip()
                todos.append(
                    Todo(
                        "missing", tr("{course} 강의계획서 올리기", course=course), f"{base}#upload", "course_syllabus"
                    )
                )
            elif unlinked:
                todos.append(Todo("missing", tr("강의계획서 미등록 {unlinked}건", unlinked=unlinked), f"{base}#upload"))
            if unconfirmed:
                todos.append(
                    Todo(
                        "missing",
                        tr("성적표 과목 연결 확인 {unconfirmed}건", unconfirmed=unconfirmed),
                        f"{base}#transcript",
                    )
                )
        else:
            total += 1
            if len(syllabi) > len(unread):
                done += 1
            elif not syllabi:
                todos.append(Todo("missing", tr("강의계획서 올리기"), f"{base}#upload"))
        if unread and request.course_key and entries:
            course = (entries[0].code or entries[0].title).strip()
            todos.append(Todo("missing", tr("{course} 강의계획서 다시 올리기", course=course), f"{base}#upload"))
        elif unread:
            todos.append(
                Todo(
                    "missing",
                    tr("분석하지 못한 강의계획서 {failed}건 다시 올리기", failed=len(unread)),
                    f"{base}#upload",
                )
            )
        if syllabi and not any(t.kind == "missing" for t in todos):
            # AI가 비교하는 동안에는 요청 화면의 버튼도 눌리지 않으므로 할 일에 넣지 않는다
            analyzing = any(is_analyzing(s, latest[s.id]) for s in syllabi)
            if not analyzing:
                todos.append(Todo("action", tr("학사처에 심사 요청하기"), f"{base}#submit"))
    return Readiness(request, done, total, todos, analyzing)
