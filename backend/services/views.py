"""화면에 필요한 데이터를 모으는 조회 서비스. web 계층은 repositories를 직접 부르지 않고 이 모듈을 쓴다."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy.orm import Session

from backend.config import get_settings
from backend.documents.text import page_at
from backend.errors import NotFoundError, PermissionDeniedError
from backend.i18n import gettext as tr
from backend.models import (
    Appeal,
    AppealFile,
    Assignment,
    AuditLog,
    Course,
    CourseEvaluation,
    CreditAllocation,
    Decision,
    EvaluationNote,
    Institution,
    MaterialRequest,
    PrivacyRequest,
    StudentTranscript,
    Syllabus,
    TranscriptEntry,
    TransferRequest,
    User,
)
from backend.models.enums import EvaluationStatus, RequestStatus, Role, SyllabusStatus
from backend.repositories import allocations as allocation_repo
from backend.repositories import audit as audit_repo
from backend.repositories import catalog as catalog_repo
from backend.repositories import decisions as decision_repo
from backend.repositories import evaluations as evaluation_repo
from backend.repositories import materials as material_repo
from backend.repositories import requests as request_repo
from backend.repositories import syllabi as syllabus_repo
from backend.repositories import users as user_repo
from backend.schemas.extraction import SyllabusExtraction
from backend.schemas.results import CandidateResult, EvaluationResult, EvidenceView
from backend.security.permissions import can_view_evaluation, ensure_can_view_evaluation
from backend.services import accounts as account_service
from backend.services import ai_monitoring, case_state, degree_audit, review_frameworks
from backend.services import appeals as appeal_service
from backend.services import credits as credit_service
from backend.services import decisions as decision_service
from backend.services import evidence_feedback as feedback_service
from backend.services import evidence_status as evidence_service
from backend.services import institution_data as institution_service
from backend.services import jobs as job_service
from backend.services import materials as material_service
from backend.services import notes as note_service
from backend.services import notifications as notification_service
from backend.services import policy as policy_service
from backend.services import privacy as privacy_service
from backend.services import reminders as reminder_service
from backend.services import review as review_service
from backend.services import sis as sis_service
from backend.services import student as student_service
from backend.services import versions as version_service
from backend.services.decisions import HistoryItem, history


@dataclass(frozen=True)
class DecidedCourse:
    code: str
    title: str


def decided_course(session: Session, decision: Decision | None) -> DecidedCourse | None:
    """판정의 대상 과목: 판정 때 남긴 값(0013 이후)이 먼저, 없으면 지금 카탈로그 (리뷰 v3 P0-8 결정 재현)."""
    if decision is None or decision.target_course_id is None:
        return None
    target = (decision.course_snapshot or {}).get("target")
    if target:
        return DecidedCourse(str(target["code"]), str(target["title"]))
    course = catalog_repo.get_course(session, decision.target_course_id)
    return DecidedCourse(course.code, course.title) if course else None


@dataclass
class EvaluationView:
    evaluation: CourseEvaluation
    syllabus: Syllabus
    request: TransferRequest
    result: EvaluationResult | None
    extraction: SyllabusExtraction | None
    candidate: Course | None
    decision: Decision | None = None
    decided_by: User | None = None
    decided_target: DecidedCourse | None = None  # 판정 때 대상 과목 (스냅샷 우선)
    assignment: Assignment | None = None
    reviewer: User | None = None
    history: list[HistoryItem] = field(default_factory=list)
    previous: list[CourseEvaluation] = field(default_factory=list)
    audit: list[AuditLog] = field(default_factory=list)
    target_courses: list[Course] = field(default_factory=list)
    decisions: list[Decision] = field(default_factory=list)  # 원 판정과 이의 신청 재판정, 오래된 순
    appeals: list[Appeal] = field(default_factory=list)
    grade_failed: bool = False  # 성적표 성적이 인정 최저 성적 미달 (심사 대상 아님)
    appeal_files: dict[int, list[AppealFile]] = field(default_factory=dict)  # 이의 신청 id -> 근거 자료
    material_requests: list[MaterialRequest] = field(default_factory=list)
    open_materials: list[MaterialRequest] = field(default_factory=list)  # 그중 학생이 아직 내야 하는 요청
    supplement_block: str | None = None  # 학생이 지금 보완 자료를 올릴 수 없는 이유 (올릴 수 있으면 None)
    suggested_materials: list[str] = field(default_factory=list)
    target_text: str = ""  # 1순위 후보의 기준 강의계획서 원문 (근거 위치 이동, FR-25)
    target_syllabus: Syllabus | None = None  # 1순위 후보의 기준 강의계획서 (원본 PDF 페이지, FR-25)
    notes: list[EvaluationNote] = field(default_factory=list)  # 내부 메모 (교직원만, 오래된 순)
    comparison: version_service.Comparison | None = None  # 바로 앞 분석과 비교 (강의계획서 버전 비교)
    users: dict[int, User] = field(default_factory=dict)  # 판정자·요청자 이름 표시용
    # 담당 교수 화면의 근거 맞음·틀림: (쪽, 시작, 끝, "과목코드|개념") -> 구절 id, 구절 id -> 이 교수가 누른 값
    # 합쳐 인정할 수 있는 같은 학생의 다른 출신 과목 (교수, 판정 전·재판정), 현재 판정이 원장에 남긴 배분
    combinable: list[tuple[Syllabus, credit_service.Conversion]] = field(default_factory=list)
    allocations: list[tuple[CreditAllocation, Syllabus | None]] = field(default_factory=list)
    credit: credit_service.Conversion | None = None  # 교수 판정 화면: 출신 학점의 환산 결과 (인정 학점 안내)
    taken_term: str | None = None  # 성적표에 적힌 실제 수강 학기 (증거 적용 학기 비교)
    span_ids: dict[tuple[str, int, int, str], int] = field(default_factory=dict)
    feedback: dict[int, str] = field(default_factory=dict)
    case_state: str = ""  # 상태 머신의 지금 상태 (case_state.CaseState)
    case_token: str = ""  # 화면을 열 때의 상태 토큰. 저장 폼에 실어 동시 수정을 막는다
    appeal_deadline: appeal_service.Deadline | None = None  # 이의 신청 기한 (학칙 정책, 판정이 있을 때만)
    framework: review_frameworks.Framework | None = None  # 교수 판정 화면: 분야별 심사 체크리스트 (리뷰 v3 P1-1)
    review_hints: dict[str, Any] = field(default_factory=dict)  # 항목 키 → AI 미리 채우기 결과 (ReviewItemResult)
    # 교수 판정 화면: 고를 수 있는 졸업 요건 (학생 프로그램, 리뷰 v3 P1-6). 비어 있으면 선택 칸을 숨긴다
    requirement_program: Any = None
    requirement_options: list[Any] = field(default_factory=list)

    def span_id(self, side: str, evidence: EvidenceView, course_code: str, concept: str) -> int | None:
        return self.span_ids.get((side, evidence.char_start, evidence.char_end, f"{course_code}|{concept}"[:255]))

    @property
    def analyzing(self) -> bool:
        """이 과목을 아직 (다시) 분석하는 중. 화면이 다시 묻는 조건이자 서버의 답이다 (backend/web/polling.py)."""
        return case_state.is_analyzing(self.syllabus, self.evaluation)

    @property
    def actionable(self) -> bool:
        """심사관·교수가 이 분석으로 처리(배정·보완 요청·판정)할 수 있는지. 분석하는 중이거나 실패했으면 서버가 받지
        않으므로(case_state.ALLOWED) 화면도 보여 주지 않는다."""
        return not self.analyzing and self.evaluation.status != EvaluationStatus.FAILED

    @property
    def failure(self) -> str | None:
        """이 분석이 실패한 이유 (화면에서 | t). 실패하지 않았거나 다시 분석하는 중이면 None.
        최신 분석이면 마지막 시도의 이유: 그 뒤 올린 자료를 읽지 못했으면 그렇게 알려야 같은 파일을 또 올리지 않는다."""
        if self.evaluation.status != EvaluationStatus.FAILED:
            return None
        if not self.evaluation.is_latest:
            return self.evaluation.error_message or ""
        return case_state.failure_reason(self.syllabus, self.evaluation)

    @property
    def reanalysis_failed(self) -> bool:
        """보완 자료를 읽지 못해 이전 결과가 그대로 남은 과목. 알리지 않으면 이전 결과를 새 결과로 오해한다."""
        done = self.evaluation.is_latest and self.evaluation.status == EvaluationStatus.DONE
        return done and self.syllabus.status == SyllabusStatus.FAILED and self.decision is None

    @property
    def primary(self) -> CandidateResult | None:
        return self.result.candidates[0] if self.result and self.result.candidates else None

    @property
    def appeal_block(self) -> str | None:
        """이의 신청을 받지 않는 이유 (문서 삭제로 종료, 직접 인정, 이미 처리된 이의 신청).
        받을 수 있거나 판정 전이면 None."""
        if self.decision is None:
            return None
        return appeal_service.block_reason(
            self.decision,
            self.appeals,
            closed=self.request.status == RequestStatus.CLOSED,
            limit=self.appeal_deadline,
        )

    @property
    def open_appeal(self) -> Appeal | None:
        return next((a for a in self.appeals if a.status in ("submitted", "accepted")), None)

    @property
    def awaiting_redecision(self) -> bool:
        return any(a.status == "accepted" for a in self.appeals)

    @property
    def wants_supplement(self) -> bool:
        """학생 화면에 보완 자료 올리는 칸을 보여 줄지. 제출 전에는 언제든 받지만, 직접 인정 추천이라 더 낼 자료가
        없으면 숨긴다."""
        enough = (
            self.request.status == RequestStatus.DRAFT
            and self.evaluation.recommendation == "direct"
            and not self.reanalysis_failed
            and self.syllabus.authenticity not in evidence_service.HOLD
        )
        return self.supplement_block is None and not enough

    @property
    def source_original(self) -> bool:
        """학생 강의계획서 원본 파일을 열 수 있는지 (개인정보 삭제 뒤에는 없음)."""
        return bool(self.syllabus.source_file_key)

    @property
    def target_original(self) -> bool:
        return self.target_syllabus is not None and bool(self.target_syllabus.source_file_key)

    @property
    def source_pdf(self) -> bool:
        return self.syllabus.original_filename.lower().endswith(".pdf")

    @property
    def target_pdf(self) -> bool:
        return self.target_syllabus is not None and self.target_syllabus.original_filename.lower().endswith(".pdf")

    def source_page(self, position: int) -> int | None:
        """학생 원문 위치가 원본 파일의 몇 쪽인지 (FR-25). 보완 자료로 덧붙인 글이나 이전 업로드는 None."""
        return page_at(self.syllabus.page_offsets, position) if self.source_original else None

    def target_page(self, position: int) -> int | None:
        if self.target_syllabus is None or not self.target_original:
            return None
        return page_at(self.target_syllabus.page_offsets, position)

    @property
    def source_marks(self) -> list[tuple[int, int]]:
        if not self.result:
            return []
        return [
            (e.char_start, e.char_end) for c in self.result.candidates for k in c.concepts for e in k.source_evidence
        ]

    @property
    def target_marks(self) -> list[tuple[int, int]]:
        primary = self.primary
        if primary is None:
            return []
        return [(e.char_start, e.char_end) for k in primary.concepts for e in k.target_evidence]


def evaluation_view(session: Session, user: User, evaluation_id: int, *, with_audit: bool = False) -> EvaluationView:
    evaluation = evaluation_repo.get(session, evaluation_id)
    if evaluation is None:
        raise NotFoundError(tr("분석 결과를 찾을 수 없어요."))
    ensure_can_view_evaluation(session, user, evaluation)
    syllabus = syllabus_repo.get(session, evaluation.syllabus_id)
    request = request_repo.get(session, evaluation.transfer_request_id) if evaluation.transfer_request_id else None
    if syllabus is None or request is None:
        raise NotFoundError(tr("분석 결과를 찾을 수 없어요."))
    decision = decision_repo.for_evaluation(session, evaluation.id)
    assignment = evaluation_repo.active_assignment(session, evaluation.id)
    view = EvaluationView(
        evaluation=evaluation,
        syllabus=syllabus,
        request=request,
        result=EvaluationResult.model_validate(evaluation.coverage_json) if evaluation.coverage_json else None,
        extraction=SyllabusExtraction.from_stored(syllabus.extracted_json),
        candidate=catalog_repo.get_course(session, evaluation.candidate_course_id)
        if evaluation.candidate_course_id
        else None,
        decision=decision,
        decided_by=user_repo.get_by_id(session, decision.decided_by) if decision else None,
        decided_target=decided_course(session, decision),
        assignment=assignment,
        reviewer=user_repo.get_by_id(session, assignment.reviewer_id) if assignment else None,
        history=history(session, evaluation),
        previous=[e for e in evaluation_repo.history_for_syllabus(session, syllabus.id) if e.id != evaluation.id],
    )
    if with_audit:
        view.audit = audit_repo.for_target(session, "course_evaluation", str(evaluation.id))
    if user.role == "professor":
        view.target_courses = catalog_repo.courses_of(session, request.target_institution_id)
        view.span_ids = {
            (s.side, s.char_start, s.char_end, s.concept): s.id
            for s in evaluation_repo.spans_of(session, evaluation.id)
        }
        view.feedback = feedback_service.mine(session, user, evaluation.id)
        view.credit = decision_service.credit_conversion(session, evaluation)
        view.framework = review_frameworks.for_department(view.candidate.department_name if view.candidate else None)
        if view.result is not None:  # AI가 학생 강의계획서에서 찾은 위치 (evaluation-v4부터, 판정을 대신하지 않음)
            best = next((c for c in view.result.candidates if c.course_id == evaluation.candidate_course_id), None)
            view.review_hints = {r.key: r for r in best.review_items} if best else {}
    view.decisions = decision_repo.for_evaluation_all(session, evaluation.id)
    view.case_state = case_state.state_of(session, evaluation)
    if decision is not None:
        view.appeal_deadline = appeal_service.deadline(session, request, decision)
    view.case_token = case_state.token(session, evaluation)
    view.grade_failed = syllabus.id in policy_service.grade_failed_syllabus_ids(session, [syllabus.id])
    # 문서 삭제로 종료된 요청: 학생 화면에서는 이의 신청도 함께 지운 것으로 보고 숨긴다 (교직원은 처리 기록으로 봄)
    if not (user.role == Role.STUDENT and request.status == RequestStatus.CLOSED):
        view.appeals = appeal_service.for_evaluation(session, evaluation.id)
    view.appeal_files = appeal_service.files_for(session, [a.id for a in view.appeals])
    view.taken_term = evidence_service.taken_term(session, syllabus)
    if user.role == Role.PROFESSOR and (decision is None or view.awaiting_redecision):
        view.combinable = decision_service.combinable_sources(session, evaluation)
        view.requirement_program, view.requirement_options = degree_audit.requirement_options(
            session, user_repo.get_by_id(session, request.student_id), request.target_institution_id
        )
    if decision is not None:
        rows = allocation_repo.for_decisions(session, [decision.id])
        sources = {s.id: s for s in syllabus_repo.by_ids(session, [a.syllabus_id for a in rows])}
        view.allocations = [(a, sources.get(a.syllabus_id)) for a in rows]
    view.material_requests = material_service.for_syllabi(session, [syllabus.id])
    view.open_materials = material_service.waiting(session, [syllabus.id])
    latest = evaluation if evaluation.is_latest else evaluation_repo.latest_for_syllabus(session, syllabus.id)
    view.supplement_block = student_service.supplement_block(
        request,
        syllabus,
        latest,
        decided=latest is not None and decision_repo.for_evaluation(session, latest.id) is not None,
        asked=bool(view.open_materials),
    )
    suggested = view.result.missing_materials if view.result else []
    view.suggested_materials = list(dict.fromkeys([*suggested, *material_service.STANDARD_ITEMS]))
    if view.candidate is not None and view.candidate.reference_syllabus_id:
        reference = syllabus_repo.get(session, view.candidate.reference_syllabus_id)
        view.target_text = reference.raw_text if reference else ""
        view.target_syllabus = reference
    if user.role in (Role.EVALUATOR, Role.PROFESSOR):
        view.notes = note_service.for_syllabus(session, syllabus.id)
    before = version_service.previous_done(evaluation, view.previous)
    if before is not None and evaluation.status == EvaluationStatus.DONE:
        files = material_repo.files_of(session, [syllabus.id])
        view.comparison = version_service.compare(before, evaluation, syllabus, files, [*view.previous, evaluation])
    user_ids = {d.decided_by for d in view.decisions} | {m.requested_by for m in view.material_requests}
    user_ids |= {a.handled_by for a in view.appeals if a.handled_by}
    user_ids |= {n.author_id for n in view.notes}
    view.users = {uid: u for uid in user_ids if (u := user_repo.get_by_id(session, uid)) is not None}
    return view


def newer_evaluation_id(session: Session, user: User, evaluation_id: int) -> int | None:
    """보완 자료로 다시 분석해 더 새로운 결과가 있으면 그 번호, 없으면 None. 옛 알림이나 열어 둔 화면으로 이전 분석을
    열면 최신 결과로 보내는 데 쓴다. 판정한 분석은 기록이므로 그대로 보여 준다. 학생은 끝난 이전 분석도 '이전 분석
    기록'에서 열어 보므로, 보여 줄 결과가 없는 실패한 분석일 때만 보낸다."""
    evaluation = evaluation_repo.get(session, evaluation_id)
    if evaluation is None or evaluation.is_latest or decision_repo.for_evaluation(session, evaluation.id) is not None:
        return None
    if user.role == Role.STUDENT and evaluation.status != EvaluationStatus.FAILED:
        return None
    latest = evaluation_repo.latest_for_syllabus(session, evaluation.syllabus_id)
    if latest is None or latest.id == evaluation.id or not can_view_evaluation(session, user, latest):
        return None
    return latest.id


def latest_evaluation_id(session: Session, user: User, syllabus_id: int) -> int | None:
    syllabus = syllabus_repo.get(session, syllabus_id)
    if syllabus is None:
        return None
    ev = evaluation_repo.latest_for_syllabus(session, syllabus.id)
    if ev is None:
        return None
    ensure_can_view_evaluation(session, user, ev)
    return ev.id


@dataclass
class RequestView:
    request: TransferRequest
    rows: list[student_service.CourseRow]
    entries: list[TranscriptEntry]
    simulation: student_service.Simulation
    processing: bool
    privacy: PrivacyRequest | None = None
    show: str = "all"  # 과목 목록 필터: all / approved / supplement / review
    empty: bool = False  # 서류를 하나도 올리지 않은 초안 (지울 수 있음)

    @property
    def open_materials(self) -> int:
        return sum(len(r.open_materials) for r in self.rows)

    @property
    def visible_rows(self) -> list[student_service.CourseRow]:
        return self.rows if self.show == "all" else [r for r in self.rows if r.group == self.show]

    @property
    def group_counts(self) -> dict[str, int]:
        counts = {"all": len(self.rows), "approved": 0, "supplement": 0, "review": 0, "other": 0}
        for r in self.rows:
            counts[r.group] += 1
        return counts

    @property
    def decided_count(self) -> int:
        return sum(1 for r in self.rows if r.decision is not None)

    @property
    def last_analyzed(self) -> datetime | None:
        times = [r.evaluation.created_at for r in self.rows if r.evaluation is not None]
        return max(times) if times else None

    @property
    def analysis_done(self) -> bool:
        """분석이 끝나 심사를 요청할 수 있는지 (심사할 결과가 하나는 있어야 한다)."""
        return not self.processing and any(not r.without_result for r in self.rows)

    @property
    def accepts_syllabus(self) -> bool:
        """강의계획서를 올리는 칸을 보여 줄지. 성적표 과목 요청은 한 건만 받으므로, 올린 파일을 끝내 분석하지 못했을
        때만 다시 보여 준다."""
        if self.request.status != RequestStatus.DRAFT:
            return False
        return not self.request.course_key or all(r.needs_syllabus for r in self.rows)


def request_view(
    session: Session, student: User, request_id: int, tuition: int | None, degree: int | None, show: str = "all"
) -> RequestView:
    request = student_service.get_own_request(session, student, request_id)
    rows = student_service.course_rows(session, request)
    target = request.target_institution
    plan_degree, per_semester, _ = student_service.plan_values(policy_service.for_student(session, student, target.id))
    simulation = student_service.simulate(
        rows,
        degree_credits=degree or plan_degree,
        tuition_per_credit=tuition if tuition is not None else (target.tuition_per_credit or 1000),
        credits_per_semester=per_semester,
        ai_estimates=not get_settings().ai_limited,
    )
    return RequestView(
        request,
        rows,
        request_repo.transcript_entries(session, request.id),
        simulation,
        any(r.analyzing for r in rows),
        privacy_service.latest_for_request(session, request),
        show if show in ("all", "approved", "supplement", "review") else "all",
        student_service.is_empty_draft(session, request),
    )


@dataclass(frozen=True)
class RequestSummary:
    """학생 홈 대시보드의 편입 요청 한 건: 예상 인정 학점, 판정 진행, 서류 준비율과 할 일."""

    request: TransferRequest
    simulation: student_service.Simulation
    readiness: student_service.Readiness
    courses: int
    decided: int
    empty: bool = False  # 서류를 하나도 올리지 않은 초안 (지울 수 있음)
    course: TranscriptEntry | None = None  # 성적표 과목 하나로 만든 요청이면 그 과목 줄


@dataclass(frozen=True)
class StudentTotal:
    """학생 홈 맨 위 전체 합계: 같은 편입 대학 요청을 합친 예상 인정 학점·판정 확정 수·남은 학기.
    문서 삭제로 종료된 요청은 넣지 않는다."""

    simulation: student_service.Simulation  # 편입 학점 상한으로 자른 값
    courses: int
    decided: int
    requests: int  # 합친 요청 수
    cap: int | None = None  # 편입 학점 상한 (학칙 정책, 미정이면 None)
    over_cap: bool = False  # 졸업 학점에 넣기로 한 과목의 인정 학점(많이 인정될 때)이 상한을 넘음
    raw_high: float = 0.0  # 상한으로 자르기 전 많이 인정될 때의 학점
    choices: list[RequestSummary] = field(default_factory=list)  # 졸업 학점에 넣을지 고를 수 있는 과목
    left_out: int = 0  # 졸업 학점에서 뺀 과목 수


@dataclass
class StudentHome:
    requests: list[TransferRequest]
    target: Institution | None  # 입학이 확정된 소속 대학
    source: Institution | None  # 계정에 등록된 출신 대학 (관리자가 정함)
    major: str | None  # 계정에 등록된 편입 전공
    summaries: list[RequestSummary] = field(default_factory=list)
    unread_results: int = 0  # 아직 열어 보지 않은 판정 결과 알림
    total: StudentTotal | None = None  # 과목이 하나도 없으면 None
    transcript: StudentTranscript | None = None  # 계정 성적표 (과목 요청을 만드는 근거)
    analyzing: int = 0  # AI가 지금 분석하고 있는 강의계획서 수 (0이 될 때까지 화면이 기다린다)
    degree: degree_audit.Audit | None = None  # 졸업 요건 진행 (리뷰 v3 P1-6, 소속 대학이 있을 때)

    @property
    def todos(self) -> list[tuple[TransferRequest, student_service.Todo]]:
        """할 일 목록. 과목 요청마다 생기는 '강의계획서 올리기'는 한 줄로 묶는다 (과목이 많으면 목록이 길어져서)."""
        out: list[tuple[TransferRequest, student_service.Todo]] = []
        syllabus = [(s.request, t) for s in self.summaries for t in s.readiness.todos if t.group == "course_syllabus"]
        for s in self.summaries:
            out.extend((s.request, t) for t in s.readiness.todos if t.group != "course_syllabus")
        if len(syllabus) == 1:
            out.insert(0, syllabus[0])
        elif syllabus:
            merged = student_service.Todo(
                "missing", tr("강의계획서 올리기 {n}과목", n=len(syllabus)), "/student#requests", "course_syllabus"
            )
            out.insert(0, (syllabus[0][0], merged))
        return out


def student_home(session: Session, student: User) -> StudentHome:
    target = catalog_repo.get_institution(session, student.institution_id) if student.institution_id else None
    if target is not None and not target.is_target:
        target = None
    requests = request_repo.of_student(session, student.id)
    summaries = []
    groups: list[list[student_service.CourseRow]] = []
    pending = 0  # 아직 강의계획서를 올리지 않은 과목 요청
    # 합계는 한 편입 대학 기준 (졸업 학점이 대학마다 달라서): 소속 대학, 없으면 가장 최근 요청의 대학.
    # 문서 삭제로 종료된 요청과 학생이 졸업 학점에서 뺀 과목은 합계에서 뺀다
    total_inst = target or (requests[0].target_institution if requests else None)
    plans: dict[int, tuple[int | None, int | None, int | None]] = {}

    def plan(institution_id: int) -> tuple[int | None, int | None, int | None]:
        if institution_id not in plans:
            plans[institution_id] = student_service.plan_values(
                policy_service.for_student(session, student, institution_id)
            )
        return plans[institution_id]

    for r in requests:
        rows = student_service.course_rows(session, r)
        inst = r.target_institution
        in_total = total_inst is not None and inst.id == total_inst.id and r.status != RequestStatus.CLOSED
        if in_total and r.counted:
            groups.append(rows)
            pending += bool(r.course_key and not rows)
        entries = request_repo.transcript_entries(session, r.id) if r.course_key else []
        summaries.append(
            RequestSummary(
                r,
                student_service.simulate(
                    rows,
                    plan(inst.id)[0],
                    inst.tuition_per_credit or 1000,
                    plan(inst.id)[1],
                    ai_estimates=not get_settings().ai_limited,
                ),
                student_service.readiness(session, r),
                len(rows),
                sum(1 for row in rows if row.decision is not None),
                student_service.is_empty_draft(session, r),
                entries[0] if entries else None,
            )
        )
    # 과목 요청은 심사 단계 순(올릴 것 → 심사 중 → 판정 완료), 같은 단계는 성적표 순서대로
    # (문서를 지워 새로 준비한 과목 요청도 원래 자리에 온다)
    rank = {RequestStatus.DRAFT: 0, RequestStatus.SUBMITTED: 1, RequestStatus.DECIDED: 2, RequestStatus.CLOSED: 3}
    order = student_service.course_order(student_service.account_transcript(session, student))
    summaries.sort(
        key=lambda sm: (
            rank.get(RequestStatus(sm.request.status), 4),
            order.get(sm.request.course_key or "", len(order)),
            sm.request.id,
        )
    )
    total = None
    merged = student_service.merged_rows(groups)
    if total_inst is not None and (merged or pending):
        degree_credits, per_semester, cap = plan(total_inst.id)
        raw = student_service.simulate(
            merged,
            degree_credits,
            total_inst.tuition_per_credit or 1000,
            per_semester,
            ai_estimates=not get_settings().ai_limited,
        )
        choices = [
            sm
            for sm in summaries
            if sm.request.target_institution_id == total_inst.id
            and sm.request.status != RequestStatus.CLOSED
            and (sm.courses or sm.course)
        ]
        total = StudentTotal(
            student_service.cap_simulation(raw, cap),
            len(merged) + pending,
            sum(1 for row in merged if row.decision is not None),
            sum(1 for rows in groups if rows) + pending,
            cap=cap,
            over_cap=cap is not None and raw.credits_high > cap,
            raw_high=raw.credits_high,
            choices=choices,
            left_out=sum(1 for sm in choices if not sm.request.counted),
        )
    return StudentHome(
        requests=requests,
        target=target,
        source=student.source_institution,
        major=student.department_name,
        summaries=summaries,
        unread_results=notification_service.unread_of_kinds(session, student, notification_service.RESULT_KINDS),
        total=total,
        transcript=student_service.account_transcript(session, student),
        analyzing=student_service.analyzing_count(session, student),
        degree=degree_audit.audit_for(session, student, total_inst.id, merged) if total_inst is not None else None,
    )


@dataclass(frozen=True)
class StudentBadges:
    """학생 메뉴 배지. missing: 채워야 할 서류(앰버), results·appeal_results: 새로 도착한 결과(파랑),
    appealable: 이의 신청할 수 있는 과목 수(중립)."""

    missing: int
    results: int
    appeal_results: int
    appealable: int


def student_badges(session: Session, student: User) -> StudentBadges:
    missing = sum(student_service.readiness(session, r).missing for r in request_repo.of_student(session, student.id))
    return StudentBadges(
        missing,
        notification_service.unread_of_kinds(session, student, notification_service.RESULT_KINDS),
        notification_service.unread_of_kinds(session, student, notification_service.APPEAL_RESULT_KINDS),
        len(appeal_service.appealable(session, student)),
    )


def own_syllabus(session: Session, student: User, syllabus_id: int) -> Syllabus:
    syllabus = syllabus_repo.get(session, syllabus_id)
    if syllabus is None or syllabus.owner_id != student.id:
        raise NotFoundError(tr("강의계획서를 찾을 수 없어요."))
    return syllabus


@dataclass
class ProfessorItem:
    evaluation: CourseEvaluation
    syllabus: Syllabus
    candidate: Course | None
    assignment: Assignment
    delegated_from: User | None
    appeal: Appeal | None = None  # 이의 신청 재판정 건

    @property
    def analyzing(self) -> bool:
        return case_state.is_analyzing(self.syllabus, self.evaluation)


def professor_items(session: Session, professor: User) -> list[ProfessorItem]:
    items = []
    for a in evaluation_repo.active_assignments_for(session, professor.id):
        ev = evaluation_repo.get(session, a.course_evaluation_id)
        if ev is None or not ev.is_latest:
            continue
        appeal = appeal_service.accepted_for(session, ev.id)
        if decision_repo.for_evaluation(session, ev.id) is not None and appeal is None:
            continue
        syllabus = syllabus_repo.get(session, ev.syllabus_id)
        if syllabus is None:
            continue
        items.append(
            ProfessorItem(
                evaluation=ev,
                syllabus=syllabus,
                candidate=catalog_repo.get_course(session, ev.candidate_course_id) if ev.candidate_course_id else None,
                assignment=a,
                delegated_from=user_repo.get_by_id(session, a.reassigned_from) if a.reassigned_from else None,
                appeal=appeal,
            )
        )
    return items


# 교수 홈 "최근 판정한 심사"에 보여 주는 건수
RECENT_DECISIONS = 20


@dataclass(frozen=True)
class RecentDecision:
    decision: Decision  # 이 교수의 판정 (그 심사 건에서 이 교수가 내린 가장 최근 판정)
    evaluation: CourseEvaluation
    syllabus: Syllabus
    request: TransferRequest
    target: Course | None  # 인정한 대상 과목 (불인정이면 없음)
    later: Decision | None = None  # 그 뒤 다른 판정(이의 신청 재판정)이 있으면 지금 유효한 판정


@dataclass(frozen=True)
class RecentDecisions:
    items: list[RecentDecision]
    total: int  # 이 교수가 판정한 심사 건 전체 수

    @property
    def more(self) -> int:
        return max(self.total - len(self.items), 0)


def professor_recent(session: Session, professor: User, limit: int = RECENT_DECISIONS) -> RecentDecisions:
    """교수 홈의 최근 판정한 심사: 배정 목록에서 빠진 지난 판정을 다시 열어 보는 길."""
    rows = decision_repo.recent_by(session, professor.id, limit)
    current = decision_repo.for_evaluations(session, [e.id for _, e, _, _ in rows])
    courses = catalog_repo.courses_by_ids(session, [d.target_course_id for d, _, _, _ in rows if d.target_course_id])
    items = []
    for d, e, s, r in rows:
        latest = current.get(e.id)
        items.append(
            RecentDecision(
                decision=d,
                evaluation=e,
                syllabus=s,
                request=r,
                target=courses.get(d.target_course_id) if d.target_course_id else None,
                later=latest if latest is not None and latest.id != d.id else None,
            )
        )
    return RecentDecisions(items, decision_repo.count_decided_by(session, professor.id))


def colleagues(session: Session, professor: User) -> list[User]:
    return [
        p
        for p in user_repo.professors_in(session, professor.institution_id or 0, professor.department_id)
        if p.id != professor.id
    ]


def reminder_preview(session: Session, user: User) -> reminder_service.Plan:
    """운영 통계 화면의 '기한 알림' 카드: 오늘 기한 알림을 받을 대상 (심사관·관리자)."""
    if user.role not in (Role.EVALUATOR, Role.ADMIN) or user.institution_id is None:
        raise PermissionDeniedError(tr("심사관과 기관 관리자만 볼 수 있어요."))
    return reminder_service.plan(session, user.institution_id)


def ai_quality(session: Session, user: User) -> list[ai_monitoring.VersionQuality]:
    """관리자 콘솔 'AI 성능 모니터링' (리뷰 v3 P1-7): 프롬프트·모델 버전별 교수 판정 일치율·잘못된 강한 추천률."""
    if user.role != Role.ADMIN or user.institution_id is None:
        raise PermissionDeniedError(tr("기관 관리자만 볼 수 있어요."))
    return ai_monitoring.quality(session, user.institution_id)


def job_health(session: Session, user: User) -> job_service.Health:
    """관리자 콘솔 '작업 처리 현황' (리뷰 v3 P1-3): 최근 7일 분석 작업 성공률·처리 시간·재시도, 격리·실패 작업."""
    if user.role != Role.ADMIN or user.institution_id is None:
        raise PermissionDeniedError(tr("기관 관리자만 볼 수 있어요."))
    return job_service.health(session, user.institution_id)


def export_rows(session: Session, evaluator: User) -> list[dict[str, Any]]:
    """확정 판정 CSV 내보내기 (FR-24, 모의 SIS 연동)."""
    return sis_service.export_rows(session, evaluator.institution_id or 0)


def request_id_of(session: Session, syllabus: Syllabus) -> int:
    request = request_repo.get(session, syllabus.transfer_request_id) if syllabus.transfer_request_id else None
    if request is None:
        raise NotFoundError(tr("편입 요청을 찾을 수 없어요."))
    return request.id


# ---------- 메뉴 배지 ----------

# (숫자, 톤, 화면 읽기 프로그램용 설명). 톤: todo(앰버, 처리할 일) / new(파랑, 새 결과) / count(중립, 참고 개수)
Badge = tuple[int, str, str]


def nav_badges(session: Session, user: User) -> dict[str, list[Badge]]:
    """역할별 상단 메뉴 숫자 배지 (메뉴 주소 → 배지). 기관 전체 집계가 아니라 그 사람이 처리할 일만 센다."""
    if user.role == Role.STUDENT:
        b = student_badges(session, user)
        return {
            "/student": [
                (b.missing, "todo", tr("채워야 할 서류 {missing}건", missing=b.missing)),
                (b.results, "new", tr("새 판정 결과 {results}건", results=b.results)),
            ],
            "/student/appeals": [
                (b.appealable, "count", tr("이의 신청할 수 있는 과목 {appealable}개", appealable=b.appealable)),
                (b.appeal_results, "new", tr("새 이의 신청 결과 {appeal_results}건", appeal_results=b.appeal_results)),
            ],
        }
    if user.role == Role.EVALUATOR:
        unassigned, failed = review_service.todo_counts(session, user)
        appeals = appeal_service.submitted_count(session, user)
        privacy = privacy_service.pending_count(session, user)
        return {
            "/review": [
                (
                    unassigned + failed,
                    "todo",
                    tr(
                        "처리할 과목 {n}개 (교수 배정이 필요한 과목 {unassigned}개, 분석에 실패한 과목 {failed}개)",
                        n=unassigned + failed,
                        unassigned=unassigned,
                        failed=failed,
                    ),
                )
            ],
            "/review/appeals": [(appeals, "todo", tr("처리할 이의 신청 {appeals}건", appeals=appeals))],
            "/review/privacy": [(privacy, "todo", tr("처리할 삭제 요청 {privacy}건", privacy=privacy))],
        }
    if user.role == Role.PROFESSOR:
        pending = len(professor_items(session, user))
        return {"/professor": [(pending, "todo", tr("판정할 심사 {pending}건", pending=pending))]}
    if user.role == Role.ADMIN and user.institution_id is not None:
        overview = institution_service.overview(session, user)
        setup = overview.missing_reference + len(overview.departments_without_professor)
        privacy = privacy_service.pending_count(session, user)
        unassigned, _ = review_service.todo_counts(session, user)
        accounts = account_service.attention_count(session, user)
        return {
            "/admin/data": [
                (
                    setup,
                    "todo",
                    tr(
                        "준비가 필요한 항목 {n}건 "
                        "(기준 강의계획서 없는 과목 {courses}개, 교수가 없는 학과 {departments}개)",
                        n=setup,
                        courses=overview.missing_reference,
                        departments=len(overview.departments_without_professor),
                    ),
                )
            ],
            "/admin/accounts": [
                (
                    accounts,
                    "todo",
                    tr("확인이 필요한 계정 {accounts}개 (출신 대학·편입 전공이 빈 학생)", accounts=accounts),
                )
            ],
            "/admin/assignments": [
                (unassigned, "todo", tr("교수 배정이 필요한 과목 {unassigned}개", unassigned=unassigned))
            ],
            "/admin/privacy": [(privacy, "todo", tr("승인할 삭제 요청 {privacy}건", privacy=privacy))],
        }
    return {}
