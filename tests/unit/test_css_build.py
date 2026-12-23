"""템플릿이 쓰는 클래스가 빌드된 CSS에 모두 있는지 본다. scripts/build_css.sh를 빼먹으면 화면 배치만 조용히 어긋난다."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NO_STYLE = {"group"}  # Tailwind가 부모를 가리키는 표시일 뿐 스타일이 없다
OWN_STYLE = {"report_pdf.html"}  # PDF용 스타일을 파일 안에 따로 둔다


def _used_classes() -> dict[str, str]:
    """템플릿에 그대로 적힌 클래스 이름 → 쓰는 파일. {{ }} 안에서 고르는 이름은 보지 않는다."""
    used: dict[str, str] = {}
    for path in sorted((ROOT / "frontend/templates").rglob("*.html")):
        if path.name in OWN_STYLE:
            continue
        text = re.sub(r"\{%.*?%\}|\{#.*?#\}", " ", path.read_text(encoding="utf-8"), flags=re.S)
        for value in re.findall(r'\bclass="((?:\{\{.*?\}\}|[^"])*)"', text, flags=re.S):
            for name in re.sub(r"\S*\{\{.*?\}\}\S*", " ", value, flags=re.S).split():
                used.setdefault(name, path.name)
    return used


def test_template_classes_are_in_built_css() -> None:
    css = (ROOT / "frontend/static/css/app.css").read_text(encoding="utf-8")
    built = {re.sub(r"\\(.)", r"\1", name) for name in re.findall(r"\.((?:\\.|[\w-])+)", css)}
    missing = {name: page for name, page in _used_classes().items() if name not in built | NO_STYLE}
    assert not missing, f"scripts/build_css.sh로 app.css를 다시 빌드하세요: {missing}"
