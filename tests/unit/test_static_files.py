"""배포하면 방문자 브라우저가 바로 새 CSS·JS를 받게: 주소에 내용 번호를 붙이고, 번호가 맞을 때만 오래 보관하게 한다."""

import os
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.main import app
from backend.web import static_files
from backend.web.static_files import static_url

TEMPLATES = Path(__file__).resolve().parents[2] / "frontend" / "templates"


def test_address_changes_only_with_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(static_files, "STATIC", tmp_path)
    css = tmp_path / "app.css"
    css.write_text("a{color:red}")
    first = static_url("app.css")
    assert re.fullmatch(r"/static/app\.css\?v=[0-9a-f]{8}", first)
    os.utime(css, (1, 1))  # 같은 내용을 다시 배포해 고친 시각만 바뀜
    assert static_url("app.css") == first
    css.write_text("a{color:blue}")
    assert static_url("app.css") != first


def test_only_the_current_address_is_kept_long() -> None:
    client = TestClient(app)
    current = client.get(static_url("css/app.css"))
    assert current.status_code == 200
    assert current.headers["cache-control"] == "public, max-age=31536000, immutable"
    for address in ("/static/css/app.css", "/static/css/app.css?v=00000000"):
        other = client.get(address)
        assert other.status_code == 200 and other.headers["cache-control"] == "no-cache"
    unchanged = client.get("/static/css/app.css", headers={"If-None-Match": current.headers["etag"]})
    assert unchanged.status_code == 304 and unchanged.headers["cache-control"] == "no-cache"


def test_templates_use_static_function() -> None:
    """템플릿에 /static/ 주소를 직접 적으면 배포 뒤에도 브라우저가 예전 파일을 쓸 수 있다. 홈 화면 앱 정보만 예외다."""
    direct = {
        m for f in TEMPLATES.rglob("*.html") for m in re.findall(r"/static/[\w./-]+", f.read_text(encoding="utf-8"))
    }
    assert direct == {"/static/manifest.webmanifest"}
