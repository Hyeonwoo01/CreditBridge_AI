"""후보 과목을 고르는 LLM 출력 (FR-05). 목록에 없는 이름·과목 코드는 ai/candidates.py가 버린다."""

from pydantic import BaseModel, Field


class DepartmentChoice(BaseModel):
    departments: list[str] = Field(
        description="Department names copied exactly from the list, most likely first; empty if none fits"
    )


class CourseShortlist(BaseModel):
    course_codes: list[str] = Field(
        description="Course codes copied exactly from the list, most likely first; empty if none fits"
    )


class ClosestCourses(BaseModel):
    closest: list[str] = Field(description="Up to 3 candidate course codes, closest first")
