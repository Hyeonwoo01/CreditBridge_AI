"""정확도 비교 실험(services/accuracy_comparison.py)에만 쓰는 LLM 호출. 운영 분석에는 쓰지 않는다."""

from pydantic import BaseModel, Field

from backend.ai import baseline
from backend.ai.llm_client import LLMClient, LLMResult
from backend.ai.matching import Reference
from backend.ai.prompts_loader import load_prompt
from backend.schemas.baseline import BaselineOutput


class ClosestCourseOutput(BaselineOutput):
    """인정 등급과 상관없이 가장 가까운 과목을 늘 답하게 한 '그냥 LLM' 출력."""

    course_code: str = Field(description="Closest catalog course code whatever the result is, empty if none is close")


class ConceptList(BaseModel):
    concepts: list[str] = Field(description="5 to 8 core concepts, most important first")


def closest_prompt(target_institution: str, refs: list[Reference], credits: float | None, student_text: str) -> str:
    return baseline.build_prompt(target_institution, refs, credits, student_text, prompt="baseline_closest")


def ask_closest(llm: LLMClient, prompt: str) -> LLMResult[ClosestCourseOutput]:
    return llm.parse(prompt, ClosestCourseOutput, effort="medium")


def required_concepts(llm: LLMClient, target_institution: str, course_text: str) -> LLMResult[ConceptList]:
    """학과가 정하는 필수 개념을 대신할 목록. 대상 대학 자료만 보고 만든다 (학생 강의계획서는 넣지 않는다)."""
    prompt = load_prompt("reference_concepts").render(target_institution=target_institution, course=course_text)
    return llm.parse(prompt, ConceptList, effort="low")
