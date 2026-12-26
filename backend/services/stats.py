"""운영 통계 (FR-27): 처리량, 평균 소요일, AI-교수 판정 불일치율 등 학사처장용 지표.

개인 단위가 아니라 기관 단위 집계만 보여준다.
"""

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from backend.db.base import utcnow
from backend.errors import PermissionDeniedError
from backend.i18n import N_
from backend.i18n import gettext as tr
from backend.models import AuditLog, Decision, User
from backend.models.enums import AppealStatus, Role
from backend.repositories import appeals as appeal_repo
from backend.repositories import audit as audit_repo
from backend.repositories import catalog as catalog_repo
from backend.repositories import decisions as decision_repo
from backend.repositories import privacy as privacy_repo
from backend.repositories import requests as request_repo
from backend.repositories import users as user_repo
from backend.services import policy as policy_service
from backend.services.evidence_feedback import PromptQuality, quality_by_prompt
from backend.services.privacy import is_overdue


@dataclass
class Stats:
    requests_submitted: int = 0
    requests_decided: int = 0
    courses_decided: int = 0
    avg_days_to_decision: float | None = None
    disagreement_rate: float | None = None  # AI 추천(정보 부족 제외)과 교수 판정이 다른 비율
    disagreement_base: int = 0
    actions: dict[str, int] = field(default_factory=dict)  # 승인·수정·반려
    results: dict[str, int] = field(default_factory=dict)  # 직접·선택·불인정
    appeals_total: int = 0
    appeals_open: int = 0
    appeals_dismissed: int = 0
    appeals_changed: int = 0  # 재판정으로 결과가 바뀐 건
    conflict_acknowledged: int = 0
    privacy_open: int = 0
    privacy_overdue: int = 0
    monthly: list[tuple[str, int]] = field(default_factory=list)  # 최근 6개월 판정 건수
    queue_waiting: int = 0  # 판정을 기다리는 과목
    departments: list["DepartmentStat"] = field(default_factory=list)
    transcripts_masked: int = 0  # 이름·학번을 가리고 분석한 성적표
    privacy_completed: int = 0
    privacy_on_time: int = 0
    sis_token: bool = False
    ai_quality: list[PromptQuality] = field(default_factory=list)  # 프롬프트 버전별 AI 근거 품질

    @property
    def acceptance_rate(self) -> float | None:
        """교수가 AI 추천과 같은 결과로 판정한 비율 (정보 부족 제외, 첫 판정 기준)."""
        return None if self.disagreement_rate is None else round(1 - self.disagreement_rate, 3)


@dataclass(frozen=True)
class DepartmentStat:
    name: str
    received: int  # 심사 큐에 들어온 과목 (대기 + 판정)
    decided: int
    avg_days: float | None

    @property
    def rate(self) -> float:
        return self.decided / self.received if self.received else 0.0


def _months(now: datetime, count: int = 6) -> list[str]:
    out = []
    year, month = now.year, now.month
    for _ in range(count):
        out.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return list(reversed(out))


def institution_stats(session: Session, user: User) -> Stats:
    if user.role not in (Role.ADMIN, Role.EVALUATOR) or user.institution_id is None:
        raise PermissionDeniedError(tr("기관 관리자와 심사관만 볼 수 있어요."))
    institution_id = user.institution_id
    now = utcnow()
    stats = Stats()

    stats.ai_quality = quality_by_prompt(session, institution_id)
    requests = request_repo.submitted_of_institution(session, institution_id)
    stats.requests_submitted = len(requests)
    stats.requests_decided = sum(1 for r in requests if r.status == "decided")
    submitted_at = {r.id: r.submitted_at for r in requests}

    rows = decision_repo.all_for_institution(session, institution_id)
    current: dict[int, Decision] = {}
    first: dict[int, Decision] = {}
    request_of: dict[int, int | None] = {}
    for d, e, _ in rows:
        first.setdefault(e.id, d)
        current[e.id] = d
        request_of[e.id] = e.transfer_request_id
    stats.courses_decided = len(current)

    days = []
    for evaluation_id, d in first.items():
        start = submitted_at.get(request_of[evaluation_id] or 0)
        if start is not None:
            days.append((d.decided_at - start).total_seconds() / 86400)
    stats.avg_days_to_decision = round(sum(days) / len(days), 1) if days else None

    compared = [
        d
        for d in first.values()
        if d.ai_recommendation_snapshot.get("recommendation") in ("direct", "elective", "none")
    ]
    stats.disagreement_base = len(compared)
    if compared:
        differ = sum(1 for d in compared if d.result != d.ai_recommendation_snapshot.get("recommendation"))
        stats.disagreement_rate = round(differ / len(compared), 3)
    stats.actions = dict(Counter(d.action for d in first.values()))
    stats.results = dict(Counter(d.result for d in current.values()))
    stats.conflict_acknowledged = sum(1 for d, _, _ in rows if d.conflict_acknowledged)

    appeals = [a for a, _, _, _ in appeal_repo.of_institution(session, institution_id)]
    stats.appeals_total = len(appeals)
    stats.appeals_open = sum(1 for a in appeals if a.status in (AppealStatus.SUBMITTED, AppealStatus.ACCEPTED))
    stats.appeals_dismissed = sum(1 for a in appeals if a.status == AppealStatus.DISMISSED)
    stats.appeals_changed = sum(
        1
        for a in appeals
        if a.status == AppealStatus.REDECIDED
        and current.get(a.course_evaluation_id) is not None
        and first.get(a.course_evaluation_id) is not None
        and current[a.course_evaluation_id].result != first[a.course_evaluation_id].result
    )

    privacy = [p for p, _ in privacy_repo.of_institution(session, institution_id)]
    stats.privacy_open = sum(1 for p in privacy if p.status != "completed")
    stats.privacy_overdue = sum(1 for p in privacy if is_overdue(p, now))

    per_month = Counter(d.decided_at.strftime("%Y-%m") for d, _, _ in rows)
    stats.monthly = [(m, per_month.get(m, 0)) for m in _months(now)]

    # 학과별 처리 지표: 판정 대상 과목(판정했으면 판정 과목, 아니면 AI 후보)의 학과 기준
    waiting = policy_service.review_queue(session, institution_id)
    stats.queue_waiting = len(waiting)
    candidate_of = {e.id: e.candidate_course_id for _, e, _ in rows}
    course_ids: list[int] = [e.candidate_course_id for e, _, _ in waiting if e.candidate_course_id]
    for evaluation_id, d in current.items():
        target = d.target_course_id or candidate_of.get(evaluation_id)
        if target:
            course_ids.append(target)
    courses = catalog_repo.courses_by_ids(session, course_ids)
    received: Counter[str] = Counter()
    decided: Counter[str] = Counter()
    dept_days: dict[str, list[float]] = {}
    for e, _, _ in waiting:
        course = courses.get(e.candidate_course_id) if e.candidate_course_id else None
        received[course.department_name if course else tr("미분류")] += 1
    for evaluation_id, d in current.items():
        target = d.target_course_id or candidate_of.get(evaluation_id)
        course = courses.get(target) if target else None
        name = course.department_name if course else tr("미분류")
        received[name] += 1
        decided[name] += 1
        start = submitted_at.get(request_of[evaluation_id] or 0)
        if start is not None:
            dept_days.setdefault(name, []).append((first[evaluation_id].decided_at - start).total_seconds() / 86400)
    stats.departments = sorted(
        (
            DepartmentStat(
                name=name,
                received=count,
                decided=decided[name],
                avg_days=round(sum(dept_days[name]) / len(dept_days[name]), 1) if dept_days.get(name) else None,
            )
            for name, count in received.items()
        ),
        key=lambda d: -d.received,
    )

    # 성적표는 학생 계정에 하나이고 요청마다 복사되므로 학생 수로 센다
    stats.transcripts_masked = len({r.student_id for r in requests if r.transcript_masked_name})
    done = [p for p in privacy if p.status == "completed" and p.completed_at is not None]
    stats.privacy_completed = len(done)
    stats.privacy_on_time = sum(1 for p in done if p.completed_at and p.completed_at <= p.due_at)
    institution = catalog_repo.get_institution(session, institution_id)
    stats.sis_token = bool(institution and institution.sis_token_hash)
    return stats


# 감사 로그 행위 → 화면 표시 (이름, 배지 톤)
ACTION_LABELS = {
    "decision.create": (N_("판정 확정"), "decision"),
    "assignment.create": (N_("교수 배정"), "neutral"),
    "assignment.release": (N_("성적 기준 미달로 배정 해제"), "reject"),
    "transcript.upload": (N_("성적표 업로드"), "neutral"),
    "request.count": (N_("졸업 학점 반영 과목 변경"), "neutral"),
    "institution.transfer_cap": (N_("편입 학점 상한 변경"), "neutral"),
    "material.request": (N_("보완 서류 요청"), "elective"),
    "material.fulfilled": (N_("보완 서류 제출"), "neutral"),
    "appeal.submit": (N_("이의 신청 접수"), "elective"),
    "appeal.accept": (N_("이의 신청 수용"), "neutral"),
    "appeal.dismiss": (N_("이의 신청 기각"), "reject"),
    "privacy.request": (N_("삭제 요청"), "elective"),
    "privacy.review": (N_("삭제 요청 처리"), "neutral"),
    "privacy.delete_documents": (N_("문서 삭제 완료"), "reject"),
    "request.submit": (N_("심사 요청"), "neutral"),
    "request.delete": (N_("빈 편입 요청 삭제"), "neutral"),
    "syllabus.retry": (N_("강의계획서 다시 분석"), "neutral"),
    "syllabus.upload": (N_("강의계획서 업로드"), "neutral"),
    "syllabus.supplement": (N_("보완 자료 업로드"), "neutral"),
    "sis.token_issue": (N_("연동 토큰 발급"), "neutral"),
    "sis.token_revoke": (N_("연동 토큰 폐기"), "neutral"),
    "equivalency.import": (N_("동등 과목표 가져오기"), "neutral"),
    "professor.away": (N_("부재 설정"), "neutral"),
    "auth.login": (N_("로그인"), "neutral"),
    "auth.password_change": (N_("비밀번호 변경"), "neutral"),
    "auth.password_reset_request": (N_("비밀번호 재설정 요청"), "neutral"),
    "auth.password_reset": (N_("비밀번호 재설정"), "neutral"),
    "auth.lockout": (N_("로그인 잠금"), "elective"),
    "auth.lockout_reset": (N_("로그인 실패로 비밀번호 초기화"), "reject"),  # 옛 규칙의 기록에만 있다
    "account.password_reset_by_admin": (N_("임시 비밀번호 재발급"), "elective"),
    "account.import": (N_("계정 가져오기"), "neutral"),
    "account.deactivate": (N_("계정 비활성화"), "reject"),
    "account.reactivate": (N_("계정 다시 활성화"), "neutral"),
    "account.update": (N_("계정 정보 수정"), "neutral"),
    "appeal_file.download": (N_("이의 신청 근거 자료 열람"), "neutral"),
    "syllabus.original_view": (N_("강의계획서 원본 열람"), "neutral"),
    "note.create": (N_("내부 메모 작성"), "neutral"),
    "account.bootstrap": (N_("첫 관리자 생성"), "neutral"),
    "course.import": (N_("과목 가져오기"), "neutral"),
    "course.reference_upload": (N_("기준 강의계획서 등록"), "neutral"),
    "course.reference_remove": (N_("기준 강의계획서 빼기"), "reject"),
    "institution.create": (N_("출신 대학 등록"), "neutral"),
    "institution.delete": (N_("출신 대학 삭제"), "reject"),
}


@dataclass(frozen=True)
class AuditRow:
    log: AuditLog
    actor: User | None
    label: str
    tone: str  # decision(결과 색) / elective / reject / neutral
    result: str | None  # 판정 결과 (decision.create)
    ai: str | None  # 판정 당시 AI 추천
    reasons: list[str]


def recent_audit(session: Session, user: User, limit: int = 8) -> list[AuditRow]:
    """소속 기관 사용자가 남긴 최근 감사 로그 (로그인 기록 제외)."""
    if user.role != Role.ADMIN or user.institution_id is None:
        raise PermissionDeniedError(tr("기관 관리자만 볼 수 있어요."))
    out: list[AuditRow] = []
    actors: dict[int, User | None] = {}
    for log in audit_repo.recent_for_institution(
        session, user.institution_id, limit=limit, exclude_actions=("auth.login",)
    ):
        if log.actor_id is not None and log.actor_id not in actors:
            actors[log.actor_id] = user_repo.get_by_id(session, log.actor_id)
        actor = actors.get(log.actor_id) if log.actor_id is not None else None
        label, tone = ACTION_LABELS.get(log.action, (log.action, "neutral"))
        label = tr(label)
        payload = log.payload_json or {}
        out.append(
            AuditRow(
                log=log,
                actor=actor,
                label=label,
                tone=tone,
                result=payload.get("result"),
                ai=payload.get("ai_recommendation"),
                reasons=list(payload.get("reason_codes") or []),
            )
        )
        if len(out) >= limit:
            break
    return out


AUDIT_PAGE_SIZE = 50


@dataclass(frozen=True)
class AuditFilter:
    action: str = ""
    target_type: str = ""
    target_id: str = ""
    since: date | None = None  # 그날 0시(UTC)부터
    until: date | None = None  # 그날 끝(UTC)까지

    @property
    def active(self) -> bool:
        return bool(self.action or self.target_type or self.target_id or self.since or self.until)


@dataclass(frozen=True)
class AuditEntry:
    log: AuditLog
    label: str
    actor_role: str | None  # 행위자 역할 (이름은 보여 주지 않는다), 시스템 기록은 None


@dataclass(frozen=True)
class AuditPage:
    entries: list[AuditEntry]
    total: int
    page: int
    filters: AuditFilter
    actions: list[tuple[str, str]]  # (행위 코드, 화면 이름) — 그 기관 기록에 나온 것만
    target_types: list[str]

    @property
    def pages(self) -> int:
        return max((self.total + AUDIT_PAGE_SIZE - 1) // AUDIT_PAGE_SIZE, 1)

    @property
    def first(self) -> int:
        return (self.page - 1) * AUDIT_PAGE_SIZE + 1 if self.total else 0

    @property
    def last(self) -> int:
        return min(self.page * AUDIT_PAGE_SIZE, self.total)


def audit_page(session: Session, user: User, filters: AuditFilter, page: int) -> AuditPage:
    """감사 로그 화면 (FR-10): 소속 기관 사용자의 기록을 행위·대상·기간으로 거르고 50건씩 나눠 보여 준다."""
    if user.role != Role.ADMIN or user.institution_id is None:
        raise PermissionDeniedError(tr("기관 관리자만 볼 수 있어요."))
    since = datetime.combine(filters.since, datetime.min.time()) if filters.since else None
    until = datetime.combine(filters.until + timedelta(days=1), datetime.min.time()) if filters.until else None
    logs, total = audit_repo.search(
        session,
        user.institution_id,
        filters.action,
        filters.target_type,
        filters.target_id,
        since,
        until,
        limit=AUDIT_PAGE_SIZE,
        offset=(page - 1) * AUDIT_PAGE_SIZE,
    )
    actors = user_repo.by_ids(session, sorted({log.actor_id for log in logs if log.actor_id is not None}))
    entries = []
    for log in logs:
        actor = actors.get(log.actor_id) if log.actor_id is not None else None
        label = ACTION_LABELS.get(log.action, (log.action, "neutral"))[0]
        entries.append(AuditEntry(log, tr(label), actor.role if actor else None))
    actions, target_types = audit_repo.facets(session, user.institution_id)
    named = [(a, tr(ACTION_LABELS[a][0]) if a in ACTION_LABELS else a) for a in actions]
    return AuditPage(entries, total, page, filters, sorted(named, key=lambda x: x[1]), target_types)


@dataclass(frozen=True)
class WorkspaceCounts:
    institution: str
    submitted: int
    waiting: int
    decided: int


def workspace_counts(session: Session, user: User) -> WorkspaceCounts | None:
    """심사관·교수·관리자 화면 상단 보조 바의 기관 집계. 학생에게는 보여주지 않는다."""
    if user.role == Role.STUDENT or user.institution_id is None:
        return None
    institution = catalog_repo.get_institution(session, user.institution_id)
    rows = decision_repo.all_for_institution(session, user.institution_id)
    return WorkspaceCounts(
        institution=institution.name if institution else "",
        submitted=len(request_repo.submitted_of_institution(session, user.institution_id)),
        waiting=len(policy_service.review_queue(session, user.institution_id)),
        decided=len({e.id for _, e, _ in rows}),
    )
