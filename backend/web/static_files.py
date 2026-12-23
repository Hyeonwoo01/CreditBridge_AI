"""화면 파일(CSS·JS·이미지)의 주소와 보관 기간.

브라우저는 한 번 받은 파일을 며칠 동안 다시 묻지 않고 쓰기도 해서, 배포한 뒤에도 예전 CSS로 보일 수 있다.
그래서 주소 뒤에 파일 내용으로 만든 번호를 붙인다(/static/css/app.css?v=3da47d9d). 내용이 바뀌면 주소도 바뀌어
방문자가 바로 새 파일을 받고, 그대로면 주소도 그대로라 다시 받지 않는다.
"""

import hashlib
import os
from functools import lru_cache
from pathlib import Path

from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

STATIC = Path(__file__).resolve().parents[2] / "frontend" / "static"


@lru_cache(maxsize=256)
def _version(file: Path, modified_ns: int) -> str:
    """파일 내용으로 만든 번호. 고친 시각이 그대로면 다시 읽지 않는다 (개발하며 CSS를 다시 빌드하면 바로 바뀐다)."""
    return hashlib.sha256(file.read_bytes()).hexdigest()[:8]


def static_url(path: str) -> str:
    """템플릿의 static('css/app.css'): 지금 내용의 번호를 붙인 주소."""
    file = STATIC / path
    return f"/static/{path}?v={_version(file, file.stat().st_mtime_ns)}"


class VersionedStaticFiles(StaticFiles):
    """번호가 지금 내용과 맞는 주소만 오래(1년) 보관하게 한다. 번호가 없거나 예전 번호면 쓸 때마다 바뀌었는지 묻게 한다
    (그대로면 304라 다시 받지는 않는다)."""

    def file_response(
        self, full_path: str | os.PathLike[str], stat_result: os.stat_result, scope: Scope, status_code: int = 200
    ) -> Response:
        response = super().file_response(full_path, stat_result, scope, status_code)
        current = f"v={_version(Path(full_path), stat_result.st_mtime_ns)}"
        fresh = scope["query_string"] == current.encode()
        response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if fresh else "no-cache"
        return response
