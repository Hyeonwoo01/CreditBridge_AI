"""비교 실험용 '그냥 LLM' 호출: 프롬프트 하나로 인정 여부와 근거를 묻고, 원문 검증도 추천 규칙도 거치지 않는다.

차이가 정보량이 아니라 방식에서 나오도록, 우리 분석과 같은 후보 과목·기준 강의계획서를 준다."""

from backend.ai.llm_client import LLMClient, LLMResult
from backend.ai.matching import Reference
from backend.ai.prompts_loader import load_prompt
from backend.schemas.baseline import BaselineOutput


def build_prompt(
    target_institution: str,
    references: list[Reference],
    credits: float | None,
    student_text: str,
    prompt: str = "baseline",
) -> str:
    catalog = "\n".join(
        f"<course>\n{r.code} {r.title} ({r.credits:g} credits)\n{r.text}\n</course>" for r in references
    )
    return load_prompt(prompt).render(
        target_institution=target_institution,
        catalog=catalog,
        credits=f"{credits:g}" if credits is not None else "not stated",
        student_syllabus=student_text,
    )


def ask(llm: LLMClient, prompt: str) -> LLMResult[BaselineOutput]:
    return llm.parse(prompt, BaselineOutput, effort="medium")
