"""실제 대학의 공개된 인정 결정을 정답으로, 여러 LLM과 CreditBridge가 맞는 과목을 찾는지 비교한다.
실제 AI를 부르므로 비용이 든다. DB는 쓰지 않는다.

실행 예:
  LLM_PROVIDER=openai OPENAI_API_KEY=... uv run python -m scripts.compare_accuracy --data ~/accuracy-data \\
    --institution "The University of Texas at Austin" --ours gpt-6-luna@0.10/0.50 \\
    --plain gpt-6-luna@0.10/0.50 gpt-6.1-terra@1/5
  --plain        프롬프트 하나로 물어볼 모델들. claude-로 시작하면 Anthropic, 나머지는 OpenAI로 부른다
  --ours         CreditBridge 분석에 쓸 모델 (자료를 정리하는 데도 이 모델을 쓴다)
  @입력/출력     100만 토큰당 달러. 적으면 비용을 함께 보여 준다
  --limit 5      앞에서부터 이만큼만 (시험 삼아 돌릴 때)
  --dry-run      AI를 부르지 않고 과목 수와 어림 비용만 본다
  --detail       과목마다 어떤 답을 했는지 표로 보여 준다

--data 폴더 (강의계획서는 저작물이라 저장소에 넣지 않는다)
  courses.json   대상 대학 과목 [{code, title, credits, department, level, description, syllabus}]
  cases.json     출신 대학 과목과 공개된 결정 [{id, title, kind, accept, credits, text}]
  departments.json  대상 대학의 모든 학과 이름 [이름]. 없으면 courses.json에 나온 학과만 쓴다
                    (모두 적을수록 후보 학과를 고르는 조건이 실제와 같아진다)
  answers/       AI의 답. 다시 돌리면 남아 있는 답은 새로 묻지 않는다

무엇을 어떻게 재는지와 한계는 backend/services/accuracy_comparison.py 맨 위 설명에 있다.
"""

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.ai.llm_client import LLMClient
from backend.config import Settings, get_settings
from backend.errors import LLMError, LLMNotConfiguredError
from backend.services import accuracy_comparison as accuracy
from backend.services.accuracy_comparison import Case, Course, Item, Report, Score, System

RESULTS = {"direct": "직접", "elective": "선택", "none": "불인정", "insufficient": "보류"}
OURS = "CreditBridge"
# 어림 비용에 쓰는 값: 과목마다 후보 수, 후보 하나의 기준 글 토큰, 답 하나의 출력(생각 포함) 토큰
CANDIDATES, REFERENCE_TOKENS = 20, 600
PREPARE_OUTPUT, PLAIN_OUTPUT, OURS_OUTPUT = 1000, 1500, 5000


@dataclass(frozen=True)
class Model:
    name: str
    price: tuple[float, float] | None  # 100만 토큰당 (입력, 출력) 달러

    def cost(self, tokens_in: int, tokens_out: int) -> str:
        if self.price is None:
            return "–"
        return f"${(tokens_in * self.price[0] + tokens_out * self.price[1]) / 1_000_000:.2f}"


class FileStore:
    """AI의 답을 폴더에 JSON으로 남긴다."""

    def __init__(self, folder: Path) -> None:
        self._folder = folder
        folder.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        return self._folder / (key.replace("/", "_").replace(" ", "_") + ".json")

    def get(self, key: str) -> dict[str, Any] | None:
        path = self._path(key)
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def put(self, key: str, value: dict[str, Any]) -> None:
        path = self._path(key)
        part = path.with_suffix(".part")  # 쓰다가 끊겨도 반쪽짜리 답이 남지 않게
        part.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        part.replace(path)


def _model(text: str) -> Model:
    name, _, price = text.partition("@")
    try:
        prices = tuple(float(p) for p in price.split("/")) if price else ()
    except ValueError:
        prices = (0.0,)
    if not name or len(prices) not in (0, 2):
        raise argparse.ArgumentTypeError("모델은 이름 또는 이름@입력가격/출력가격으로 적어 주세요")
    return Model(name, (prices[0], prices[1]) if prices else None)


def _client(model: Model) -> LLMClient:
    if model.name.startswith("claude-"):
        change = {"llm_provider": "anthropic", "claude_model": model.name}
    else:
        change = {"llm_provider": "openai", "openai_model": model.name}
    settings: Settings = get_settings().model_copy(update=change)
    return LLMClient(settings)


def _chance(items: list[Item]) -> float:
    """후보 중에서 아무거나 골랐을 때 맞을 확률의 평균 (문제가 얼마나 어려운지)."""
    odds = [
        len({r.code for r in i.plain} & set(i.case.accept)) / len(i.plain) for i in items if i.case.kind == "direct"
    ]
    return sum(odds) / len(odds) if odds else 0.0


def _rate(hits: int, total: int) -> str:
    if not total:
        return "–"
    low, high = accuracy.wilson(hits, total)
    return f"{hits / total:.0%} ({hits}/{total}, {low:.0%}~{high:.0%})"


def render(report: Report, models: list[Model]) -> str:
    scores = report.scores
    direct = len(scores[0].found) if scores else 0
    ours = scores[-1]
    hits = sum(i.filter_hit for i in report.items if i.case.kind == "direct")

    def row(name: str, value: Any) -> str:
        return f"| {name} | " + " | ".join(str(value(s)) for s in scores) + " |"

    def cost(score: Score) -> str:
        return models[scores.index(score)].cost(score.input_tokens, score.output_tokens)

    lines = [
        "# 실제 인정 결정과 비교한 정확도",
        "",
        f"비교한 과목 {len(report.items)}개: 특정 과목으로 인정된 {direct}개, 교류 학점으로만 인정된 {ours.elective}개"
        + (f" (AI 호출이 실패해 뺀 과목 {report.failed}개)" if report.failed else ""),
        "",
        "| 지표 | " + " | ".join(s.name for s in scores) + " |",
        "| --- |" + " --- |" * len(scores),
        row("정답 과목을 골랐다", lambda s: _rate(sum(s.found), len(s.found))),
        row("정답 과목을 고르고 직접 인정까지 추천했다", lambda s: _rate(sum(s.exact), len(s.exact))),
        row("정보 부족으로 보류했다", lambda s: _rate(s.held, len(s.found))),
        row("교류 학점으로만 인정된 과목에 직접 인정을 추천했다 (참고)", lambda s: _rate(s.over, s.elective)),
        row("화면에 나가는 인용 중 원문에 없는 낱말이 든 것", lambda s: _rate(s.invented, s.quotes)),
        row("AI 비용", cost),
        "",
        "괄호 안은 (해당하는 수/전체, 95% 신뢰 구간)이에요. "
        f"후보 중에서 아무거나 고르면 정답 과목일 확률은 평균 {_chance(report.items):.0%}예요.",
        "",
        f"## 같은 과목끼리 짝지어 본 {OURS}와의 차이",
        "",
        "| 비교 | 정답 과목 고르기 | 직접 인정까지 |",
        "| --- | --- | --- |",
    ]
    for other in scores[:-1]:
        cells = []
        for pick in ("found", "exact"):
            only_ours, only_other, p = accuracy.paired(getattr(ours, pick), getattr(other, pick))
            verdict = "우연으로 보기 어려움" if p < 0.05 else "우연일 수 있음"
            cells.append(f"{OURS}만 맞음 {only_ours}, 상대만 맞음 {only_other} (p={p:.3f}, {verdict})")
        lines.append(f"| {other.name} | {cells[0]} | {cells[1]} |")
    lines += [
        "",
        f"{OURS}가 고른 학과에 정답 과목이 있었던 비율: {_rate(hits, direct)}. "
        f"빠진 과목은 {OURS}만 틀린 것으로 셌고, 다른 모델에는 정답 학과의 과목을 줬어요.",
    ]
    return "\n".join(lines)


def render_detail(report: Report) -> str:
    names = [s.name for s in report.scores]
    lines = ["", "| 과목 | 공개된 결정 | " + " | ".join(names) + " |", "| --- | --- |" + " --- |" * len(names)]
    for item in report.items:
        case = item.case
        cells = []
        for name in names:
            answer = report.answers[name, case.id]
            right = case.kind == "direct" and answer.course in {"".join(c.split()) for c in case.accept}
            grade = RESULTS.get(answer.result, answer.result)
            cells.append(f"{answer.course or '–'} {grade}{' ✓' if right else ''}")
        lines.append(f"| {case.id} {case.title} | {', '.join(case.accept)} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _estimate(cases: list[Case], courses: list[Course], plain: list[Model], ours: Model) -> list[str]:
    """어림 비용. 한국어 강의계획서는 두 글자, 영어 강의계획서는 네 글자를 한 토큰으로 잡는다."""
    n, student = len(cases), sum(len(c.text) for c in cases) // 2
    prepare = student + sum(len(c.syllabus) for c in courses) // 4 + len(courses) * REFERENCE_TOKENS
    ask = student + n * CANDIDATES * REFERENCE_TOKENS
    return [
        f"  자료 정리 ({ours.name}): 약 {ours.cost(prepare, (2 * len(courses) + n) * PREPARE_OUTPUT)}",
        *(f"  {m.name}: 약 {m.cost(ask, n * PLAIN_OUTPUT)}" for m in plain),
        f"  {OURS} ({ours.name}): 약 {ours.cost(ask, n * OURS_OUTPUT)}",
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="공개된 인정 결정을 정답으로 한 정확도 비교")
    parser.add_argument("--data", required=True, type=Path, help="courses.json과 cases.json이 있는 폴더")
    parser.add_argument("--institution", required=True, help="대상 대학 이름")
    parser.add_argument("--plain", nargs="+", type=_model, default=[], help="프롬프트 하나로 물어볼 모델들")
    parser.add_argument("--ours", required=True, type=_model, help="CreditBridge 분석에 쓸 모델")
    parser.add_argument("--limit", type=int, default=0, help="앞에서부터 볼 과목 수 (기본 전부)")
    parser.add_argument("--workers", type=int, default=6, help="동시에 하는 AI 호출 수 (기본 6)")
    parser.add_argument("--detail", action="store_true", help="과목마다 어떤 답을 했는지도 출력")
    parser.add_argument("--dry-run", action="store_true", help="AI를 부르지 않고 과목 수와 어림 비용만 본다")
    args = parser.parse_args(argv)
    if args.workers < 1 or args.limit < 0:
        parser.error("--workers는 1 이상, --limit는 0 이상이어야 해요")

    courses = [Course(**row) for row in json.loads((args.data / "courses.json").read_text(encoding="utf-8"))]
    cases = [Case(**row) for row in json.loads((args.data / "cases.json").read_text(encoding="utf-8"))]
    cases = cases[: args.limit] if args.limit else cases
    listed = args.data / "departments.json"
    departments = json.loads(listed.read_text(encoding="utf-8")) if listed.exists() else []
    departments = sorted({*departments, *(c.department for c in courses)})
    direct = sum(c.kind == "direct" for c in cases)
    print(
        f"출신 대학 과목 {len(cases)}개 (특정 과목 인정 {direct}, 교류 학점만 {len(cases) - direct}), "
        f"대상 대학 과목 {len(courses)}개, 학과 {len(departments)}개",
        file=sys.stderr,
    )
    if args.dry_run:
        print("어림 비용", *_estimate(cases, courses, args.plain, args.ours), sep="\n", file=sys.stderr)
        return 0

    store = FileStore(args.data / "answers")
    ours = _client(args.ours)

    def progress(step: str) -> Any:
        def show(done: int, total: int) -> None:
            if done == total or done % 20 == 0:
                print(f"  {step} {done}/{total}", file=sys.stderr)

        return show

    def each[T](step: str, jobs: list[Any], work: Any) -> list[T | None]:
        """작업을 동시에 돌린다. AI가 실패한 것은 None으로 두고 계속한다."""

        def attempt(job: Any) -> T | None:
            try:
                return work(job)
            except LLMNotConfiguredError:
                raise
            except LLMError as exc:
                print(f"  {step} 실패: {type(exc).__name__}", file=sys.stderr)
                return None

        show, out = progress(step), []
        with ThreadPoolExecutor(max_workers=args.workers) as pool:
            for done, value in enumerate(pool.map(attempt, jobs), 1):
                out.append(value)
                show(done, len(jobs))
        return out

    try:
        prepared = each(
            "대상 대학 자료 정리",
            list(enumerate(courses, 1)),
            lambda job: accuracy.prepare_course(ours, store, args.institution, job[1], job[0]),
        )
        refs = {r.code: r for r in prepared if r is not None}
        asked = each(
            "출신 대학 자료 정리",
            cases,
            lambda case: accuracy.prepare_case(ours, store, args.institution, case, courses, refs, departments),
        )
        items: list[Item] = [i for i in asked if i is not None]
        if len(items) < len(cases):
            print(f"비교할 후보 과목이 없거나 정리에 실패해 뺀 과목 {len(cases) - len(items)}개", file=sys.stderr)
        systems = [System(m.name, _client(m)) for m in args.plain] + [System(OURS, ours, ours=True)]
        report = accuracy.run(systems, items, store, args.institution, args.workers, progress("비교"))
    except LLMNotConfiguredError:
        print("AI 설정(모델에 맞는 API 키)이 없어요.", file=sys.stderr)
        return 1
    if not report.items:
        print("모든 방식이 답한 과목이 없어 비교하지 못했어요.", file=sys.stderr)
        return 1
    print(render(report, [*args.plain, args.ours]))
    if args.detail:
        print(render_detail(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
