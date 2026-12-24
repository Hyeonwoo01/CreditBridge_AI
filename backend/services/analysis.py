"""AI 분석 파이프라인: 문서 추출 → 구조화 → 후보 과목 고르기 → AI(Claude·GPT) 개념별 비교 → 근거 검증 → 추천.

Celery 작업(backend/workers/tasks.py)이 호출한다. 웹 요청 안에서 직접 부르지 않는다.
같은 원본(content_hash)은 이미 추출한 결과를, 같은 비교 입력은 이미 낸 판정을 재사용해 LLM을 다시 부르지 않는다.
"""

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from sqlalchemy.orm import Session

from backend.ai import candidates, evidence, injection, matching
from backend.ai.extraction import build_chunks, extract_syllabus
from backend.ai.llm_client import LLMClient
from backend.ai.prompts_loader import load_prompt
from backend.db.base import utcnow
from backend.documents import text as doc_text
from backend.documents.storage import ObjectStorage
from backend.errors import LLMError, LLMNotConfiguredError
from backend.i18n import N_
from backend.models import (
    Course,
    CourseEvaluation,
    EvidenceSpan,
    Institution,
    StudentTranscript,
    Syllabus,
    SyllabusChunk,
    TranscriptEntry,
    TransferRequest,
    User,
)
from backend.models.enums import EvaluationStatus, Recommendation, RequestStatus, SyllabusStatus, TranscriptStatus
from backend.repositories import catalog as catalog_repo
from backend.repositories import decisions as decision_repo
from backend.repositories import evaluations as evaluation_repo
from backend.repositories import materials as material_repo
from backend.repositories import requests as request_repo
from backend.repositories import syllabi as syllabus_repo
from backend.repositories import transcripts as transcript_repo
from backend.repositories import users as user_repo
from backend.schemas.evaluation import EvaluationOutput
from backend.schemas.extraction import SyllabusExtraction
from backend.schemas.results import CandidateResult, EvaluationResult
from backend.schemas.transcript import TranscriptExtraction
from backend.schemas.transcription import PageTranscription
from backend.security.masking import mask_pii
from backend.services import jobs, materials, scoring

logger = logging.getLogger(__name__)

AUTO_LINK_SCORE = 0.85
# 저장하는 글은 한국어 원문 그대로 두고 화면에서 번역한다 (backend/i18n.py N_, translate_stored)
DEFAULT_MISSING_MATERIALS = [N_("주차별 상세 강의 계획"), N_("교재 목차(다룬 장 표시)"), N_("시험지 또는 과제 샘플")]


def content_hash(*parts: bytes) -> str:
    """업로드 원본의 SHA-256. 보완 자료가 붙으면 이전 해시와 새 파일을 이어 다시 계산한다."""
    digest = hashlib.sha256()
    for part in parts:
        digest.update(part)
    return digest.hexdigest()


# ---------- 문서 → 텍스트 ----------


@dataclass
class DocumentText:
    text: str
    quality: float  # 인식 품질 점수 0~1
    page_offsets: list[int]  # 원본 파일 페이지 위치표 (documents.text.join_pages)
    hidden: list[str] = field(default_factory=list)  # 본문에서 뺀 숨은 글자 (documents.text.ExtractedDocument)


def document_to_text(llm: LLMClient, data: bytes, filename: str) -> DocumentText:
    """텍스트·인식 품질 점수·페이지 위치표. 스캔 페이지는 AI가 전사해 원래 페이지 자리에 넣는다."""
    doc = doc_text.extract(data, filename)
    if not doc.scanned_pages:
        text, offsets = doc_text.join_pages(doc.pages)
        return DocumentText(text, doc.quality, offsets, doc.hidden)
    prompt = load_prompt("transcription").render()
    pages = list(doc.pages)
    legibility = []
    for number, page in zip(doc.scanned_index, doc.scanned_pages, strict=True):
        result = llm.parse(prompt, PageTranscription, images=[page], effort="low")
        pages[number] = result.output.text
        legibility.append(result.output.legibility)
    scanned_share = len(doc.scanned_pages) / max(len(doc.scanned_pages) + (1 if doc.text.strip() else 0), 1)
    quality = doc.quality + scanned_share * (sum(legibility) / len(legibility))
    text, offsets = doc_text.join_pages(pages)
    return DocumentText(text, round(min(quality, 1.0), 3), offsets, doc.hidden)


def backfill_page_offsets(session: Session, storage: ObjectStorage) -> tuple[int, int]:
    """0007 이전에 올린 문서의 페이지 위치표를 채운다 (scripts/backfill_page_offsets.py). LLM은 부르지 않는다.

    텍스트 레이어만 있는 PDF를 다시 읽어 저장된 원문과 글자까지 같을 때만 채우고(보완 자료가 덧붙은 경우 포함),
    스캔 페이지가 있거나 원문이 달라진 문서는 건너뛴다. (채운 수, 건너뛴 수)를 돌려준다."""
    filled = skipped = 0
    for syllabus in syllabus_repo.without_page_offsets(session):
        assert syllabus.source_file_key is not None
        try:
            doc = doc_text.extract(storage.get(syllabus.source_file_key), syllabus.original_filename)
        except Exception:  # 지워졌거나 열 수 없는 파일은 건너뛴다
            skipped += 1
            continue
        text, offsets = doc_text.join_pages(doc.pages)
        if doc.scanned_pages or not (
            syllabus.raw_text == text or syllabus.raw_text.startswith(f"{text}\n\n[보완 자료: ")
        ):
            skipped += 1
            continue
        syllabus.page_offsets = offsets
        filled += 1
    session.commit()
    return filled, skipped


# ---------- 강의계획서 처리 ----------


def _reuse_extraction(session: Session, syllabus: Syllabus) -> bool:
    """같은 원본을 이미 추출했으면 텍스트·추출 결과·청크를 복사한다 (LLM 호출 없음)."""
    donor = syllabus_repo.analyzed_with_hash(session, syllabus.content_hash, exclude_id=syllabus.id)
    if donor is None:
        return False
    for attr in (
        "raw_text",
        "page_offsets",
        "quality_score",
        "injection_flags",
        "extracted_json",
        "extraction_model",
        "course_code",
        "course_title",
        "credits",
    ):
        setattr(syllabus, attr, getattr(donor, attr))
    syllabus_repo.replace_chunks(
        session,
        syllabus.id,
        [
            SyllabusChunk(
                syllabus_id=syllabus.id,
                week_no=c.week_no,
                concept=c.concept,
                text=c.text,
                char_start=c.char_start,
                char_end=c.char_end,
            )
            for c in syllabus_repo.chunks_of(session, donor.id)
        ],
    )
    return True


def injection_flags(text: str, hidden: list[str]) -> list[str]:
    """의심 문구 줄과 본문에서 뺀 숨은 글자를 화면 표시용 문장으로 (DB에는 한국어로 저장, 화면에서 | t)."""
    flags = [N_("{line}행: {text}").format(line=f.line_no, text=f.text) for f in injection.detect(text)]
    return flags + [HIDDEN_FLAG.format(text=h) for h in hidden]


# 흰 글씨·아주 작은 글씨·투명 글자처럼 사람 눈에 안 보이는 글자 (리뷰 v3 P0-7). 본문·AI 입력에서 뺐다는 표시
HIDDEN_FLAG = N_("숨은 글자: {text}")


def _hidden_of(flags: list[str] | None) -> list[str]:
    prefix = HIDDEN_FLAG.split("{")[0]
    return [f.removeprefix(prefix) for f in flags or [] if f.startswith(prefix)]


def _extract(session: Session, syllabus: Syllabus, llm: LLMClient, storage: ObjectStorage) -> None:
    hidden = _hidden_of(syllabus.injection_flags)  # 다시 분석할 때도 처음 찾은 숨은 글자 표시는 남긴다
    if not syllabus.raw_text and syllabus.source_file_key:
        doc = document_to_text(llm, storage.get(syllabus.source_file_key), syllabus.original_filename)
        syllabus.raw_text = doc.text
        syllabus.quality_score = doc.quality
        syllabus.page_offsets = doc.page_offsets
        hidden = doc.hidden
    if len(syllabus.raw_text.strip()) < 40:
        raise LLMError("document has no readable text")

    flags = injection.detect(syllabus.raw_text)
    syllabus.injection_flags = injection_flags(syllabus.raw_text, hidden)
    result = extract_syllabus(llm, injection.sanitize(syllabus.raw_text, flags))
    extraction = result.output
    syllabus.extracted_json = extraction.model_dump()
    syllabus.extraction_model = result.model
    syllabus.course_title = extraction.course_title[:255] or syllabus.original_filename[:255]
    syllabus.course_code = extraction.course_code[:50]
    syllabus.credits = extraction.credits
    syllabus_repo.replace_chunks(
        session,
        syllabus.id,
        [
            SyllabusChunk(
                syllabus_id=syllabus.id,
                week_no=d.week_no,
                concept=d.concept,
                text=d.text,
                char_start=d.char_start,
                char_end=d.char_end,
            )
            for d in build_chunks(syllabus.raw_text, extraction)
        ],
    )


# AI 키·모델(LLM_PROVIDER에 맞는 것)이 설정되지 않은 서버에서 분석을 요청했을 때 (학생·교직원 화면에 그대로 보인다)
NOT_CONFIGURED = N_("AI 분석 설정(API 키)이 아직 없어 분석하지 못했어요. 기관 관리자에게 알려 주세요.")


# 작업 시간 제한(backend/workers/celery_app.py)을 넘긴 분석. 같은 파일을 다시 올리면 다시 분석한다 (student.add_syllabi)
TIMED_OUT = N_("분석이 너무 오래 걸려 멈췄어요. 같은 파일을 다시 올리면 다시 분석해요.")
# 파일 저장소 연결 실패처럼 예상하지 못한 오류로 멈춘 분석
STOPPED = N_("분석하는 중에 문제가 생겨 멈췄어요. 같은 파일을 다시 올리면 다시 분석해요.")
# worker가 다시 시작돼 같은 강의계획서를 다시 분석할 때, 중간에 끊긴 이전 분석에 남기는 표시
INTERRUPTED = N_("분석이 중간에 끊겨 다시 분석했어요.")


def mark_stopped(session: Session, syllabus_id: int, message: str) -> None:
    """시간 제한(TIMED_OUT)이나 예상하지 못한 오류(STOPPED)로 멈춘 작업: 강의계획서·진행 중 분석을 실패로 표시한다.
    그대로 두면 화면이 '분석 중'에 멈추고, 학생이 파일을 다시 올릴 수도 없다."""
    session.rollback()
    syllabus = syllabus_repo.get(session, syllabus_id)
    if syllabus is None:
        return
    if syllabus.status in (SyllabusStatus.UPLOADED, SyllabusStatus.PROCESSING):
        syllabus.status = SyllabusStatus.FAILED
        syllabus.error_message = message
    for evaluation in evaluation_repo.running_for_syllabus(session, syllabus_id):
        evaluation.status = EvaluationStatus.FAILED
        evaluation.error_message = message
    session.commit()
    logger.warning("analysis stopped", extra={"syllabus_id": syllabus_id, "timed_out": message == TIMED_OUT})


def mark_retrying(session: Session, syllabus_id: int) -> None:
    """잠시 뒤 자동으로 다시 시도할 분석: 방금 남긴 실패 표시를 '분석 중'으로 되돌린다. 그대로 두면 곧 다시 시도할
    파일을 학생이 다시 올리고, 화면은 끝난 줄 알고 새 결과를 기다리지 않는다."""
    syllabus = syllabus_repo.get(session, syllabus_id)
    latest = evaluation_repo.latest_for_syllabus(session, syllabus_id)
    if syllabus is not None and syllabus.status == SyllabusStatus.FAILED:
        syllabus.status, syllabus.error_message = SyllabusStatus.UPLOADED, None
    elif latest is not None and latest.status == EvaluationStatus.FAILED:  # 글자는 읽었고 AI 비교만 실패했다
        latest.status, latest.error_message = EvaluationStatus.QUEUED, None
    session.commit()


def _not_configured(exc: LLMError) -> bool:
    if isinstance(exc, LLMNotConfiguredError):
        logger.error("llm is not configured", extra={"error": str(exc)})  # 빠진 설정 이름만, 개인정보 없음
        return True
    return False


def _mark_failed(session: Session, syllabus: Syllabus, exc: LLMError, message: str) -> None:
    """문서를 읽거나 정리하지 못했다. 이번에 바꾸던 것은 모두 되돌리고 실패로 표시한다."""
    jobs.note_error(exc)  # 작업 기록에 오류 종류를 남긴다 (리뷰 v3 P1-3)
    session.rollback()
    syllabus.status = SyllabusStatus.FAILED
    syllabus.error_message = NOT_CONFIGURED if _not_configured(exc) else message
    session.commit()
    logger.warning("syllabus processing failed", extra={"syllabus_id": syllabus.id, "error": type(exc).__name__})


@dataclass(frozen=True)
class Supplement:
    """글자를 읽은 보완 자료."""

    filename: str
    text: str
    data: bytes
    uploaded_by: User | None  # 올린 사람 (학생 본인 또는 대신 올린 심사관)


def process_syllabus(
    session: Session,
    syllabus_id: int,
    *,
    llm: LLMClient,
    storage: ObjectStorage,
    supplement: Supplement | None = None,
) -> None:
    """글자를 읽어 정리하고 대상 과목과 비교한다. supplement가 있으면 원문 뒤에 덧붙여 다시 정리한다.
    앞부분 위치가 그대로라 이전 분석의 근거 구절도 유효하다. 덧붙인 글의 머리줄은 versions.SUPPLEMENT_MARK가 찾는다."""
    syllabus = syllabus_repo.get(session, syllabus_id)
    if syllabus is None or syllabus.status == SyllabusStatus.DELETED:
        return
    syllabus.status = SyllabusStatus.PROCESSING
    session.commit()
    try:
        # 이미 원문에 있는 글이면(AI 비교만 실패해 같은 파일을 다시 올린 때) 두 번 붙이지 않는다.
        # 페이지 위치표는 원본 파일 것 그대로라 덧붙인 보완 자료 구절에는 페이지 링크가 없다
        if supplement is not None and supplement.text.strip() not in syllabus.raw_text:
            syllabus.raw_text += f"\n\n[보완 자료: {supplement.filename}]\n{supplement.text}"
        if syllabus.raw_text or not _reuse_extraction(session, syllabus):
            _extract(session, syllabus, llm, storage)
        if supplement is not None:
            # 원본이 바뀌었으므로 내용 해시도 새로 만든다 (이전 해시 + 보완 파일)
            syllabus.content_hash = content_hash(syllabus.content_hash.encode(), supplement.data)
            materials.mark_fulfilled(session, supplement.uploaded_by, syllabus)
        syllabus.status = SyllabusStatus.READY
        syllabus.error_message = None
        session.commit()
    except LLMError as exc:
        _mark_failed(
            session,
            syllabus,
            exc,
            N_("문서를 분석하지 못했어요. 글자를 읽을 수 있는 PDF나 이미지인지 확인한 뒤 다시 올려 주세요.")
            if supplement is None
            else N_("보완 자료를 분석하지 못했어요. 글자를 읽을 수 있는 PDF나 이미지인지 확인한 뒤 다시 올려 주세요."),
        )
        return

    if syllabus.transfer_request_id is not None:
        relink_transcript(session, syllabus.transfer_request_id)
        evaluate_syllabus(session, syllabus.id, llm=llm)


def add_supplement(
    session: Session,
    syllabus_id: int,
    file_key: str,
    uploaded_by: int | None = None,
    *,
    llm: LLMClient,
    storage: ObjectStorage,
) -> None:
    """올린 보완 자료를 읽어 원문에 덧붙이고 다시 분석한다.

    자료를 읽고 정리까지 끝났을 때만 원문을 바꾸고 보완 요청을 처리됨으로 돌린다. 실패하면 모두 전 그대로 남아,
    교직원이 다시 요청하지 않아도 바로 다시 올릴 수 있다 (student.supplement_block)."""
    syllabus = syllabus_repo.get(session, syllabus_id)
    newest = material_repo.latest_file(session, syllabus_id)
    if syllabus is None or newest is None or newest.file_key != file_key:
        return  # 그사이 문서를 지웠거나 새 자료를 올렸다 (실패한 작업을 운영자가 뒤늦게 다시 처리할 때)
    before = evaluation_repo.latest_for_syllabus(session, syllabus_id)
    if before is not None and decision_repo.for_evaluation(session, before.id) is not None:
        # 그사이 판정이 났다. 새 분석을 만들면 판정한 과목이 다시 심사를 기다리게 되므로 판정한 분석을 그대로 둔다
        syllabus.status, syllabus.error_message = SyllabusStatus.READY, None
        session.commit()
        return
    if syllabus.status == SyllabusStatus.READY:
        # 올릴 때 UPLOADED로 바꿨으므로, 앞선 시도에서 이 자료를 이미 읽었고 AI 비교만 실패했다. 비교만 다시 한다
        evaluate_syllabus(session, syllabus_id, llm=llm)
        return
    filename = file_key.rsplit("/", 1)[-1]
    try:
        data = storage.get(file_key)
        text = document_to_text(llm, data, filename).text  # 스캔본은 AI로 전사한다
        if not text.strip():
            raise LLMError("supplement has no readable text")
    except LLMError as exc:
        _mark_failed(session, syllabus, exc, N_("보완 자료에서 글자를 읽지 못했어요. 다시 올려 주세요."))
        return
    uploader = user_repo.get_by_id(session, uploaded_by) if uploaded_by else None
    process_syllabus(
        session, syllabus_id, llm=llm, storage=storage, supplement=Supplement(filename, text, data, uploader)
    )


# ---------- 과목 비교 ----------


def _comparable_courses(session: Session, institution_id: int) -> list[Course]:
    """기준 강의계획서가 있어 개념을 비교할 수 있는 과목. 없는 과목이 후보 자리를 차지하지 않게 먼저 뺀다."""
    return [c for c in catalog_repo.courses_of(session, institution_id) if c.reference_syllabus_id is not None]


def _once(session: Session, student: Syllabus, llm: LLMClient) -> candidates.Once:
    """후보를 고르는 물음의 답을 추출 결과와 함께 남겨, 같은 문서에 같은 물음이면 누가 올려도 다시 묻지 않게 한다.

    AI가 실패하면 빈 목록을 돌려주고(앞 단계의 순서나 분야 이름으로 이어 간다) 남기지 않아 다음 분석에서 다시 묻는다."""

    def once(step: str, prompt: str, ask: Callable[[], list[str]]) -> list[str]:
        key = hashlib.sha256(f"{llm.model}\n{prompt}".encode()).hexdigest()
        picked = syllabus_repo.saved_choice(session, student.content_hash, step, key)
        if picked is None:
            try:
                picked = ask()
            except LLMError as exc:
                logger.warning(
                    "candidate choice failed",
                    extra={"syllabus_id": student.id, "step": step, "error": type(exc).__name__},
                )
                return []
        stored = student.extracted_json or {}
        choices = {**stored.get(syllabus_repo.CHOICES, {}), step: {"key": key, "picked": picked}}
        student.extracted_json = {**stored, syllabus_repo.CHOICES: choices}
        return picked

    return once


def _nearest_references(
    session: Session, student: Syllabus, target: Institution, extraction: SyllabusExtraction, llm: LLMClient
) -> list[matching.Reference]:
    """개념을 비교할 과목 (최대 3개, 가까운 순)."""
    once = _once(session, student, llm)
    courses = candidates.shortlist(llm, target.name, _comparable_courses(session, target.id), extraction, once)
    refs = references(session, courses)
    return candidates.nearest(llm, target.name, refs, student.credits, student.raw_text, once)


def compared_references(
    session: Session, evaluation: CourseEvaluation, institution_id: int
) -> list[matching.Reference]:
    """이 분석이 비교해 화면에 보여 준 후보 과목과 지금의 기준 강의계획서."""
    shown = [c["course_code"] for c in (evaluation.coverage_json or {}).get("candidates", [])]
    by_code = {c.code: c for c in _comparable_courses(session, institution_id)}
    return references(session, [by_code[code] for code in shown if code in by_code])


def references(session: Session, courses: list[Course]) -> list[matching.Reference]:
    """과목마다 기준 강의계획서와 필수 개념."""
    concepts = syllabus_repo.reference_concepts(session, [c.id for c in courses])
    refs = []
    for course in courses:
        ref_syllabus = (
            syllabus_repo.get(session, course.reference_syllabus_id) if course.reference_syllabus_id else None
        )
        if ref_syllabus is None:
            continue
        refs.append(
            matching.Reference(
                course_id=course.id,
                code=course.code,
                title=course.title,
                credits=course.credits,
                level=course.level,
                syllabus_id=ref_syllabus.id,
                text=ref_syllabus.raw_text,
                # 학과가 과목 CSV로 정한 필수 개념이 먼저, 없으면 기준 강의계획서 청크의 개념
                concepts=list(course.concepts or []) or [c.concept for c in concepts.get(course.id, [])],
                department=course.department_name or "",
            )
        )
    return refs


def _input_hash(prompt_version: str, model: str, prompt: str) -> str:
    key = f"{prompt_version}\n{scoring.RULES_VERSION}\n{model}\n{prompt}"
    return hashlib.sha256(key.encode()).hexdigest()


@dataclass
class Judged:
    """AI 비교 출력에 근거 검증과 추천 규칙(services/scoring.py)을 적용한 결과 (DB에 저장하기 전)."""

    scored: list[tuple[scoring.Score, CandidateResult]]  # 순위가 높은 후보부터 (scoring.rank)
    spans: list[matching.VerifiedSpan]
    counts: evidence.QuoteCounts
    recommendation: str
    confidence: str
    candidate_course_id: int | None


def judge(
    output: EvaluationOutput,
    refs: list[matching.Reference],
    student_text: str,
    syllabus_id: int,
    extraction: SyllabusExtraction,
) -> Judged:
    """AI 출력 → 후보 점수와 추천. 분석(evaluate_syllabus)과 비교 실험(baseline_comparison)이 같은 규칙을 쓴다.
    refs는 가까운 과목부터(ai/candidates.nearest). 이 순서가 후보 순위가 된다."""
    sparse = scoring.is_sparse(len(extraction.weekly_topics), len(extraction.learning_outcomes))
    refs_by_code = {r.code.lower(): r for r in refs}
    non_teaching = evidence.non_teaching_regions(
        student_text, extraction.prerequisites + extraction.textbooks, extraction.learning_outcomes
    )
    counts = evidence.QuoteCounts()
    spans: list[matching.VerifiedSpan] = []
    scored: list[tuple[scoring.Score, CandidateResult]] = []
    for judgment in output.candidates[: candidates.MAX_COMPARED]:
        ref = refs_by_code.get(judgment.course_code.strip().lower())
        if ref is None:
            continue
        concepts, found = matching.concept_results(judgment, ref, student_text, syllabus_id, non_teaching, counts)
        for c in concepts:
            c.coverage = scoring.apply_verification(c.status, c.coverage, c.verified)
            scoring.apply_depth(c)
        spans += found
        score = scoring.score_candidate(
            concepts, judgment.level, sparse_document=sparse, elective_eligible=output.elective_eligible
        )
        result = CandidateResult(
            course_id=ref.course_id,
            course_code=ref.code,
            course_title=ref.title,
            credits=ref.credits,
            level=judgment.level,
            level_note=judgment.level_note,
            summary=judgment.summary,
            level_note_en=judgment.level_note_en,
            summary_en=judgment.summary_en,
            coverage=score.coverage,
            concepts=concepts,
            review_items=matching.review_item_results(judgment, ref, student_text),
        )
        scored.append((score, result))
    nearness = {ref.code: i for i, ref in enumerate(refs)}
    scored.sort(key=lambda pair: scoring.rank(pair[0], nearness[pair[1].course_code]))

    if scored:
        best_score, best = scored[0]
        # 커버리지가 낮으면 특정 과목으로 억지 매핑하지 않는다 (선택 인정·불인정만 추천).
        # 정보 부족이면 판단 대상 후보로 남겨 무엇을 보완할지 보여준다.
        keep = best_score.coverage >= scoring.ELECTIVE_MIN or best_score.recommendation == Recommendation.INSUFFICIENT
        return Judged(
            scored,
            spans,
            counts,
            best_score.recommendation,
            best_score.confidence,
            best.course_id if keep else None,
        )
    if sparse:
        return Judged(scored, spans, counts, Recommendation.INSUFFICIENT, "low", None)
    recommendation = Recommendation.ELECTIVE if output.elective_eligible else Recommendation.NONE
    return Judged(scored, spans, counts, recommendation, "medium", None)


def evaluate_syllabus(session: Session, syllabus_id: int, *, llm: LLMClient) -> CourseEvaluation | None:
    student = syllabus_repo.get(session, syllabus_id)
    if student is None or student.transfer_request_id is None or student.status != SyllabusStatus.READY:
        return None
    request = request_repo.get(session, student.transfer_request_id)
    extraction = SyllabusExtraction.from_stored(student.extracted_json)
    if request is None or extraction is None:
        return None

    # worker 재시작으로 끊겼다가 다시 넘어온 작업이면 이전의 '분석 중' 행을 닫는다 (화면이 분석 중으로 남지 않게)
    for stale in evaluation_repo.running_for_syllabus(session, student.id):
        stale.status = EvaluationStatus.FAILED
        stale.error_message = INTERRUPTED
    before = evaluation_repo.latest_for_syllabus(session, student.id)
    # AI를 부르기 전에 '분석 중' 행을 먼저 저장한다. 그래야 학생 화면이 계속 새로 고치고, 도중에 멈춰도 실패로 표시된다
    evaluation = CourseEvaluation(
        transfer_request_id=request.id, syllabus_id=student.id, status=EvaluationStatus.RUNNING
    )
    evaluation_repo.add(session, evaluation)
    # 심사 중 보완 자료로 다시 분석하면 담당 교수 배정을 새 결과로 이어 준다 (FR-22)
    if before is not None and decision_repo.for_evaluation(session, before.id) is None:
        evaluation_repo.carry_assignment(session, before.id, evaluation.id)
    session.commit()

    refs = _nearest_references(session, student, request.target_institution, extraction, llm)
    prompt, prompt_version = matching.build_prompt(
        request.target_institution.name, refs, student.credits, student.raw_text
    )
    input_hash = _input_hash(prompt_version, llm.model, prompt)
    evaluation.prompt_version, evaluation.input_hash = prompt_version, input_hash
    session.commit()

    previous = evaluation_repo.find_by_input_hash(session, input_hash)
    if previous is not None and previous.id != evaluation.id:
        _copy_result(session, previous, evaluation)
        session.commit()
        _assign_if_submitted(session, request)
        return evaluation

    try:
        result = matching.compare(llm, prompt)
    except LLMError as exc:
        jobs.note_error(exc)  # 작업 기록에 오류 종류를 남긴다 (리뷰 v3 P1-3)
        evaluation.status = EvaluationStatus.FAILED
        evaluation.error_message = (
            NOT_CONFIGURED
            if _not_configured(exc)
            else N_("AI 분석에 실패했어요. 잠시 뒤 같은 파일을 다시 올리면 다시 분석해요.")
        )
        session.commit()
        logger.warning("evaluation failed", extra={"syllabus_id": syllabus_id, "error": type(exc).__name__})
        return evaluation

    output = result.output
    judged = judge(output, refs, student.raw_text, student.id, extraction)
    scored, counts, spans = judged.scored, judged.counts, judged.spans

    warnings: list[str] = []
    warnings_en: list[str] = []  # AI가 쓴 경고만 영어를 함께 둔다. 고정 문구는 ""(화면에서 번역)
    summary_en = ""
    evaluation.candidate_course_id = judged.candidate_course_id
    evaluation.recommendation = judged.recommendation
    evaluation.confidence = judged.confidence
    if scored:
        best_score, best = scored[0]
        if best.level == "lower":
            warnings.append(
                best.level_note or N_("{code}보다 낮은 수준의 과목으로 판단돼요.").format(code=best.course_code)
            )
            warnings_en.append(best.level_note_en if best.level_note else "")
        if student.credits is not None and student.credits < best.credits:
            warnings_en.append("")
            warnings.append(
                N_(
                    "전적 과목 {credits}학점이 {code}의 {target}학점보다 적어요. 학점 차이만큼 부분 인정될 수 있어요."
                ).format(credits=f"{student.credits:g}", code=best.course_code, target=f"{best.credits:g}")
            )
        evaluation.coverage = round(best_score.coverage, 3)
        evaluation.level_flag = best.level
        evaluation.summary = best.summary
        summary_en = best.summary_en
        missing_concepts = best_score.missing_concepts
    else:
        evaluation.summary = output.no_match_reason
        summary_en = output.no_match_reason_en
        missing_concepts = []
    hidden = _hidden_of(student.injection_flags)
    if len(hidden) < len(student.injection_flags or []):
        warnings.append(N_("판정을 유도하는 의심 문구가 있어 해당 줄을 분석에서 제외했어요."))
        warnings_en.append("")
    if hidden:
        warnings.append(N_("사람 눈에 보이지 않게 숨긴 글자(투명·흰 글씨·아주 작은 글씨)가 있어 분석에서 제외했어요."))
        warnings_en.append("")

    missing_materials = output.missing_materials or (
        DEFAULT_MISSING_MATERIALS if evaluation.recommendation == Recommendation.INSUFFICIENT else []
    )
    evaluation.coverage_json = EvaluationResult(
        candidates=[c for _, c in scored],
        missing_fields=extraction.missing_fields(),
        missing_concepts=missing_concepts,
        missing_materials=missing_materials,
        warnings=warnings,
        no_match_reason=output.no_match_reason,
        injection_flags=student.injection_flags or [],
        summary_en=summary_en,
        no_match_reason_en=output.no_match_reason_en,
        # 영어 목록은 한국어와 개수가 같을 때만 쓴다 (기본 목록일 때는 화면에서 번역)
        missing_materials_en=output.missing_materials_en
        if output.missing_materials and len(output.missing_materials_en) == len(output.missing_materials)
        else [],
        warnings_en=warnings_en,
    ).model_dump()
    evaluation.model = result.model
    evaluation.quotes_total = counts.total
    evaluation.quotes_unmatched = counts.unmatched
    evaluation.quotes_non_teaching = counts.non_teaching
    evaluation.status = EvaluationStatus.DONE
    evaluation_repo.add_spans(
        session,
        [
            EvidenceSpan(
                course_evaluation_id=evaluation.id,
                side=s.side,
                syllabus_id=s.syllabus_id,
                char_start=s.start,
                char_end=s.end,
                concept=s.concept,
                verified=True,
            )
            for s in spans
        ],
    )
    session.commit()
    _assign_if_submitted(session, request)
    return evaluation


def _assign_if_submitted(session: Session, request: TransferRequest) -> None:
    """이미 심사를 요청한 건이 (보완 자료 등으로) 다시 분석됐으면, 정보가 충분해진 과목을 학과 교수에게 배정한다."""
    if request.status != RequestStatus.SUBMITTED:
        return
    from backend.services import review  # review → decisions → appeals → student → analysis 순환을 피해 여기서

    review.assign_ready(session, request)


def _copy_result(session: Session, source: CourseEvaluation, target: CourseEvaluation) -> None:
    """같은 입력의 이전 결과를 그대로 재사용한다 (반복 실행 시 판정 동일, LLM 호출 없음)."""
    for attr in (
        "candidate_course_id",
        "recommendation",
        "confidence",
        "coverage",
        "level_flag",
        "coverage_json",
        "summary",
        "model",
    ):
        setattr(target, attr, getattr(source, attr))
    target.status = EvaluationStatus.DONE
    evaluation_repo.add_spans(
        session,
        [
            EvidenceSpan(
                course_evaluation_id=target.id,
                side=s.side,
                syllabus_id=s.syllabus_id if s.syllabus_id != source.syllabus_id else target.syllabus_id,
                char_start=s.char_start,
                char_end=s.char_end,
                concept=s.concept,
                verified=s.verified,
            )
            for s in evaluation_repo.spans_of(session, source.id)
        ],
    )


# ---------- 성적표 (FR-02) ----------


def _norm(value: str) -> str:
    return "".join(ch for ch in value.lower() if ch.isalnum())


def link_score(entry: TranscriptEntry, syllabus: Syllabus) -> float:
    if entry.code and syllabus.course_code and _norm(entry.code) == _norm(syllabus.course_code):
        return 1.0
    a, b = _norm(entry.title), _norm(syllabus.course_title)
    if not a or not b:
        return 0.0
    return round(SequenceMatcher(None, a, b).ratio(), 3)


def relink_transcript(session: Session, request_id: int) -> None:
    """확인되지 않은 성적표 줄을 가장 비슷한 강의계획서에 연결한다. 불확실하면 학생 확인을 기다린다."""
    syllabi = [s for s in syllabus_repo.of_request(session, request_id) if s.status == SyllabusStatus.READY]
    for entry in request_repo.transcript_entries(session, request_id):
        if entry.link_confirmed or not syllabi:
            continue
        best = max(syllabi, key=lambda s: link_score(entry, s))
        score = link_score(entry, best)
        entry.syllabus_id = best.id if score >= 0.5 else None
        entry.link_score = score
        entry.link_confirmed = score >= AUTO_LINK_SCORE
    session.commit()
    request = request_repo.get(session, request_id)
    if request is not None:
        from backend.services import review  # 순환 import를 피해 여기서 불러온다

        review.release_grade_failed(session, request)


# 계정 성적표를 읽지 못했을 때 (학생 성적표 화면에 표시)
TRANSCRIPT_FAILED = N_("성적표를 읽지 못했어요. 글자가 잘 보이는 PDF나 사진으로 다시 올려 주세요.")


def copy_account_transcript(session: Session, transcript: StudentTranscript | None, request: TransferRequest) -> bool:
    """계정 성적표의 과목 목록을 아직 제출하지 않은 요청에 복사한다 (기존 목록은 바꾼다). 복사했으면 True.
    연결은 relink_transcript가 강의계획서 분석이 끝날 때마다 다시 맞춘다."""
    if transcript is None or transcript.status != TranscriptStatus.READY or request.status != RequestStatus.DRAFT:
        return False
    request_repo.replace_transcript_entries(
        session,
        request.id,
        [
            TranscriptEntry(
                transfer_request_id=request.id,
                title=str(line.get("title") or "")[:255],
                code=line.get("code") or None,
                credits=line.get("credits"),
                grade=line.get("grade") or None,
                term=line.get("term") or None,
            )
            for line in transcript.lines or []
        ],
    )
    request.transcript_masked_name = transcript.masked_name
    request.transcript_copied_at = utcnow()
    return True


def process_student_transcript(session: Session, student_id: int, *, llm: LLMClient, storage: ObjectStorage) -> None:
    """학생 계정 성적표: 이름·학번을 가리고 과목 줄을 뽑아 저장한 뒤, 아직 제출하지 않은 요청에 복사해 연결한다."""
    transcript = transcript_repo.for_student(session, student_id)
    if transcript is None or not transcript.file_key:
        return
    try:
        filename = transcript.file_key.rsplit("/", 1)[-1]
        text = document_to_text(llm, storage.get(transcript.file_key), filename).text
        masked = mask_pii(text)
        result = llm.parse(
            load_prompt("transcript").render(transcript=injection.sanitize(masked.text, injection.detect(masked.text))),
            TranscriptExtraction,
            effort="low",
        )
    except LLMError as exc:
        jobs.note_error(exc)  # 작업 기록에 오류 종류를 남긴다 (리뷰 v3 P1-3)
        session.rollback()
        transcript.status = TranscriptStatus.FAILED
        transcript.error_message = NOT_CONFIGURED if _not_configured(exc) else TRANSCRIPT_FAILED
        session.commit()
        raise
    transcript.masked_name = masked.masked_name
    transcript.lines = [
        {
            "title": line.title[:255],
            "code": (line.code or None) and line.code[:50],
            "credits": line.credits,
            "grade": (line.grade or None) and line.grade[:10],
            "term": (line.term or None) and line.term[:50],
        }
        for line in result.output.entries
    ]
    transcript.status = TranscriptStatus.READY
    transcript.error_message = None
    # 성적이 C 이상인 과목마다 요청을 만들고(과목 요청), 예전처럼 직접 만든 초안에는 과목 목록을 복사한다
    from backend.services import student as student_service  # student → analysis 순환을 피해 여기서

    student = user_repo.get_by_id(session, student_id)
    if student is not None:
        student_service.sync_course_requests(session, student, transcript)
    drafts = [
        r for r in request_repo.drafts_of_student(session, student_id) if not r.transcript_file_key and not r.course_key
    ]
    for request in drafts:
        copy_account_transcript(session, transcript, request)
    session.commit()
    for request in drafts:
        relink_transcript(session, request.id)


def mark_transcript_stopped(session: Session, student_id: int) -> None:
    """시간 제한이나 예상하지 못한 오류로 멈춘 성적표 읽기: 다시 올릴 수 있게 실패로 표시한다."""
    session.rollback()
    transcript = transcript_repo.for_student(session, student_id)
    if transcript is not None and transcript.status == TranscriptStatus.PROCESSING:
        transcript.status = TranscriptStatus.FAILED
        transcript.error_message = TRANSCRIPT_FAILED
        session.commit()
        logger.warning("transcript processing stopped", extra={"student_id": student_id})
