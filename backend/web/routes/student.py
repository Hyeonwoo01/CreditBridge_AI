from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from backend.db.session import get_db
from backend.documents.storage import get_storage
from backend.errors import CreditBridgeError
from backend.i18n import gettext as tr
from backend.models import User
from backend.models.enums import Role, TranscriptStatus
from backend.security.csrf import check_csrf
from backend.security.session import require
from backend.services import appeals as appeal_service
from backend.services import notifications as notification_service
from backend.services import policy as policy_service
from backend.services import precedents as precedent_service
from backend.services import privacy as privacy_service
from backend.services import student as student_service
from backend.services import views
from backend.services.case_state import failure_reason
from backend.web import polling
from backend.web.nav import nav_badges
from backend.web.notify import send_notifications
from backend.web.templating import flash, render
from backend.workers import tasks

router = APIRouter(prefix="/student", dependencies=[Depends(nav_badges)])
Student = Depends(require(Role.STUDENT))


def _back(request: Request) -> str:
    """이전 화면으로 돌아가기: 같은 사이트의 학생 화면 주소만 (Referer로 다른 사이트에 보내지 않는다)."""
    referer = urlsplit(request.headers.get("referer") or "")
    if referer.netloc and referer.netloc != request.url.netloc:
        return "/student"
    path = referer.path or ""
    return path + (f"?{referer.query}" if referer.query else "") if path.startswith("/student") else "/student"


def _read(files: list[UploadFile]) -> list[student_service.UploadedFile]:
    return [
        student_service.UploadedFile(filename=f.filename or "upload", data=f.file.read()) for f in files if f.filename
    ]


@router.get("")
def index(request: Request, user: User = Student, session: Session = Depends(get_db)) -> Response:
    if polling.is_poll(request):  # 강의계획서를 분석하는 동안 이 화면이 묻는다
        return polling.answer(student_service.analyzing_count(session, user) > 0)
    if student_service.needs_transcript(session, user):  # 처음 들어오면 성적표부터
        return RedirectResponse("/student/transcript", status_code=303)
    return render(request, "student/index.html", user=user, home=views.student_home(session, user))


@router.get("/transcript")
def transcript_page(request: Request, user: User = Student, session: Session = Depends(get_db)) -> Response:
    transcript = student_service.account_transcript(session, user)
    if polling.is_poll(request):  # 성적표를 읽는 동안 학생 홈과 이 화면이 묻는다
        return polling.answer(transcript is not None and transcript.status == TranscriptStatus.PROCESSING)
    return render(
        request,
        "student/transcript.html",
        user=user,
        transcript=transcript,
        grade_failed=policy_service.for_student(session, user).grade_failed,
    )


@router.post("/transcript")
def upload_transcript(
    request: Request,
    file: UploadFile = File(...),
    csrf_token: str = Form(""),
    user: User = Student,
    session: Session = Depends(get_db),
) -> Response:
    """계정 성적표 올리기·바꾸기. 과목 목록은 작업 큐에서 뽑아 아직 제출하지 않은 요청에 복사한다."""
    check_csrf(request, csrf_token)
    first = student_service.needs_transcript(session, user)
    uploaded = _read([file])
    try:
        if not uploaded:
            raise CreditBridgeError(tr("성적표 파일을 선택해 주세요."))
        student_service.upload_account_transcript(session, get_storage(), user, uploaded[0])
    except CreditBridgeError as exc:
        flash(request, str(exc), "error")
        return RedirectResponse("/student/transcript", status_code=303)
    tasks.process_student_transcript.delay(user.id)
    if first:
        flash(request, tr("성적표를 받았어요. 과목이 나오면 과목마다 강의계획서를 올려 주세요."))
        return RedirectResponse("/student", status_code=303)
    flash(request, tr("새 성적표를 받았어요. 아직 심사를 요청하지 않은 요청에 반영돼요."))
    return RedirectResponse("/student/transcript", status_code=303)


@router.post("/requests/{request_id}/counted")
def set_counted(
    request: Request,
    request_id: int,
    counted: str = Form("1"),
    csrf_token: str = Form(""),
    user: User = Student,
    session: Session = Depends(get_db),
) -> Response:
    """편입 학점 상한을 넘을 때 이 과목을 졸업 학점에 넣을지 고른다."""
    check_csrf(request, csrf_token)
    student_service.get_own_request(session, user, request_id)  # 남의 요청이면 403
    try:
        student_service.set_counted(session, user, request_id, counted == "1")
    except CreditBridgeError as exc:
        flash(request, str(exc), "error")
    return RedirectResponse("/student#total-title", status_code=303)


@router.post("/requests/{request_id}/delete")
def delete_request(
    request: Request,
    request_id: int,
    csrf_token: str = Form(""),
    user: User = Student,
    session: Session = Depends(get_db),
) -> Response:
    """서류를 하나도 올리지 않은 빈 초안 지우기."""
    check_csrf(request, csrf_token)
    try:
        student_service.delete_empty_request(session, user, request_id)
    except CreditBridgeError as exc:
        session.rollback()
        flash(request, str(exc), "error")
        return RedirectResponse(f"/student/requests/{request_id}", status_code=303)
    flash(request, tr("빈 편입 요청을 지웠어요."))
    return RedirectResponse("/student", status_code=303)


@router.get("/requests/{request_id}")
def request_page(
    request: Request,
    request_id: int,
    tuition: int | None = Query(None, ge=0),
    degree: int | None = Query(None, ge=1, le=300),
    show: str = Query("all", pattern="^(all|approved|supplement|review)$"),
    user: User = Student,
    session: Session = Depends(get_db),
) -> Response:
    view = views.request_view(session, user, request_id, tuition, degree, show)
    if not polling.is_poll(request):
        return render(request, "student/request.html", user=user, view=view, stages=student_service.STAGES)
    if not view.processing:
        return polling.answer(waiting=False)
    # 여러 과목을 분석하는 중이면 먼저 끝난 과목부터 목록에 보여 준다
    courses = render(request, "partials/course_list.html", user=user, view=view, stages=student_service.STAGES)
    courses.headers.update(polling.NO_STORE)
    return courses


@router.post("/requests/{request_id}/syllabi")
def upload_syllabi(
    request: Request,
    request_id: int,
    files: list[UploadFile] = File(...),
    csrf_token: str = Form(""),
    user: User = Student,
    session: Session = Depends(get_db),
) -> Response:
    check_csrf(request, csrf_token)
    transfer = student_service.get_own_request(session, user, request_id)
    try:
        result = student_service.add_syllabi(session, get_storage(), user, transfer, _read(files))
    except CreditBridgeError as exc:
        flash(request, str(exc), "error")
    else:
        for s in [*result.created, *result.reprocess]:
            tasks.process_syllabus.delay(s.id)
        for s in result.reevaluate:
            tasks.evaluate_syllabus.delay(s.id)
        retried = [*result.reprocess, *result.reevaluate]
        if retried:
            names = ", ".join(s.original_filename for s in retried)
            flash(request, tr("분석하지 못했던 문서를 다시 분석해요: {names}", names=names))
        if result.created:
            flash(request, tr("강의계획서 {n}건을 받았어요. AI 분석이 끝나면 결과가 표시돼요.", n=len(result.created)))
        if result.duplicates:
            names = ", ".join(s.original_filename for s in result.duplicates)
            flash(request, tr("이미 올린 문서라 저장된 분석 결과를 그대로 보여드려요: {names}", names=names))
    return RedirectResponse(f"/student/requests/{request_id}", status_code=303)


@router.post("/requests/{request_id}/entries/{entry_id}")
def link_entry(
    request: Request,
    request_id: int,
    entry_id: int,
    syllabus_id: str = Form(""),
    csrf_token: str = Form(""),
    user: User = Student,
    session: Session = Depends(get_db),
) -> Response:
    check_csrf(request, csrf_token)
    transfer = student_service.get_own_request(session, user, request_id)
    try:
        student_service.confirm_link(
            session, user, transfer, entry_id, int(syllabus_id) if syllabus_id.isdigit() else None
        )
    except CreditBridgeError as exc:
        flash(request, str(exc), "error")
    return RedirectResponse(f"/student/requests/{request_id}#transcript", status_code=303)


@router.post("/requests/{request_id}/submit")
def submit(
    request: Request,
    request_id: int,
    csrf_token: str = Form(""),
    user: User = Student,
    session: Session = Depends(get_db),
) -> Response:
    check_csrf(request, csrf_token)
    transfer = student_service.get_own_request(session, user, request_id)
    try:
        assigned = student_service.submit_request(session, user, transfer)
        send_notifications()
        flash(
            request,
            tr("학사처에 심사를 요청했어요. {assigned}과목은 학과 교수에게 바로 배정됐어요.", assigned=assigned)
            if assigned
            else tr("학사처에 심사를 요청했어요. 진행 상황은 이 화면에서 확인할 수 있어요."),
        )
    except CreditBridgeError as exc:
        flash(request, str(exc), "error")
    return RedirectResponse(f"/student/requests/{request_id}", status_code=303)


@router.post("/requests/{request_id}/delete-documents")
def request_deletion(
    request: Request,
    request_id: int,
    csrf_token: str = Form(""),
    user: User = Student,
    session: Session = Depends(get_db),
) -> Response:
    """개인정보 삭제 요청 (FR-13): 심사관 처리와 기관 관리자 승인을 거쳐 기한 안에 삭제된다."""
    check_csrf(request, csrf_token)
    transfer = student_service.get_own_request(session, user, request_id)
    try:
        privacy = privacy_service.request_deletion(session, user, transfer)
    except CreditBridgeError as exc:
        flash(request, str(exc), "error")
    else:
        send_notifications()
        flash(request, tr("문서 삭제 요청을 접수했어요. {due_at}까지 처리돼요.", due_at=f"{privacy.due_at:%Y-%m-%d}"))
    return RedirectResponse(f"/student/requests/{request_id}", status_code=303)


@router.get("/syllabi/{syllabus_id}")
def syllabus_result(
    request: Request, syllabus_id: int, user: User = Student, session: Session = Depends(get_db)
) -> Response:
    evaluation_id = views.latest_evaluation_id(session, user, syllabus_id)
    if evaluation_id is not None:
        return RedirectResponse(f"/student/evaluations/{evaluation_id}", status_code=303)
    syllabus = views.own_syllabus(session, user, syllabus_id)
    failed = failure_reason(syllabus, None)
    if failed is not None:  # 글자를 읽지 못해 결과 화면이 없다. 이유를 알리고 다시 올리는 칸으로 보낸다
        flash(request, tr(failed), "error")
        request_id = views.request_id_of(session, syllabus)
        return RedirectResponse(f"/student/requests/{request_id}#upload", status_code=303)
    flash(request, tr("아직 분석 중이에요. 잠시 후 다시 확인해 주세요."))
    return RedirectResponse(_back(request), status_code=303)


@router.get("/evaluations/{evaluation_id}")
def evaluation_page(
    request: Request, evaluation_id: int, user: User = Student, session: Session = Depends(get_db)
) -> Response:
    newer = views.newer_evaluation_id(session, user, evaluation_id)
    if newer is not None:
        return RedirectResponse(f"/student/evaluations/{newer}", status_code=303)
    view = views.evaluation_view(session, user, evaluation_id)
    if polling.is_poll(request):  # AI가 비교하는 동안 이 화면이 묻는다
        return polling.answer(view.analyzing)
    notification_service.mark_seen(session, user, link=f"/student/evaluations/{evaluation_id}")
    return render(request, "student/evaluation.html", user=user, v=view)


@router.post("/syllabi/{syllabus_id}/supplement")
def supplement(
    request: Request,
    syllabus_id: int,
    file: UploadFile = File(...),
    csrf_token: str = Form(""),
    user: User = Student,
    session: Session = Depends(get_db),
) -> Response:
    check_csrf(request, csrf_token)
    syllabus = views.own_syllabus(session, user, syllabus_id)
    uploaded = _read([file])
    try:
        if not uploaded:
            raise CreditBridgeError(tr("보완 자료 파일을 선택해 주세요."))
        key = student_service.store_supplement(session, get_storage(), user, syllabus, uploaded[0])
    except CreditBridgeError as exc:
        flash(request, str(exc), "error")
        return RedirectResponse(_back(request), status_code=303)
    tasks.add_supplement.delay(syllabus.id, key, user.id)
    flash(request, tr("보완 자료를 받았어요. 다시 분석한 뒤 결과를 갱신할게요. 이전 결과는 기록으로 남아요."))
    return RedirectResponse(f"/student/requests/{views.request_id_of(session, syllabus)}", status_code=303)


@router.get("/evaluations/{evaluation_id}/appeal")
def appeal_form(
    request: Request, evaluation_id: int, user: User = Student, session: Session = Depends(get_db)
) -> Response:
    """이의 신청 작성 (FR-23): 원 판정 요약, 사유, 근거 자료."""
    view = views.evaluation_view(session, user, evaluation_id)
    if view.appeal_block:
        flash(request, f"{tr(view.appeal_block)} {tr(appeal_service.VISIT_OFFICE)}", "error")
        return RedirectResponse(f"/student/evaluations/{evaluation_id}", status_code=303)
    return render(request, "student/appeal_form.html", user=user, v=view, limits=_appeal_limits())


def _appeal_limits() -> dict[str, int]:
    return {
        "min": appeal_service.MIN_REASON_CHARS,
        "max": appeal_service.MAX_REASON_CHARS,
        "files": appeal_service.MAX_FILES,
    }


@router.post("/evaluations/{evaluation_id}/appeal")
def appeal(
    request: Request,
    evaluation_id: int,
    reason: str = Form(""),
    files: list[UploadFile] = File([]),
    csrf_token: str = Form(""),
    user: User = Student,
    session: Session = Depends(get_db),
) -> Response:
    """이의 신청 (FR-23). 실패하면 적은 사유를 그대로 둔 채 작성 화면을 다시 보여 준다."""
    check_csrf(request, csrf_token)
    uploaded = _read(files)
    try:
        appeal_service.file_appeal(session, user, evaluation_id, reason, uploaded, get_storage() if uploaded else None)
    except CreditBridgeError as exc:
        session.rollback()
        view = views.evaluation_view(session, user, evaluation_id)
        return render(
            request,
            "student/appeal_form.html",
            status_code=422,
            user=user,
            v=view,
            limits=_appeal_limits(),
            error=str(exc),
            reason=reason,
        )
    send_notifications()
    flash(request, tr("이의 신청을 접수했어요. 학사처가 검토한 뒤 결과를 알려 드려요."))
    return RedirectResponse("/student/appeals", status_code=303)


@router.get("/appeals")
def appeals(request: Request, user: User = Student, session: Session = Depends(get_db)) -> Response:
    """내 이의 신청: 신청할 수 있는 과목, 처리 상태, 재판정 결과, 기각 사유 (FR-23)."""
    rows = appeal_service.student_rows(session, user)
    notification_service.mark_seen(session, user, kinds=notification_service.APPEAL_RESULT_KINDS)
    return render(
        request,
        "student/appeals.html",
        user=user,
        rows=rows,
        appealable=appeal_service.appealable(session, user),
    )


@router.get("/precedents")
def precedents(
    request: Request,
    source: int | None = Query(None),
    q: str = Query("", max_length=100),
    user: User = Student,
    session: Session = Depends(get_db),
) -> Response:
    """선배 인정 사례: 같은 출신 대학 과목이 소속 대학에서 어떻게 인정됐는지 (기관 동등 과목표 기준)."""
    return render(
        request, "student/precedents.html", user=user, found=precedent_service.search(session, user, source, q)
    )
