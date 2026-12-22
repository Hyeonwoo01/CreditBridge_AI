"""후보 과목 선정 (FR-05): 대상 대학 과목 중 개념을 비교할 과목(최대 3개)과 가까운 순서를 AI가 정한다.

1. 훑어보기(shortlist): 과목명 목록에서 비교할 만한 과목을 최대 12개 고른다. 과목이 아주 많은 대학은 학과부터 좁힌다.
2. 가까운 순서(nearest): 고른 과목의 기준 강의계획서를 읽고 "어느 과목인가"만 물어 최대 3개를 가까운 순서로 정한다.

"얼마나 겹치나"는 이 3개만 matching.py가 비교한다. 두 물음을 한 번에 하면 개념이 많이 겹치는 옆 과목이 정답 과목을
앞서기 쉬워 나눴다 (docs/accuracy.md 9절). MVP는 임베딩을 쓰지 않는다. AI가 고르지 못했을 때만 강의계획서의 분야 이름과
학과 이름의 낱말을 맞춘다.
"""

import json
import re
from collections.abc import Callable, Sequence
from typing import Protocol

from backend.ai import injection
from backend.ai.llm_client import LLMClient
from backend.ai.matching import Reference
from backend.ai.prompts_loader import load_prompt
from backend.schemas.candidate_choice import ClosestCourses, CourseShortlist, DepartmentChoice
from backend.schemas.extraction import SyllabusExtraction

MAX_TITLES = 800  # 한 번에 보여 주는 과목명 수. 대상 과목이 더 많으면 학과부터 고른다
MAX_DEPARTMENTS = 6
MAX_SHORTLIST = 12  # 기준 강의계획서를 읽고 견줄 과목 수
MAX_COMPARED = 3  # 개념을 하나씩 비교할 과목 수 (교수 화면에 나가는 후보)
MAX_TOPICS = 40  # 학과·과목명을 고를 때 보여 주는 주차 주제·학습 목표 수
_STOP = {"and", "of", "the", "for", "in", "studies", "department"}
_SYNONYMS = {
    "math": "mathematics",
    "maths": "mathematics",
    "cs": "computer science",
    "computing": "computer science",
    "informatics": "computer science",
    "software": "computer science",
    "physical": "physics",
    "writing": "english",
    "composition": "english",
}
# 추출 프롬프트는 분야를 영어로 쓰게 하지만, 한국어로 돌아와도 후보를 찾도록 흔한 학과명을 옮긴다
_KOREAN = {
    "수학": "mathematics",
    "응용수학": "mathematics",
    "통계": "statistics",
    "컴퓨터": "computer science",
    "컴퓨터공학": "computer science",
    "컴퓨터과학": "computer science",
    "전산": "computer science",
    "소프트웨어": "computer science",
    "물리": "physics",
    "화학": "chemistry",
    "생물": "biology",
    "생명과학": "biology",
    "역사": "history",
    "사학": "history",
    "한국사": "korean history",
    "영어": "english",
    "영문": "english",
    "글쓰기": "english",
    "경영": "business",
    "경제": "economics",
}


class CourseLike(Protocol):
    code: str
    title: str

    @property
    def department_name(self) -> str: ...


# 후보를 고르는 물음 하나: (단계, 프롬프트, AI에게 묻는 함수) → 고른 이름들. 답을 저장해 두고 다시 쓰는 일과 실패 처리는
# 부르는 쪽이 한다 (분석은 DB, 정확도 비교는 파일)
Once = Callable[[str, str, Callable[[], list[str]]], list[str]]


def _korean(word: str) -> str:
    """'물리학과'·'수학과'처럼 학과 접미사가 붙어도 같은 분야로 옮긴다. 모르는 낱말은 그대로 둔다."""
    for stem in (word, word.removesuffix("학과"), word.removesuffix("과"), word.removesuffix("학")):
        if stem in _KOREAN:
            return _KOREAN[stem]
    return word


def _tokens(name: str) -> set[str]:
    text = name.lower()
    words = [_korean(w) if not w.isascii() else w for w in re.findall(r"[a-z]+|[가-힣]+", text)]
    expanded = " ".join(_SYNONYMS.get(w, w) for w in " ".join(words).split())
    return {w for w in expanded.split() if w not in _STOP}


def matches(discipline: str, department: str) -> bool:
    """분야명과 학과명이 같은 학문을 가리키는지: 한쪽 단어가 다른 쪽에 모두 포함되면 같다고 본다."""
    a, b = _tokens(discipline), _tokens(department)
    return bool(a and b) and (a <= b or b <= a)


def _course_summary(extraction: SyllabusExtraction) -> str:
    """강의계획서 원문 대신 추출해 둔 제목·분야·주제만, 의심 문구 줄은 빼고 넣는다."""
    topics = [w.topic for w in extraction.weekly_topics] + extraction.learning_outcomes
    course = [f"Title: {extraction.course_title}", f"Field: {', '.join(extraction.disciplines)}", "Topics:"]
    course += [f"- {t.strip()[:200]}" for t in topics[:MAX_TOPICS] if t.strip()]
    text = "\n".join(course)
    return injection.sanitize(text, injection.detect(text))


def department_prompt(target_institution: str, names: Sequence[str], extraction: SyllabusExtraction) -> str:
    return load_prompt("departments").render(
        target_institution=target_institution,
        limit=str(MAX_DEPARTMENTS),
        departments="\n".join(names),
        course=_course_summary(extraction),
    )


def choose_departments(llm: LLMClient, prompt: str, names: Sequence[str]) -> list[str]:
    """AI가 고른 학과 (가능성이 높은 순). 목록에 없는 이름은 버린다."""
    known = {name.strip().casefold(): name for name in names}
    answer = llm.parse(prompt, DepartmentChoice, effort="low").output.departments
    picked = [known[a.strip().casefold()] for a in answer if a.strip().casefold() in known]
    return list(dict.fromkeys(picked))[:MAX_DEPARTMENTS]


def shortlist_prompt(target_institution: str, courses: Sequence[CourseLike], extraction: SyllabusExtraction) -> str:
    groups: dict[str, list[str]] = {}
    for course in courses:
        groups.setdefault(course.department_name, []).append(f"{course.code} | {course.title}")
    return load_prompt("shortlist").render(
        target_institution=target_institution,
        limit=str(MAX_SHORTLIST),
        courses="\n".join(line for name, titles in groups.items() for line in (f"## {name}", *titles)),
        course=_course_summary(extraction),
    )


def find_code(said: str, codes: Sequence[str]) -> str | None:
    """AI가 답한 과목 코드. 띄어쓰기·대소문자가 다르거나 뒤에 과목명을 붙여 적어도 같은 과목으로 읽는다."""
    if said.strip() in codes:
        return said.strip()
    for code in codes:
        spelled = r"\s*".join(map(re.escape, "".join(code.split())))
        if spelled and re.match(rf"\s*{spelled}(?![A-Za-z0-9])", said, re.IGNORECASE):
            return code
    return None


def _known_codes(answers: Sequence[str], codes: Sequence[str], limit: int) -> list[str]:
    found = (find_code(answer, codes) for answer in answers)
    return list(dict.fromkeys(code for code in found if code))[:limit]


def choose_shortlist(llm: LLMClient, prompt: str, codes: Sequence[str]) -> list[str]:
    """과목명만 보고 고른 비교할 만한 과목의 코드 (가능성이 높은 순)."""
    answer = llm.parse(prompt, CourseShortlist, effort="medium").output.course_codes
    return _known_codes(answer, codes, MAX_SHORTLIST)


def closest_prompt(
    target_institution: str, references: Sequence[Reference], credits: float | None, student_text: str
) -> str:
    blocks = []
    for ref in references:
        header = {"course_code": ref.code, "title": ref.title, "credits": ref.credits, "level": ref.level}
        header["department"] = ref.department
        text = injection.sanitize(ref.text, injection.detect(ref.text))
        blocks.append(f"<candidate>\n{json.dumps(header, ensure_ascii=False)}\n{text}\n</candidate>")
    return load_prompt("closest").render(
        target_institution=target_institution,
        candidates="\n".join(blocks),
        credits=f"{credits:g}" if credits is not None else "not stated",
        student_syllabus=injection.sanitize(student_text, injection.detect(student_text)),
    )


def choose_closest(llm: LLMClient, prompt: str, codes: Sequence[str]) -> list[str]:
    """기준 강의계획서까지 읽고 고른 과목의 코드 (가까운 순)."""
    return _known_codes(llm.parse(prompt, ClosestCourses, effort="medium").output.closest, codes, MAX_COMPARED)


def by_discipline[C: CourseLike](courses: Sequence[C], disciplines: Sequence[str], limit: int) -> list[C]:
    """강의계획서의 분야와 이름이 맞는 학과의 과목. AI가 고르지 못했을 때만 쓴다."""
    matched = [c for d in disciplines for c in courses if matches(d, c.department_name)]
    return list({c.code: c for c in matched}.values())[:limit]


def shortlist[C: CourseLike](
    llm: LLMClient, target_institution: str, courses: Sequence[C], extraction: SyllabusExtraction, once: Once
) -> list[C]:
    """기준 강의계획서를 읽고 견줄 과목 (최대 12개, 가능성이 높은 순)."""
    shown = list(courses)
    if len(shown) > MAX_TITLES:
        names = sorted({c.department_name for c in courses})
        prompt = department_prompt(target_institution, names, extraction)
        chosen = once("departments", prompt, lambda: choose_departments(llm, prompt, names))
        shown = [c for name in chosen for c in courses if c.department_name == name][:MAX_TITLES]
        shown = shown or by_discipline(courses, extraction.disciplines, MAX_TITLES)
    if not shown:
        return []
    titles = shortlist_prompt(target_institution, shown, extraction)
    codes = once("shortlist", titles, lambda: choose_shortlist(llm, titles, [c.code for c in shown]))
    by_code = {c.code: c for c in shown}
    return [by_code[code] for code in codes] or by_discipline(shown, extraction.disciplines, MAX_SHORTLIST)


def nearest(
    llm: LLMClient,
    target_institution: str,
    references: Sequence[Reference],
    credits: float | None,
    student_text: str,
    once: Once,
) -> list[Reference]:
    """개념을 비교할 과목 (최대 3개, 가까운 순). AI가 덜 골랐으면 앞 단계의 순서대로 채운다."""
    if len(references) < 2:
        return list(references)
    prompt = closest_prompt(target_institution, references, credits, student_text)
    codes = once("closest", prompt, lambda: choose_closest(llm, prompt, [r.code for r in references]))
    by_code = {r.code: r for r in references}
    return list({r.code: r for r in [*(by_code[c] for c in codes), *references]}.values())[:MAX_COMPARED]
