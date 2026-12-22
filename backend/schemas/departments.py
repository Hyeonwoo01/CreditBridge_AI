"""후보를 찾을 학과를 고르는 LLM 출력 (FR-05). 목록에 없는 이름은 ai/candidates.py가 버린다."""

from pydantic import BaseModel, Field


class DepartmentChoice(BaseModel):
    departments: list[str] = Field(
        description="Up to 3 department names copied exactly from the list, most likely first; empty if none fits"
    )
