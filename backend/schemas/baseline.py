"""비교 실험의 '그냥 LLM' 출력 (services/baseline_comparison.py). 운영 분석에는 쓰지 않는다."""

from typing import Literal

from pydantic import BaseModel, Field


class BaselineOutput(BaseModel):
    result: Literal["direct", "elective", "none", "insufficient"]
    course_code: str = Field(description="Equivalent catalog course code when result is direct, else empty")
    confidence: Literal["high", "medium", "low"]
    quotes: list[str] = Field(description="Direct quotes from the student's syllabus supporting the decision")
