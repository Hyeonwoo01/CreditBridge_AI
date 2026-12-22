"""후보 과목 선정 (FR-05). MVP는 임베딩 없이 학과로 후보를 거른 뒤 AI가 직접 비교한다.

학과는 AI가 대상 대학의 학과 목록에서 고른다. 같은 내용을 가르치는 학과의 이름이 대학마다 달라서, 분야 이름과
학과 이름의 낱말을 맞추는 것만으로는 정답 과목의 16%를 놓쳤다 (docs/accuracy.md). AI가 고르지 못했을 때만 낱말로 맞춘다.
"""

import re
from collections.abc import Sequence
from typing import Protocol

from backend.ai import injection
from backend.ai.llm_client import LLMClient
from backend.ai.prompts_loader import load_prompt
from backend.schemas.departments import DepartmentChoice
from backend.schemas.extraction import SyllabusExtraction

# 한 번에 AI에게 넘기는 후보 과목 수 상한 (기능명세서: 20~30개)
MAX_CANDIDATES = 30
MAX_DEPARTMENTS = 3
MAX_TOPICS = 40  # 학과를 고를 때 보여 주는 주차 주제·학습 목표 수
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

    @property
    def department_name(self) -> str: ...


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


def department_prompt(target_institution: str, names: Sequence[str], extraction: SyllabusExtraction) -> str:
    """학과를 고르게 하는 프롬프트. 강의계획서 원문 대신 추출해 둔 제목·분야·주제만, 의심 문구 줄은 빼고 넣는다."""
    topics = [w.topic for w in extraction.weekly_topics] + extraction.learning_outcomes
    course = [f"Title: {extraction.course_title}", f"Field: {', '.join(extraction.disciplines)}", "Topics:"]
    course += [f"- {t.strip()[:200]}" for t in topics[:MAX_TOPICS] if t.strip()]
    text = "\n".join(course)
    return load_prompt("departments").render(
        target_institution=target_institution,
        departments="\n".join(names),
        course=injection.sanitize(text, injection.detect(text)),
    )


def choose_departments(llm: LLMClient, prompt: str, names: Sequence[str]) -> list[str]:
    """AI가 고른 학과 (가능성이 높은 순, 최대 3개). 목록에 없는 이름은 버린다."""
    known = {name.strip().casefold(): name for name in names}
    answer = llm.parse(prompt, DepartmentChoice, effort="low").output.departments
    picked = [known[a.strip().casefold()] for a in answer if a.strip().casefold() in known]
    return list(dict.fromkeys(picked))[:MAX_DEPARTMENTS]


def select[C: CourseLike](
    courses: list[C], disciplines: list[str], departments: Sequence[str] = (), limit: int = MAX_CANDIDATES
) -> list[C]:
    """후보 과목. AI가 고른 학과(departments)의 과목을 앞에 적힌 학과부터 담는다.
    고른 학과가 없으면 강의계획서의 분야(disciplines)와 이름이 맞는 학과의 과목을 담는다."""
    if departments:
        groups = [[c for c in courses if c.department_name == name] for name in departments]
    else:
        groups = [[c for c in courses if matches(d, c.department_name)] for d in disciplines]
    picked: list[C] = []
    for group in groups:
        picked += [c for c in group if c not in picked]
    return picked[:limit]
