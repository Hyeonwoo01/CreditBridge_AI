"""'그냥 LLM' 대비 환각·오추천 비교 보고서. 실제 AI를 과목마다 두 번 부르므로 비용이 든다. DB에는 저장하지 않는다.

실행 예 (운영 서버):
  docker compose -f docker-compose.prod.yml exec web uv run --no-group dev \\
    python -m scripts.compare_baseline --institution "NYU Stern"
  --limit 30     볼 과목 수 (교수 판정이 있는 과목부터)
  --workers 6    동시에 부르는 과목 수 (요청 한도에 걸리면 줄인다)
  --dry-run      AI를 부르지 않고 대상 과목 수만 본다

무엇을 어떻게 재는지와 한계는 backend/services/baseline_comparison.py 맨 위 설명에 있다.
"""

import argparse
import sys

from backend.ai.llm_client import get_llm
from backend.config import get_settings
from backend.db.session import SessionLocal
from backend.errors import LLMNotConfiguredError
from backend.services import baseline_comparison as comparison
from backend.services.baseline_comparison import Comparison, Side
from backend.services.jobs import estimate_cost


def _rate(part: int, whole: int) -> str:
    return f"{part / whole:.1%} ({part}/{whole})" if whole else "–"


def _cost(side: Side) -> str:
    cost = estimate_cost(side.input_tokens, side.output_tokens)
    tokens = f"{side.input_tokens + side.output_tokens:,} 토큰"
    return tokens if cost is None else f"{tokens} (${cost:.4f})"


def render(result: Comparison) -> str:
    plain, ours = result.baseline, result.pipeline
    lines = [
        "# 그냥 LLM과 CreditBridge 분석 비교",
        "",
        f"모델 {result.model} · 과목 {result.cases}건 (AI 호출 실패로 뺀 과목 {result.failed}건)",
        "",
        "## 1. 인용 환각 (정답 라벨이 필요 없는 지표)",
        "",
        "| 지표 | 그냥 LLM | CreditBridge |",
        "| --- | --- | --- |",
        f"| 화면에 나가는 인용 중 원문에 없는 것 | {_rate(plain.shown.fabricated, plain.shown.total)} "
        f"| {_rate(ours.shown.fabricated, ours.shown.total)} |",
        f"| 원문에 없는 인용이 하나라도 보이는 과목 | {_rate(plain.shown.cases_with_fabricated, result.cases)} "
        f"| {_rate(ours.shown.cases_with_fabricated, result.cases)} |",
        f"| 화면에 나가는 인용 중 가르친 근거가 아닌 것 | {_rate(plain.shown.non_teaching, plain.shown.total)} "
        f"| {_rate(ours.shown.non_teaching, ours.shown.total)} |",
        f"| (참고) 검증 전 AI 출력에서 원문에 없는 인용 | {_rate(plain.raw.fabricated, plain.raw.total)} "
        f"| {_rate(ours.raw.fabricated, ours.raw.total)} |",
        f"| 후보 목록에 없는 과목을 답한 과목 | {_rate(plain.unknown_courses, result.cases)} "
        f"| {_rate(ours.unknown_courses, result.cases)} (표시 전에 버림) |",
        "",
        "## 2. 판단 (교수의 마지막 판정과 비교)",
        "",
    ]
    if plain.labeled == 0:
        lines.append("교수 판정이 있는 과목이 없어 비교하지 못했어요.")
    else:
        lines += [
            "| 지표 | 그냥 LLM | CreditBridge |",
            "| --- | --- | --- |",
            f"| 등급 일치 (보류는 불일치로 셈) | {_rate(plain.agreed, plain.labeled)} "
            f"| {_rate(ours.agreed, ours.labeled)} |",
            f"| 등급 일치 (보류를 뺀 것 중) | {_rate(plain.agreed, plain.labeled - plain.held)} "
            f"| {_rate(ours.agreed, ours.labeled - ours.held)} |",
            f"| 정보 부족으로 보류 | {_rate(plain.held, plain.labeled)} | {_rate(ours.held, ours.labeled)} |",
            f"| 교수보다 높은 등급 추천 (오인정 위험) | {_rate(plain.over, plain.labeled)} "
            f"| {_rate(ours.over, ours.labeled)} |",
            f"| 신뢰도 '상' 인정 추천이 틀림 | {_rate(plain.strong_wrong, plain.strong)} "
            f"| {_rate(ours.strong_wrong, ours.strong)} |",
            f"| 직접 인정은 맞지만 대상 과목이 다름 | {plain.wrong_course}건 | {ours.wrong_course}건 |",
        ]
    lines += [
        "",
        f"사용량: 그냥 LLM {_cost(plain)} · CreditBridge {_cost(ours)}",
        "",
        "## 읽을 때 주의",
        "",
        "- CreditBridge가 화면에 내보내는 인용의 0%는 원문에 없거나 가르친 근거가 아닌 인용을 버리는 구조의 결과예요. "
        "모델 자체가 덜 지어냈는지는 '검증 전' 줄로 보세요.",
        "- '원문에 없는 인용'에는 지어낸 문장뿐 아니라 낱말을 바꿔 쓴 인용도 들어가요.",
    ]
    if plain.labeled:
        lines.append(
            f"- 교수는 CreditBridge의 AI 추천을 보고 판정했어요 (추천 그대로 승인 {result.approved_as_is}/"
            f"{plain.labeled}건). 그래서 2번 표는 CreditBridge 쪽에 유리하게 나올 수 있어요."
        )
        if plain.labeled < comparison.MIN_LABELED:
            lines.append(
                f"- 교수 판정이 {plain.labeled}건뿐이라 2번 표는 한두 건에도 크게 바뀌어요 "
                f"({comparison.MIN_LABELED}건 이상을 권해요)."
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="그냥 LLM 대비 환각·오추천 비교 보고서")
    parser.add_argument("--institution", required=True, help="대상 대학 이름")
    parser.add_argument("--limit", type=int, default=30, help="볼 과목 수 (기본 30)")
    parser.add_argument("--workers", type=int, default=6, help="동시에 부르는 과목 수 (기본 6)")
    parser.add_argument("--dry-run", action="store_true", help="AI를 부르지 않고 대상 과목 수만 본다")
    args = parser.parse_args(argv)
    if args.limit < 1 or args.workers < 1:
        parser.error("--limit와 --workers는 1 이상이어야 해요")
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
    print(f"대상 과목 {len(cases)}건 (교수 판정 있음 {labeled}건), AI 호출 {len(cases) * 2}회", file=sys.stderr)
    if args.dry_run:
        return 0
    if not cases:
        print("분석이 끝난 과목이 없어요.", file=sys.stderr)
        return 1
    try:
        result = comparison.run(
            get_llm(), cases, args.workers, lambda done, total: print(f"  {done}/{total}", file=sys.stderr)
        )
    except LLMNotConfiguredError:
        print("AI 설정(LLM_PROVIDER에 맞는 API 키·모델)이 없어요.", file=sys.stderr)
        return 1
    print(render(result))
    return 0 if result.cases else 1


if __name__ == "__main__":
    sys.exit(main())
