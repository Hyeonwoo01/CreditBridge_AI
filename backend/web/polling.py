"""기다리는 화면(성적표 읽기·AI 분석)의 자동 새로고침.

화면은 자기 주소로 4초마다 다시 묻고(HTMX), 끝났으면 서버가 화면 전체를 새로 부르게 한다. 일부만 바꾸면 합계·진행
단계·버튼이 예전 그대로 남아서다. 화면이 묻는 조건과 서버의 답은 같은 값이어야 한다. 다르면 새로고침이 끝나지 않는다.
저장하지 않은 글이나 고른 파일이 있으면 app.js가 새로고침을 미룬다."""

from fastapi import Request, Response

# 화면과 같은 주소로 묻는다. 그 답이 브라우저에 저장되면 뒤로 가기 때 화면 대신 나올 수 있어 막는다
NO_STORE = {"Cache-Control": "no-store"}


def is_poll(request: Request) -> bool:
    """화면을 여는 것이 아니라, 열려 있는 화면이 끝났는지 다시 묻는 요청인지."""
    return "HX-Request" in request.headers


def answer(waiting: bool) -> Response:
    return Response(status_code=204, headers=NO_STORE if waiting else {**NO_STORE, "HX-Refresh": "true"})
