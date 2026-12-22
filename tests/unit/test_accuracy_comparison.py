"""공개된 인정 결정을 정답으로 한 정확도 비교 (services/accuracy_comparison.py, scripts/compare_accuracy.py).

AI는 대역이라 숫자 자체에는 뜻이 없고, 후보 고르기·채점·보고서가 맞는지 확인한다."""

import json
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from backend.ai.llm_client import LLMResult, record_usage
from backend.errors import LLMError, LLMNotConfiguredError
from backend.schemas.extraction import SyllabusExtraction
from backend.services import accuracy_comparison as accuracy
from backend.services.accuracy_comparison import Answer, Case, Catalog, Course, Item, Report, System
from scripts import compare_accuracy

NETWORK_TEXT = "주차\n1주\nInternet protocols\n2주\nRouting algorithms\n3주\nTransport layer\n4주\n무선 인터넷\n"
POETRY_TEXT = "1주\nKorean poetry\n2주\nModern poetry\n3주\nPoetry and history\n4주\nTranslation\n"


def course(code: str, department: str, syllabus: str) -> Course:
    return Course(code, f"Title {code}", 3, department, "Upper Division", f"Description of {code}.", syllabus)


COURSES = [
    course("C S 354", "Computer Science", "Week 1: Shading\nWeek 2: Ray tracing"),
    course("C S 356", "Computer Science", "Week 1: Protocols\nWeek 2: Routing\nCall 555-0100 for help"),
    course("M 341", "Mathematics", "Week 1: Vector spaces\nWeek 2: Eigenvalues"),
]
NETWORK = Case("CSI4106", "Computer Networks", "direct", ["C S 356"], 3, NETWORK_TEXT)
POETRY = Case("KOR1001", "Korean Poetry", "elective", ["ANS 329S"], 3, POETRY_TEXT)


def extraction(topics: list[str], disciplines: list[str], outcomes: list[str] | None = None) -> dict[str, Any]:
    weeks = [{"week": n, "label": f"Week {n}", "topic": t} for n, t in enumerate(topics, 1)]
    return {
        "course_title": "",
        "course_code": "",
        "credits": None,
        "contact_hours": None,
        "learning_outcomes": outcomes or [],
        "weekly_topics": weeks,
        "textbooks": [],
        "prerequisites": [],
        "assessment": [],
        "disciplines": disciplines,
    }


class ScriptedLLM:
    """프롬프트에 들어 있는 낱말로 답을 고르는 대역."""

    def __init__(self, model: str = "test-model", *, plain: dict[str, Any] | None = None, fail: bool = False) -> None:
        self.model, self.plain, self.fail = model, plain or {}, fail
        self.shortlist = ["C S 354", "C S 356"]  # 과목명으로 고른 후보
        self.closest = ["C S 356"]
        self.calls: list[tuple[str, str]] = []

    def parse(self, prompt: str, output_model: type[BaseModel], **_: Any) -> LLMResult[Any]:
        if self.fail:
            raise LLMError("no answer")
        name = output_model.__name__
        self.calls.append((name, prompt))
        record_usage(name, self.model, 1000, 100)
        if name == "SyllabusExtraction":
            lines = [x.split(": ")[-1] for x in prompt.splitlines() if x.startswith("Week ")]
            korean = NETWORK_TEXT.splitlines()[2::2] if "Internet protocols" in prompt else ["Korean poetry"] * 4
            value: Any = extraction(lines or korean, ["Computer Science"], ["Never written in the syllabus"])
        elif name == "CourseShortlist":
            value = {"course_codes": self.shortlist}
        elif name == "ClosestCourses":
            value = {"closest": self.closest}
        elif name == "ConceptList":
            value = {"concepts": ["Protocols", " Routing ", "Protocols", ""]}
        elif name == "ClosestCourseOutput":
            value = {"result": "direct", "course_code": "CS 354", "confidence": "high", "quotes": []} | self.plain
        else:
            value = self._evaluation(prompt)
        return LLMResult(output=output_model.model_validate(value), model=self.model)

    def _evaluation(self, prompt: str) -> dict[str, Any]:
        def concept(name: str, quote: str) -> dict[str, Any]:
            return {
                "concept": name,
                "status": "taught",
                "coverage": 95,
                "source_quotes": [quote, "이 문장은 원문에 없다"],
                "target_quotes": [name],
                "reason": "",
                "reason_en": "",
            }

        found = "Internet protocols" in prompt and "C S 356" in prompt
        candidate = {
            "course_code": "C S 356",
            "level": "same",
            "level_note": "",
            "level_note_en": "",
            "concepts": [concept("Protocols", "Internet protocols"), concept("Routing", "Routing algorithms")],
            "summary": "",
            "summary_en": "",
            "review_items": [],
        }
        return {
            "candidates": [candidate] if found else [],
            "no_match_reason": "",
            "no_match_reason_en": "",
            "elective_eligible": True,
            "missing_materials": [],
            "missing_materials_en": [],
        }


class DictStore(dict[str, dict[str, Any]]):
    def put(self, key: str, value: dict[str, Any]) -> None:
        self[key] = value


def prepare(ours: ScriptedLLM, store: DictStore, case: Case, courses: list[Course] | None = None) -> Item | None:
    catalog = Catalog(ours, store, "UT", COURSES if courses is None else courses)  # type: ignore[arg-type]
    return accuracy.prepare_case(ours, store, catalog, case)  # type: ignore[arg-type]


def compare(plain: ScriptedLLM, ours: ScriptedLLM, cases: list[Case], store: DictStore) -> Report:
    items = [prepare(ours, store, case) for case in cases]
    systems = [System("plain", plain), System("CreditBridge", ours, ours=True)]  # type: ignore[arg-type]
    return accuracy.run(systems, [i for i in items if i], store, "UT", workers=2)


def test_reference_text_keeps_only_what_the_syllabus_says() -> None:
    fields = SyllabusExtraction.model_validate(extraction(["Protocols", "Quantum"], [], ["Routing", "Made up"]))
    text = accuracy.course_text(COURSES[1], fields)
    assert text.splitlines() == [
        "C S 356 Title C S 356",
        "Description of C S 356.",
        "Learning outcomes",
        "- Routing",
        "Schedule",
        "Week 1: Protocols",
    ]
    # 강의계획서가 공개되지 않은 대학은 공식 과목 설명만
    assert accuracy.course_text(COURSES[1], None) == "C S 356 Title C S 356\nDescription of C S 356."


def test_scores_the_course_and_the_grade_separately() -> None:
    plain = ScriptedLLM(plain={"course_code": "cs356", "result": "elective", "quotes": ["Routing", "Blockchain"]})
    report = compare(plain, ScriptedLLM(), [NETWORK, POETRY], DictStore())
    other, ours = report.scores
    # 그냥 LLM: 과목은 맞혔지만(표기 차이는 무시) 직접 인정은 아니다. "Routing"은 네트워크 과목 원문에만 있다
    assert (other.found, other.exact, other.over, other.elective) == ([True], [False], 0, 1)
    assert (other.quotes, other.invented) == (4, 3)
    # 우리 분석: 원문에 없는 인용은 화면에 나가지 않는다
    assert (ours.found, ours.exact, ours.over) == ([True], [True], 0)
    assert (ours.quotes, ours.invented) == (2, 0)
    assert ours.shown == [True] and report.answers["CreditBridge", "CSI4106"].shown == ("CS356",)
    assert report.answers["CreditBridge", "KOR1001"] == Answer("", (), "elective", 0, 0)
    # 우리 토큰에는 과목마다 추출·과목명 고르기·가까운 순서·개념 비교를 모두 넣는다
    assert (ours.input_tokens, other.input_tokens, report.failed) == (8000, 2000, 0)


def test_a_missed_course_hurts_only_our_side() -> None:
    """우리가 과목명에서 정답을 고르지 못하면 우리만 틀린다. 다른 LLM은 정답 학과의 과목까지 받는다."""
    ours, store = ScriptedLLM(), DictStore()
    ours.shortlist = ["M 341"]
    item = prepare(ours, store, NETWORK)
    assert item is not None and not item.shortlisted
    assert [r.code for r in item.ours] == ["M 341"]
    assert [r.code for r in item.plain] == ["C S 354", "C S 356", "M 341"]  # 목록에 적힌 순서 그대로
    report = compare(ScriptedLLM(plain={"course_code": "C S 356"}), ours, [NETWORK], store)
    assert [s.found for s in report.scores] == [s.shown for s in report.scores] == [[True], [False]]
    # 비교할 과목이 하나도 없는 교류 학점 과목은 뺀다
    assert prepare(ours, DictStore(), POETRY, []) is None


def test_only_the_compared_courses_are_prepared() -> None:
    """카탈로그가 커도 강의계획서는 후보가 된 과목만, 필수 개념은 끝까지 비교할 3개만 정리한다."""
    ours, store = ScriptedLLM(), DictStore()
    many = [course(f"C S {n}", "Computer Science", "Week 1: Protocols") for n in range(350, 400)]
    ours.shortlist, ours.closest = [f"C S {n}" for n in range(352, 358)], ["C S 356", "C S 354"]
    item = prepare(ours, store, NETWORK, many)
    assert item is not None and item.shortlisted
    assert [r.code for r in item.ours] == ["C S 356", "C S 354", "C S 352"]  # 모자란 자리는 과목명 순서대로
    assert item.ours[0].concepts == ["Protocols", "Routing"]
    assert [r.code for r in item.plain] == ours.shortlist
    asked = [name for name, _ in ours.calls]
    assert (asked.count("SyllabusExtraction"), asked.count("ConceptList")) == (1 + 6, 3)


@pytest.mark.parametrize(
    ("said", "read"),
    [
        ("C S 356", True),
        ("cs356", True),
        ("C S 356 Computer Networks", True),
        ("C S 356 / C S 354", True),
        ("C S 356G", False),
        ("Computer Networks", False),
        ("", False),
    ],
)
def test_reads_the_course_code_however_it_is_written(said: str, read: bool) -> None:
    report = compare(ScriptedLLM(plain={"course_code": said}), ScriptedLLM(), [NETWORK], DictStore())
    assert report.scores[0].found == [read]


def test_saved_answers_are_not_asked_again_and_failures_drop_the_course_for_everyone() -> None:
    store, plain, ours = DictStore(), ScriptedLLM(), ScriptedLLM()
    first = compare(plain, ours, [NETWORK], store)
    asked = len(plain.calls) + len(ours.calls)
    again = compare(plain, ours, [NETWORK], store)
    assert len(plain.calls) + len(ours.calls) == asked
    assert again.scores == first.scores

    broken = compare(ScriptedLLM("broken", fail=True), ours, [NETWORK], store)
    assert (broken.items, broken.failed) == ([], 1)

    class Unset(ScriptedLLM):
        def parse(self, prompt: str, output_model: type[BaseModel], **_: Any) -> LLMResult[Any]:
            raise LLMNotConfiguredError("OPENAI_API_KEY")

    with pytest.raises(LLMNotConfiguredError):
        compare(Unset("unset"), ours, [NETWORK], store)


def test_statistics() -> None:
    low, high = accuracy.wilson(8, 10)
    assert (round(low, 3), round(high, 3)) == (0.490, 0.943)
    assert accuracy.wilson(0, 0) == (0.0, 1.0)
    assert accuracy.wilson(5, 5)[1] == 1.0
    ours, other = [True] * 9 + [False], [True] * 2 + [False] * 7 + [True]
    only_ours, only_other, p = accuracy.paired(ours, other)
    assert (only_ours, only_other, round(p, 4)) == (7, 1, 0.0703)
    assert accuracy.paired([True], [True]) == (0, 0, 1.0)


def test_script_reports_and_resumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "courses.json").write_text(json.dumps([vars(c) for c in COURSES]), encoding="utf-8")
    (tmp_path / "cases.json").write_text(json.dumps([vars(c) for c in (NETWORK, POETRY)]), encoding="utf-8")
    models = {"plain-x": ScriptedLLM("plain-x"), "ours-x": ScriptedLLM("ours-x")}
    monkeypatch.setattr(compare_accuracy, "_client", lambda model: models[model.name])
    args = ["--data", str(tmp_path), "--institution", "UT", "--plain", "plain-x@1/5", "--ours", "ours-x@0.1/0.5"]

    assert compare_accuracy.main([*args, "--dry-run"]) == 0
    err = capsys.readouterr().err
    assert not models["ours-x"].calls and "어림 비용" in err and "학과 2개" in err

    assert compare_accuracy.main([*args, "--detail"]) == 0
    out = capsys.readouterr().out
    assert "특정 과목으로 인정된 1개, 교류 학점으로만 인정된 1개" in out
    assert "과목명으로 고른 후보에 정답 과목이 있었던 비율: 100% (1/1" in out
    assert "나가는 후보(최대 3개) 안에 정답 과목이 있었던 비율: 100% (1/1" in out
    assert "| 정답 과목을 골랐다 | 0% (0/1, 0%~79%) | 100% (1/1, 21%~100%) |" in out
    assert "아무거나 고르면 정답 과목일 확률은 평균 50%" in out  # 컴퓨터과학 후보 2개 중 1개
    assert "CreditBridge만 맞음 1, 상대만 맞음 0" in out and "우연일 수 있음" in out
    assert "| CSI4106 Computer Networks | C S 356 | CS354 직접 | CS356 직접 ✓ |" in out
    calls = len(models["ours-x"].calls)
    assert compare_accuracy.main(args) == 0
    assert len(models["ours-x"].calls) == calls


@pytest.mark.parametrize("bad", ["", "@1/2", "m@1", "m@a/b"])
def test_script_rejects_unclear_model_names(bad: str) -> None:
    with pytest.raises(SystemExit):
        compare_accuracy.main(["--data", ".", "--institution", "UT", "--ours", bad])
