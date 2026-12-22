"""'그냥 LLM' 대비 인용 정확도·추천 비교 보고서. 실제 AI를 분석마다 두 번 부르므로 비용이 든다. DB에는 저장하지 않는다.

실행 예 (운영 서버):
  docker compose -f docker-compose.prod.yml exec web uv run --no-group dev \\
    python -m scripts.compare_baseline --institution "NYU Stern" --repeat 5 --detail
  --limit 30     볼 과목 수 (교수 판정이 있는 과목부터)
  --repeat 5     과목마다 되풀이할 횟수 (과목이 적을 때 우연을 줄이고, 답이 바뀌는지 본다)
  --detail       과목별 등급, 걸러진 인용과 까닭, 교수와 다르게 추천한 이유까지 (강의계획서 문장이 나온다)
  --workers 6    동시에 하는 분석 수 (요청 한도에 걸리면 줄인다)
  --dry-run      AI를 부르지 않고 대상 과목 수만 본다

무엇을 어떻게 재는지와 한계는 backend/services/baseline_comparison.py 맨 위 설명에 있다.
"""

import argparse
import sys
from collections import Counter

from backend.ai.llm_client import get_llm
from backend.config import get_settings
from backend.db.session import SessionLocal
from backend.errors import LLMNotConfiguredError
from backend.schemas.results import ConceptResult
from backend.services import baseline_comparison as comparison
from backend.services import scoring
from backend.services.baseline_comparison import Comparison, Detail, QuoteTally, Side
from backend.services.jobs import estimate_cost

RESULTS = {"direct": "직접 인정", "elective": "선택 인정", "none": "불인정", "insufficient": "정보 부족"}
SIDES = {"baseline": "그냥 LLM", "pipeline": "CreditBridge"}
STATUSES = {"taught": "가르침", "partial": "일부만", "not_taught": "안 다룸", "unclear": "알 수 없음"}
QUOTE_KINDS = (
    ("invented", "지어내거나 바꿔 쓴 것 (원문에 없는 낱말이 듦)"),
    ("stitched", "적힌 모양만 다른 것 (낱말은 모두 원문에 있음)"),
    ("non_teaching", "가르친 근거가 아닌 것 (선수과목·교재 칸 등)"),
)
MAX_QUOTES = 40


def _rate(part: int, whole: int) -> str:
    return f"{part / whole:.1%} ({part}/{whole})" if whole else "–"


def _cost(side: Side) -> str:
    cost = estimate_cost(side.input_tokens, side.output_tokens)
    tokens = f"{side.input_tokens + side.output_tokens:,} 토큰"
    return tokens if cost is None else f"{tokens} (${cost:.4f})"


def _table(*rows: tuple[str, str, str]) -> list[str]:
    head = ["| 지표 | 그냥 LLM | CreditBridge |", "| --- | --- | --- |"]
    return head + [f"| {name} | {plain} | {ours} |" for name, plain, ours in rows]


def _quote_rows(prefix: str, plain: QuoteTally, ours: QuoteTally) -> list[tuple[str, str, str]]:
    return [
        (prefix + label, _rate(getattr(plain, key), plain.total), _rate(getattr(ours, key), ours.total))
        for key, label in QUOTE_KINDS
    ]


def render(result: Comparison) -> str:
    plain, ours = result.baseline, result.pipeline
    courses = f"과목 {len(result.details)}건"
    if result.repeat > 1:
        courses += f" × {result.repeat}번"
    lines = [
        "# 그냥 LLM과 CreditBridge 분석 비교",
        "",
        f"모델 {result.model} · {courses} · 끝난 분석 {result.runs}번 (AI 호출 실패로 뺀 분석 {result.failed}번)",
        "",
        "## 1. 화면에 나가는 인용이 원문과 맞는가 (정답 라벨이 필요 없는 지표)",
        "",
        *_table(
            *_quote_rows("", plain.shown, ours.shown),
            *_quote_rows("(참고, 검증 전 AI 출력) ", plain.raw, ours.raw),
            (
                "지어내거나 바꿔 쓴 인용이 하나라도 나온 분석",
                _rate(plain.shown.runs_with_invented, result.runs),
                _rate(ours.shown.runs_with_invented, result.runs),
            ),
            (
                "후보 목록에 없는 과목을 답한 분석",
                _rate(plain.unknown_courses, result.runs),
                _rate(ours.unknown_courses, result.runs) + " (표시 전에 버림)",
            ),
        ),
        "",
        "## 2. 판단 (교수의 마지막 판정과 비교)",
        "",
    ]
    if plain.labeled == 0:
        lines.append("교수 판정이 있는 과목이 없어 비교하지 못했어요.")
    else:
        lines += _table(
            *(
                (name, _rate(*pick(plain)), _rate(*pick(ours)))
                for name, pick in (
                    ("등급 일치 (보류는 불일치로 셈)", lambda s: (s.agreed, s.labeled)),
                    ("등급 일치 (보류를 뺀 것 중)", lambda s: (s.agreed, s.labeled - s.held)),
                    ("정보 부족으로 보류", lambda s: (s.held, s.labeled)),
                    ("교수보다 높은 등급 추천 (오인정 위험)", lambda s: (s.over, s.labeled)),
                    ("신뢰도 '상' 인정 추천이 틀림", lambda s: (s.strong_wrong, s.strong)),
                )
            ),
            ("직접 인정은 맞지만 대상 과목이 다름", f"{plain.wrong_course}건", f"{ours.wrong_course}건"),
        )
    if result.repeat > 1:
        lines += [
            "",
            "## 3. 같은 문서를 다시 넣어도 같은 등급이 나오는가",
            "",
            *_table(
                (
                    "등급이 한 번이라도 달라진 과목",
                    _rate(*result.changed("baseline")),
                    _rate(*result.changed("pipeline")),
                )
            ),
            "",
            "AI를 매번 새로 불렀을 때의 숫자예요. 운영에서는 같은 입력이면 저장된 결과를 다시 써서 답이 바뀌지 않아요.",
        ]
    lines += [
        "",
        f"사용량: 그냥 LLM {_cost(plain)} · CreditBridge {_cost(ours)}",
        "",
        "## 읽을 때 주의",
        "",
        "- CreditBridge가 화면에 내보내는 인용의 0%는 원문과 안 맞거나 가르친 근거가 아닌 인용을 버리는 "
        "구조의 결과예요. 모델 자체가 덜 지어냈는지는 '검증 전' 줄로 보세요.",
        "- '적힌 모양만 다른 것'은 띄어쓰기·줄 바꿈·기호가 다르거나 이어 붙인 인용이라 환각이라고 부르기 어려워요.",
    ]
    labeled, approved = result.labeled_courses, result.approved_as_is
    if labeled:
        note = f"- 교수가 판정한 {labeled}과목 중 {approved}과목은 CreditBridge 추천을 그대로 승인한 거예요. "
        lines.append(
            note
            + "2번 표는 사실상 '예전 CreditBridge 답과 같은가'를 잰 것이라, 판단이 더 정확하다는 근거로 쓸 수 없어요."
            if approved == labeled
            else note + "그래서 2번 표는 CreditBridge 쪽에 유리하게 나올 수 있어요."
        )
        if labeled < comparison.MIN_LABELED:
            lines.append(
                f"- 교수가 판정한 과목이 {labeled}개뿐이라 2번 표는 한두 과목에도 크게 바뀌어요 "
                f"({comparison.MIN_LABELED}개 이상을 권해요). 되풀이해도 과목 수가 늘지는 않아요."
            )
    return "\n".join(lines)


def _grades(results: list[str]) -> str:
    counts = Counter(RESULTS.get(r, r) for r in results)
    return ", ".join(f"{name} {n}번" if len(results) > 1 else name for name, n in counts.most_common()) or "–"


def _concept(c: ConceptResult) -> str:
    notes = [STATUSES.get(c.status, c.status)]
    if c.shallow:
        notes.append(f"학생 {c.source_weeks}주·기준 {c.target_weeks}주라 낮춤")
    if c.status in ("taught", "partial") and not c.verified:
        notes.append("원문 근거 없어 낮춤")
    return f"  - {c.concept}: {c.coverage:.0%} ({', '.join(notes)})"


def _why(text: str, kind: str, quote: str) -> str:
    if kind == "invented":
        return f"원문에 없는 낱말: {', '.join(comparison.missing_words(text, quote)[:8])}"
    if kind == "non_teaching":
        return "원문에 있지만 선수과목·교재 칸이거나 다루지 않는다는 문장이라 근거로 치지 않음"
    if comparison.differs_only_in_spacing(text, quote):
        return "띄어쓰기·줄 바꿈·기호만 다름"
    return "떨어진 곳의 낱말을 이어 붙임"


def render_detail(details: list[Detail]) -> str:
    lines = [
        "",
        "## 과목별 결과 (강의계획서 문장이 들어 있으니 공유하기 전에 확인하세요)",
        "",
        "| 심사 건 | 교수 판정 | 판정 때 AI 추천 | 그냥 LLM | CreditBridge |",
        "| --- | --- | --- | --- | --- |",
    ]
    for d in details:
        case = d.case
        past = f"{RESULTS.get(case.past_result, '–')} ({case.past_version})" if case.past_result else "–"
        label = RESULTS.get(case.label, "–") if case.label else "–"
        lines.append(f"| #{case.evaluation_id} | {label} | {past} | {_grades(d.baseline)} | {_grades(d.pipeline)} |")
    for d in details:
        if d.disagreed is not None:
            best = d.disagreed
            lines += [
                "",
                f"#{d.case.evaluation_id}에서 CreditBridge가 교수와 다르게 추천한 까닭: "
                f"{best.course_code}, 개념 평균 {best.coverage:.0%}, 수준 {best.level} "
                f"(직접 인정은 {scoring.DIRECT_MIN:.0%} 이상이고 수준이 낮지 않아야 함)",
                *map(_concept, best.concepts),
            ]
    quotes = [(d, side, kind, quote, n) for d in details for (side, kind, quote), n in d.flagged.most_common()]
    lines += ["", f"원문과 맞지 않거나 근거로 치지 않은 인용 {len(quotes)}종류 (검증 전 AI 출력)"]
    for d, side, kind, quote, n in quotes[:MAX_QUOTES]:
        text = " ".join(quote.split())
        lines += [
            f"- #{d.case.evaluation_id} {SIDES[side]} {n}번: “{text[:200]}{'…' if len(text) > 200 else ''}”",
            f"  → {_why(d.case.text, kind, quote)}",
        ]
    if len(quotes) > MAX_QUOTES:
        lines.append(f"- … 나머지 {len(quotes) - MAX_QUOTES}종류는 줄임")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="그냥 LLM 대비 인용 정확도·추천 비교 보고서")
    parser.add_argument("--institution", required=True, help="대상 대학 이름")
    parser.add_argument("--limit", type=int, default=30, help="볼 과목 수 (기본 30)")
    parser.add_argument("--repeat", type=int, default=1, help="과목마다 되풀이할 횟수 (기본 1)")
    parser.add_argument("--detail", action="store_true", help="과목별 결과와 걸러진 인용까지 출력")
    parser.add_argument("--workers", type=int, default=6, help="동시에 하는 분석 수 (기본 6)")
    parser.add_argument("--dry-run", action="store_true", help="AI를 부르지 않고 대상 과목 수만 본다")
    args = parser.parse_args(argv)
    if min(args.limit, args.repeat, args.workers) < 1:
        parser.error("--limit, --repeat, --workers는 1 이상이어야 해요")
    if get_settings().demo_mode:
        print("데모 모드의 예시 AI로는 비교할 수 없어요 (실제 AI 설정이 필요해요).", file=sys.stderr)
        return 1
    with SessionLocal() as session:
        institution = comparison.target_institution(session, args.institution)
        if institution is None:
            print("등록된 대상 대학이 아니에요.", file=sys.stderr)
            return 1
        cases = comparison.load_cases(session, institution, args.limit)
    labeled = sum(c.label is not None for c in cases)
    calls = len(cases) * args.repeat * 2
    print(f"대상 과목 {len(cases)}건 (교수 판정 있음 {labeled}건), AI 호출 {calls}회", file=sys.stderr)
    if args.dry_run:
        return 0
    if not cases:
        print("분석이 끝난 과목이 없어요.", file=sys.stderr)
        return 1
    try:
        result = comparison.run(
            get_llm(),
            cases,
            args.workers,
            args.repeat,
            lambda done, total: print(f"  {done}/{total}", file=sys.stderr),
        )
    except LLMNotConfiguredError:
        print("AI 설정(LLM_PROVIDER에 맞는 API 키·모델)이 없어요.", file=sys.stderr)
        return 1
    print(render(result))
    if args.detail:
        print(render_detail(result.details))
    return 0 if result.runs else 1


if __name__ == "__main__":
    sys.exit(main())
