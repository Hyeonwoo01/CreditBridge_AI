"""'그냥 LLM'과 우리 분석의 환각·오추천 비교 실험 (scripts/compare_baseline.py).

같은 강의계획서·같은 모델·같은 후보 과목으로 두 방식을 새로 돌린다.
- 그냥 LLM(ai/baseline.py): 프롬프트 하나. 답을 그대로 화면에 보여 준다고 본다.
- 우리 분석(analysis.judge): 개념별 비교 → 인용 원문 검증 → 고정 추천 규칙. 운영과 같은 코드.

재는 것
- 인용이 원문과 맞는가: 정답 라벨이 필요 없어 판정 전 과목도 쓴다. 두 방식의 학생 쪽 인용을 같은 검사(ai/evidence.py)로
  본다. 원문과 글자가 안 맞는 인용이 모두 환각은 아니라서 둘로 나눈다: 원문 어디에도 없는 낱말이 든 것(지어내거나 바꿔
  씀)과, 낱말은 모두 원문에 있는 것(떨어진 줄을 이어 붙이거나 표 기호를 뺌). 우리 분석은 검증 전(AI가 낸 그대로)과
  검증 뒤(화면에 나가는 것)를 나눠 센다. 검증 뒤가 0인 것은 걸러 내는 구조의 결과이고, 모델이 덜 지어냈는지는 검증 전
  숫자로 본다.
- 판단: 교수의 마지막 판정과 등급 비교. 교수가 우리 AI 추천을 보고 판정했으므로 우리 쪽에 유리하게 기울 수 있다.
- 일관성: 같은 문서를 여러 번(repeat) 넣었을 때 등급이 바뀌는지. 과목이 적을 때 우연을 줄이는 데도 쓴다.

DB에는 아무것도 저장하지 않는다. 집계에는 이름·과목·문서 내용이 없고, 과목별 결과(Detail)에만 강의계획서 문장이 있다.
"""

import logging
import re
import unicodedata
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from sqlalchemy.orm import Session

from backend.ai import baseline, evidence, llm_client, matching
from backend.ai.llm_client import LLMClient
from backend.errors import LLMError, LLMNotConfiguredError
from backend.models import Decision, Institution
from backend.models.enums import Confidence, Recommendation
from backend.repositories import catalog as catalog_repo
from backend.repositories import decisions as decision_repo
from backend.repositories import evaluations as evaluation_repo
from backend.schemas.baseline import BaselineOutput
from backend.schemas.evaluation import EvaluationOutput
from backend.schemas.extraction import SyllabusExtraction
from backend.schemas.results import CandidateResult
from backend.services import analysis
from backend.services.calibration import RANK

logger = logging.getLogger(__name__)

MIN_LABELED = 20  # 교수가 판정한 과목이 이보다 적으면 판단 비교는 참고로만 본다
_WORD = re.compile(r"[^\W_]+")


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def _squash(text: str) -> str:
    """띄어쓰기·줄 바꿈·문장부호를 모두 뺀 글자."""
    return "".join(_WORD.findall(_fold(text)))


def missing_words(text: str, quote: str) -> list[str]:
    """인용에는 있지만 원문 어디에도 없는 낱말. 비어 있으면 원문의 낱말을 이어 붙이거나 기호를 뺀 인용이다.
    띄어쓰기·줄 끝 하이픈·합자(ﬁ) 차이는 같은 낱말로 보고, 애매하면 '원문에 있음'으로 본다 (환각을 부풀리지 않게)."""
    source = _squash(text)
    return [w for w in dict.fromkeys(_WORD.findall(_fold(quote))) if w not in source]


def differs_only_in_spacing(text: str, quote: str) -> bool:
    """원문에 이어서 적혀 있고 띄어쓰기·줄 바꿈·기호만 다른 인용인가 (아니면 떨어진 곳을 이어 붙인 것)."""
    return _squash(quote) in _squash(text)


@dataclass(frozen=True)
class Case:
    syllabus_id: int
    evaluation_id: int
    text: str
    extraction: SyllabusExtraction
    refs: list[matching.Reference]
    baseline_prompt: str
    pipeline_prompt: str
    label: str | None = None  # 교수의 마지막 판정 (direct·elective·none), 판정 전이면 None
    label_course_id: int | None = None
    approved_as_is: bool = False  # 교수가 AI 추천을 그대로 승인
    past_result: str | None = None  # 판정할 때 교수가 본 AI 추천과 그때의 프롬프트 버전
    past_version: str | None = None


@dataclass
class QuoteTally:
    total: int = 0
    invented: int = 0  # 원문에 없는 낱말이 들어 있음 (지어내거나 바꿔 씀)
    stitched: int = 0  # 낱말은 모두 원문에 있지만 그대로 이어진 곳이 없음 (줄을 이어 붙이거나 표 기호를 뺌)
    non_teaching: int = 0  # 원문 그대로지만 선수과목·교재 칸이나 부정 문장
    runs_with_invented: int = 0

    def add(self, text: str, quotes: list[str], excluded: list[evidence.Span]) -> list[tuple[str, str]]:
        """인용을 세고, 그대로 쓸 수 없는 것을 (종류, 인용)으로 돌려준다. 종류는 이 클래스의 칸 이름."""
        flagged: list[tuple[str, str]] = []
        for quote in filter(str.strip, quotes):
            self.total += 1
            span = evidence.locate(text, quote)
            if span is None:
                flagged.append(("invented" if missing_words(text, quote) else "stitched", quote.strip()))
            elif not evidence.teaching_evidence(text, [span], excluded, context="baseline_comparison"):
                flagged.append(("non_teaching", quote.strip()))
        kinds = Counter(kind for kind, _ in flagged)
        self.invented += kinds["invented"]
        self.stitched += kinds["stitched"]
        self.non_teaching += kinds["non_teaching"]
        self.runs_with_invented += kinds["invented"] > 0
        return flagged


@dataclass
class Side:
    """한 방식의 집계."""

    raw: QuoteTally = field(default_factory=QuoteTally)  # AI가 낸 그대로
    shown: QuoteTally = field(default_factory=QuoteTally)  # 화면에 나가는 것
    unknown_courses: int = 0  # 후보 목록에 없는 과목 코드를 답한 수
    labeled: int = 0
    agreed: int = 0  # 등급이 교수 판정과 같음
    held: int = 0  # 정보 부족으로 보류 (교수 판정이 있는 과목 중)
    over: int = 0  # 교수보다 높은 등급을 추천 (오인정 위험)
    strong: int = 0  # 신뢰도 '상'으로 인정 추천
    strong_wrong: int = 0  # 그중 교수 판정과 다름
    wrong_course: int = 0  # 둘 다 직접 인정인데 대상 과목이 다름
    input_tokens: int = 0
    output_tokens: int = 0

    def judge(self, case: Case, result: str, confidence: str, course_id: int | None) -> None:
        if case.label is None:
            return
        self.labeled += 1
        if result == Recommendation.INSUFFICIENT:
            self.held += 1
            return
        agreed = result == case.label
        self.agreed += agreed
        self.over += RANK[Recommendation(result)] > RANK[Recommendation(case.label)]
        if confidence == Confidence.HIGH and result != Recommendation.NONE:
            self.strong += 1
            self.strong_wrong += not agreed
        if agreed and result == Recommendation.DIRECT:
            self.wrong_course += course_id != case.label_course_id


@dataclass
class Detail:
    """과목 하나를 되풀이한 결과. 인용(강의계획서 문장)이 들어 있어 --detail일 때만 출력한다."""

    case: Case
    baseline: list[str] = field(default_factory=list)  # 분석마다 나온 등급
    pipeline: list[str] = field(default_factory=list)
    flagged: Counter[tuple[str, str, str]] = field(
        default_factory=Counter
    )  # (방식, 종류, 그대로 쓸 수 없는 인용) → 횟수
    disagreed: CandidateResult | None = None  # 교수와 다른 추천이 처음 나왔을 때의 1순위 후보


@dataclass
class Comparison:
    model: str
    repeat: int = 1  # 과목마다 되풀이한 횟수
    details: list[Detail] = field(default_factory=list)  # 과목마다 하나
    baseline: Side = field(default_factory=Side)
    pipeline: Side = field(default_factory=Side)
    runs: int = 0  # 두 방식 모두 끝난 분석
    failed: int = 0  # 한쪽이라도 AI 호출이 실패해 둘 다 뺀 분석

    @property
    def labeled_courses(self) -> int:
        return sum(d.case.label is not None for d in self.details)

    @property
    def approved_as_is(self) -> int:
        return sum(d.case.approved_as_is for d in self.details)

    def changed(self, side: str) -> tuple[int, int]:
        """두 번 이상 분석한 과목 중 등급이 한 번이라도 달라진 과목 (달라진 수, 전체)."""
        results = [getattr(d, side) for d in self.details]
        repeated = [r for r in results if len(r) > 1]
        return sum(len(set(r)) > 1 for r in repeated), len(repeated)


def load_cases(session: Session, institution: Institution, limit: int) -> list[Case]:
    """교수 판정이 있는 과목부터, 그다음 최근 분석 순. 같은 문서는 한 번만 쓴다."""
    last: dict[int, Decision] = {}
    for decision, _, syllabus in decision_repo.all_for_institution(session, institution.id):
        last[syllabus.id] = decision  # 판정 순이라 이의 신청 재판정이 이전 판정을 덮는다
    rows = evaluation_repo.latest_done_for_institution(session, institution.id)
    rows.sort(key=lambda row: row[1].id not in last)
    cases: list[Case] = []
    seen: set[str] = set()
    for evaluation, syllabus in rows:
        extraction = SyllabusExtraction.from_stored(syllabus.extracted_json)
        if extraction is None or syllabus.content_hash in seen:
            continue
        final = last.get(syllabus.id)
        if final is not None and len((final.course_snapshot or {}).get("sources") or []) > 1:
            final = None  # 여러 과목을 합쳐 인정한 판정은 이 과목 하나의 정답이 아니다
        refs = analysis.references(session, institution.id, extraction, analysis.saved_departments(syllabus))
        seen.add(syllabus.content_hash)
        past = (final.ai_recommendation_snapshot or {}) if final else {}
        cases.append(
            Case(
                syllabus_id=syllabus.id,
                evaluation_id=evaluation.id,
                text=syllabus.raw_text,
                extraction=extraction,
                refs=refs,
                baseline_prompt=baseline.build_prompt(institution.name, refs, syllabus.credits, syllabus.raw_text),
                pipeline_prompt=matching.build_prompt(institution.name, refs, syllabus.credits, syllabus.raw_text)[0],
                label=final.result if final else None,
                label_course_id=final.target_course_id if final else None,
                approved_as_is=final is not None and final.action == "approve",
                past_result=past.get("recommendation"),
                past_version=past.get("prompt_version"),
            )
        )
        if len(cases) >= limit:
            break
    return cases


@dataclass
class _Answers:
    baseline: BaselineOutput
    pipeline: EvaluationOutput
    baseline_tokens: tuple[int, int]
    pipeline_tokens: tuple[int, int]


def _tokens() -> tuple[int, int]:
    used = llm_client.take_usage()
    return sum(u.input_tokens for u in used), sum(u.output_tokens for u in used)


def _ask(llm: LLMClient, case: Case) -> _Answers | None:
    """과목 하나에 두 방식을 묻는다 (작업 스레드에서 실행, DB를 쓰지 않는다). 한쪽이라도 실패하면 None."""
    try:
        llm_client.start_usage()
        plain = baseline.ask(llm, case.baseline_prompt).output
        plain_tokens = _tokens()
        llm_client.start_usage()
        ours = matching.compare(llm, case.pipeline_prompt).output
        return _Answers(plain, ours, plain_tokens, _tokens())
    except LLMNotConfiguredError:
        raise
    except LLMError as exc:
        logger.warning("comparison case failed", extra={"syllabus_id": case.syllabus_id, "error": type(exc).__name__})
        return None
    finally:
        llm_client.take_usage()


def _tally(out: Comparison, detail: Detail, answers: _Answers) -> None:
    case = detail.case
    fields = case.extraction
    excluded = evidence.non_teaching_regions(
        case.text, fields.prerequisites + fields.textbooks, fields.learning_outcomes
    )
    codes = {r.code.strip().lower(): r.course_id for r in case.refs}

    plain, side = answers.baseline, out.baseline
    detail.flagged.update(("baseline", *f) for f in side.raw.add(case.text, plain.quotes, excluded))
    side.shown.add(case.text, plain.quotes, excluded)
    code = plain.course_code.strip().lower()
    side.unknown_courses += bool(code) and code not in codes
    side.judge(case, plain.result, plain.confidence, codes.get(code))
    side.input_tokens += answers.baseline_tokens[0]
    side.output_tokens += answers.baseline_tokens[1]
    detail.baseline.append(plain.result)

    side = out.pipeline
    judgments = answers.pipeline.candidates
    raw = [q for j in judgments for c in j.concepts for q in c.source_quotes]
    detail.flagged.update(("pipeline", *f) for f in side.raw.add(case.text, raw, excluded))
    side.unknown_courses += any(j.course_code.strip().lower() not in codes for j in judgments)
    judged = analysis.judge(answers.pipeline, case.refs, case.text, case.syllabus_id, case.extraction)
    shown = [e.text for _, candidate in judged.scored for c in candidate.concepts for e in c.source_evidence]
    side.shown.add(case.text, shown, excluded)
    side.judge(case, judged.recommendation, judged.confidence, judged.candidate_course_id)
    side.input_tokens += answers.pipeline_tokens[0]
    side.output_tokens += answers.pipeline_tokens[1]
    detail.pipeline.append(judged.recommendation)
    if case.label not in (None, judged.recommendation) and detail.disagreed is None and judged.scored:
        detail.disagreed = judged.scored[0][1]


def run(
    llm: LLMClient,
    cases: list[Case],
    workers: int = 6,
    repeat: int = 1,
    progress: Callable[[int, int], None] | None = None,
) -> Comparison:
    out = Comparison(model=llm.model, repeat=repeat, details=[Detail(c) for c in cases])
    jobs = out.details * repeat  # 한 바퀴씩 되풀이한다
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for done, (detail, answers) in enumerate(
            zip(jobs, pool.map(lambda d: _ask(llm, d.case), jobs), strict=True), 1
        ):
            if answers is None:
                out.failed += 1
            else:
                out.runs += 1
                _tally(out, detail, answers)
            if progress is not None:
                progress(done, len(jobs))
    return out


def target_institution(session: Session, name: str) -> Institution | None:
    return catalog_repo.target_institution_by_name(session, name)
