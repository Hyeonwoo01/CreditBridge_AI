"""실제 대학이 공개한 인정 결정을 정답으로 쓰는 정확도 비교 (scripts/compare_accuracy.py).

같은 강의계획서와 같은 후보 과목을 여러 LLM(프롬프트 하나, ai/accuracy.py)과 우리 분석(analysis.judge)에 넣고,
대상 대학이 실제로 내린 결정과 얼마나 같은지 본다. 교수가 우리 추천을 보고 내린 판정이 아니라서 어느 쪽에도
유리하지 않은 정답이다.

정답의 종류
- direct: 대상 대학이 특정 과목으로 인정한 적이 있다. 여러 과목으로 인정했으면 그중 하나를 답하면 맞은 것으로 본다.
- elective: 교류 학점용 번호로만 인정했다. 같은 과목이 있어도 학생 전공 때문에 이렇게 줄 때가 있어 참고로만 본다.
공개 목록에는 인정한 결과만 있어서 '불인정'을 맞히는지는 잴 수 없다.

조건
- 후보 과목은 우리가 고른 것(ai/candidates.py)을 모두에게 똑같이 준다. 정답 과목이 후보에서 빠지면 우리 분석은 그대로
  틀리게 두고, 다른 LLM에는 정답 학과의 과목을 더해서 준다 (우리 실수로 다른 쪽이 손해 보지 않게).
- 후보는 과목 목록에 적힌 순서로 준다. 정답이 늘 앞에 오면 점수가 부풀려지므로 목록은 과목 코드 순이어야 한다.
- 필수 개념은 원래 학과가 정한다. 여기서는 우리 분석과 같은 모델이 대상 대학 자료만 보고 뽑은 목록을 쓴다.
- 모든 방식이 답한 과목만 비교한다.

DB를 쓰지 않는다. AI의 답은 Store에 남겨 두어, 끊겼다 다시 돌리거나 채점만 고칠 때 같은 질문을 다시 하지 않는다.
"""

import hashlib
import logging
import math
import re
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from backend.ai import accuracy, candidates, evidence, llm_client, matching
from backend.ai.extraction import extract_syllabus
from backend.ai.llm_client import LLMClient
from backend.errors import LLMError, LLMNotConfiguredError
from backend.schemas.evaluation import EvaluationOutput
from backend.schemas.extraction import SyllabusExtraction
from backend.services import analysis
from backend.services.baseline_comparison import missing_words

logger = logging.getLogger(__name__)

MAX_CONCEPTS = 8


class Store(Protocol):
    """AI의 답을 남기는 곳 (스크립트는 파일, 테스트는 dict)."""

    def get(self, key: str) -> dict[str, Any] | None: ...

    def put(self, key: str, value: dict[str, Any]) -> None: ...


@dataclass
class Course:
    """대상 대학 과목 하나: 공식 과목 설명과 공개 강의계획서 원문."""

    code: str
    title: str
    credits: float
    department: str
    level: str
    description: str
    syllabus: str

    @property
    def department_name(self) -> str:
        return self.department


@dataclass(frozen=True)
class Case:
    """출신 대학 과목 하나와 대상 대학의 공개된 결정."""

    id: str
    title: str
    kind: Literal["direct", "elective"]
    accept: list[str]  # direct면 정답 과목 코드(하나라도 맞으면 됨), elective면 교류 학점용 번호
    credits: float | None
    text: str


@dataclass(frozen=True)
class System:
    name: str
    llm: LLMClient
    ours: bool = False


@dataclass(frozen=True)
class Item:
    """물어볼 준비가 끝난 과목."""

    case: Case
    extraction: SyllabusExtraction
    ours: list[matching.Reference]  # 우리가 고른 후보
    plain: list[matching.Reference]  # 다른 LLM에 주는 후보 (정답이 빠졌으면 정답 학과의 과목을 더한 것)

    @property
    def filter_hit(self) -> bool:
        return self.case.kind == "elective" or bool({r.code for r in self.ours} & set(self.case.accept))


@dataclass(frozen=True)
class Answer:
    course: str  # 가장 가깝다고 답한 과목, 없으면 ""
    result: str  # direct | elective | none | insufficient
    quotes: int  # 화면에 나가는 인용 수
    invented: int  # 그중 원문에 없는 낱말이 든 것


@dataclass
class Score:
    """한 방식의 채점. 목록은 비교 대상 과목 순서대로라 방식끼리 짝지어 볼 수 있다."""

    name: str
    found: list[bool] = field(default_factory=list)  # direct 과목: 정답 과목을 골랐는가
    exact: list[bool] = field(default_factory=list)  # direct 과목: 정답 과목을 골라 직접 인정까지 추천했는가
    held: int = 0  # direct 과목 중 정보 부족으로 보류
    elective: int = 0  # elective 과목 수
    over: int = 0  # 그중 특정 과목으로 직접 인정하라고 답한 수
    quotes: int = 0
    invented: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class Report:
    scores: list[Score]
    items: list[Item]  # 모든 방식이 답해 비교에 쓴 과목
    answers: dict[tuple[str, str], Answer]  # (방식, 과목) → 답
    failed: int  # 한 방식이라도 답하지 못해 뺀 과목


def _key(*parts: str) -> str:
    return "-".join(parts[:-1]) + "-" + hashlib.sha256(parts[-1].encode()).hexdigest()[:16]


def _saved[T](store: Store, key: str, ask: Callable[[], T], dump: Callable[[T], Any]) -> dict[str, Any]:
    """남겨 둔 답이 있으면 그것을, 없으면 새로 묻고 쓴 토큰과 함께 남긴다."""
    if (saved := store.get(key)) is not None:
        return saved
    llm_client.start_usage()
    try:
        output = ask()
    finally:
        used = llm_client.take_usage()
    value = {
        "output": dump(output),
        "tokens": [sum(u.input_tokens for u in used), sum(u.output_tokens for u in used)],
    }
    store.put(key, value)
    return value


def _extract(llm: LLMClient, store: Store, name: str, text: str) -> SyllabusExtraction:
    saved = _saved(
        store,
        _key("extract", llm.model, name, text),
        lambda: extract_syllabus(llm, text).output,
        lambda o: o.model_dump(),
    )
    return SyllabusExtraction.model_validate(saved["output"])


def course_text(course: Course, fields: SyllabusExtraction) -> str:
    """기준 강의계획서: 공식 과목 설명과, 공개 강의계획서에 그대로 적힌 학습 목표·주차 주제 (학칙·연락처는 뺀다)."""

    def written(item: str) -> bool:
        return bool(item.strip()) and evidence.locate(course.syllabus, item) is not None

    outcomes = [f"- {o.strip()}" for o in fields.learning_outcomes if written(o)]
    topics = [f"{w.label}: {w.topic}".strip(": ") for w in fields.weekly_topics if written(w.topic)]
    parts = [f"{course.code} {course.title}", course.description]
    if outcomes:
        parts += ["Learning outcomes", *outcomes]
    if topics:
        parts += ["Schedule", *topics]
    return "\n".join(p for p in parts if p)


def prepare_course(llm: LLMClient, store: Store, institution: str, course: Course, number: int) -> matching.Reference:
    """대상 과목 → 비교에 쓸 기준 강의계획서와 필수 개념. 출신 대학 자료는 쓰지 않는다."""
    text = course_text(course, _extract(llm, store, course.code, course.syllabus))
    saved = _saved(
        store,
        _key("concepts", llm.model, course.code, text),
        lambda: accuracy.required_concepts(llm, institution, text).output,
        lambda o: o.model_dump(),
    )
    concepts = list(dict.fromkeys(c.strip() for c in saved["output"]["concepts"] if c.strip()))[:MAX_CONCEPTS]
    return matching.Reference(
        number, course.code, course.title, course.credits, course.level, number, text, concepts, course.department
    )


def prepare_case(
    llm: LLMClient,
    store: Store,
    institution: str,
    case: Case,
    courses: Sequence[Course],
    refs: dict[str, matching.Reference],
    departments: Sequence[str],
) -> Item | None:
    """출신 과목 → 후보까지 고른 Item. 비교할 후보가 하나도 없는 elective 과목은 뺀다(None).

    departments는 대상 대학의 모든 학과 이름. 운영과 똑같이 AI가 여기서 후보 학과를 고른다."""
    extraction = _extract(llm, store, case.id, case.text)
    prompt = candidates.department_prompt(institution, departments, extraction)
    chosen = _saved(
        store,
        _key("departments", llm.model, case.id, prompt),
        lambda: candidates.choose_departments(llm, prompt, departments),
        lambda names: names,
    )["output"]
    usable = [c for c in courses if c.code in refs]
    ours = [refs[c.code] for c in candidates.select(usable, extraction.disciplines, chosen)]
    plain = ours
    picked = {r.code for r in ours}
    if case.kind == "direct" and not picked & set(case.accept):
        right = {c.department for c in usable if c.code in case.accept}
        plain = [refs[c.code] for c in usable if c.code in picked or c.department in right]
    return Item(case, extraction, ours, plain) if plain else None


def _normal(code: str) -> str:
    return "".join(code.split()).upper()


def _course_of(said: str, refs: Sequence[matching.Reference]) -> str:
    """답에 적힌 과목 코드. 띄어쓰기·대소문자가 다르거나 뒤에 과목명을 붙여 적어도 같은 과목으로 읽는다."""
    for ref in refs:
        code = r"\s*".join(map(re.escape, _normal(ref.code)))
        if re.match(rf"\s*{code}(?![A-Za-z0-9])", said, re.IGNORECASE):
            return _normal(ref.code)
    return _normal(said)


def _ask(system: System, store: Store, institution: str, item: Item) -> tuple[Answer, tuple[int, int]] | None:
    """한 방식에 과목 하나를 묻고 채점할 모양으로 바꾼다. AI 호출이 실패하면 None."""
    case, llm = item.case, system.llm
    refs = item.ours if system.ours else item.plain
    prompt = (
        matching.build_prompt(institution, refs, case.credits, case.text)[0]
        if system.ours
        else accuracy.closest_prompt(institution, refs, case.credits, case.text)
    )
    kind = "ours" if system.ours else "plain"
    try:
        saved = _saved(
            store,
            _key(kind, llm.model, case.id, prompt),
            lambda: (matching.compare(llm, prompt) if system.ours else accuracy.ask_closest(llm, prompt)).output,
            lambda o: o.model_dump(),
        )
    except LLMNotConfiguredError:
        raise
    except LLMError as exc:
        logger.warning("accuracy case failed", extra={"system": system.name, "error": type(exc).__name__})
        return None
    if system.ours:
        output = EvaluationOutput.model_validate(saved["output"])
        judged = analysis.judge(output, refs, case.text, 0, item.extraction)
        quotes = [e.text for _, c in judged.scored for k in c.concepts for e in k.source_evidence]
        course, result = judged.scored[0][1].course_code if judged.scored else "", judged.recommendation
    else:
        plain = accuracy.ClosestCourseOutput.model_validate(saved["output"])
        quotes = [q for q in plain.quotes if q.strip()]
        course, result = plain.course_code, plain.result
    invented = sum(
        evidence.locate(case.text, quote) is None and bool(missing_words(case.text, quote)) for quote in quotes
    )
    tokens = saved["tokens"]
    return Answer(_course_of(course, refs), str(result), len(quotes), invented), (tokens[0], tokens[1])


def run(
    systems: list[System],
    items: list[Item],
    store: Store,
    institution: str,
    workers: int = 6,
    progress: Callable[[int, int], None] | None = None,
) -> Report:
    jobs = [(system, item) for item in items for system in systems]
    replies: dict[tuple[str, str], tuple[Answer, tuple[int, int]]] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for done, ((system, item), reply) in enumerate(
            zip(jobs, pool.map(lambda job: _ask(job[0], store, institution, job[1]), jobs), strict=True), 1
        ):
            if reply is not None:
                replies[system.name, item.case.id] = reply
            if progress is not None:
                progress(done, len(jobs))
    used = [i for i in items if all((s.name, i.case.id) in replies for s in systems)]
    scores = []
    for system in systems:
        score = Score(system.name)
        for item in used:
            answer, tokens = replies[system.name, item.case.id]
            _add(score, item.case, answer)
            score.input_tokens += tokens[0]
            score.output_tokens += tokens[1]
        scores.append(score)
    return Report(scores, used, {key: answer for key, (answer, _) in replies.items()}, len(items) - len(used))


def _add(score: Score, case: Case, answer: Answer) -> None:
    if case.kind == "direct":
        found = answer.course in {_normal(code) for code in case.accept}
        score.found.append(found)
        score.exact.append(found and answer.result == "direct")
        score.held += answer.result == "insufficient"
    else:
        score.elective += 1
        score.over += answer.result == "direct"
    score.quotes += answer.quotes
    score.invented += answer.invented


def wilson(hits: int, total: int) -> tuple[float, float]:
    """비율의 95% 신뢰 구간 (과목이 적어도 0~1을 벗어나지 않는 Wilson 방식)."""
    if total == 0:
        return 0.0, 1.0
    z = 1.959964
    p, z2 = hits / total, z * z
    middle = (p + z2 / (2 * total)) / (1 + z2 / total)
    half = z * math.sqrt(p * (1 - p) / total + z2 / (4 * total * total)) / (1 + z2 / total)
    return max(0.0, middle - half), min(1.0, middle + half)


def paired(ours: list[bool], other: list[bool]) -> tuple[int, int, float]:
    """같은 과목을 짝지어 (우리만 맞음, 상대만 맞음, 우연히 이만큼 갈릴 확률). 확률은 McNemar 정확 검정(양쪽)."""
    only_ours = sum(a and not b for a, b in zip(ours, other, strict=True))
    only_other = sum(b and not a for a, b in zip(ours, other, strict=True))
    n = only_ours + only_other
    tail = sum(math.comb(n, k) for k in range(min(only_ours, only_other) + 1))
    return only_ours, only_other, min(1.0, 2 * tail / 2**n)
