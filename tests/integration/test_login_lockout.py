"""로그인 실패 잠금: 비밀번호는 그대로 두고 틀린 곳에서만 1분 → 5분 → 15분 → 1시간으로 길게 막는다.
주소를 바꿔 가며 추측하는 시도는 합쳐서 100번마다 30분 동안 모든 곳에서 막는다."""

import re
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.db.base import utcnow
from backend.models import AuditLog, User
from backend.security.throttle import LOGIN_STREAKS
from tests.conftest import csrf_of, login
from tests.integration.test_password_reset import forgot, reset_mails, smtp  # noqa: F401  (메일 대역 fixture)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """잠금 시계. clock[0]에 초를 더하면 그만큼 시간이 지난 것처럼 된다."""
    now = [1000.0]
    monkeypatch.setattr(LOGIN_STREAKS, "clock", lambda: now[0])
    return now


def visitor(address: str) -> TestClient:
    """다른 곳(인터넷 주소)에서 접속한 사람."""
    from backend.main import app

    return TestClient(app, client=(address, 50000))


def attempt(client: TestClient, email: str, password: str) -> Any:
    client.cookies.clear()
    return client.post(
        "/login", data={"email": email, "password": password, "csrf_token": csrf_of(client)}, follow_redirects=False
    )


def answer(response: Any) -> tuple[int, str]:
    found = re.search(r'<p class="text-sm text-reject">([^<]+)</p>', response.text)
    return response.status_code, found.group(1) if found else ""


def user(db: Session, email: str) -> User:
    db.expire_all()
    return db.scalars(select(User).where(User.email == email)).one()


def lockouts(db: Session, email: str) -> list[Any]:
    stmt = select(AuditLog).where(AuditLog.action.like("auth.lockout%"), AuditLog.target_id == str(user(db, email).id))
    return [log.payload_json for log in db.scalars(stmt.order_by(AuditLog.id))]


def test_lock_grows_while_password_and_sessions_stay(
    client: TestClient,
    seeded: Session,
    clock: list[float],
    smtp: list[Any],  # noqa: F811
) -> None:
    email = "rachel@msu.example"
    password_hash = user(seeded, email).password_hash
    other = visitor("198.51.100.5")
    login(other, email)  # 다른 기기에서 로그인해 둔 세션

    texts = [answer(attempt(client, email, "wrong")) for _ in range(5)]
    wrong = "이메일 또는 비밀번호가 맞지 않아요."
    assert texts == [
        (401, wrong),
        (401, wrong),
        (401, f"{wrong} 2번 더 틀리면 1분 동안 로그인할 수 없어요."),
        (401, f"{wrong} 1번 더 틀리면 1분 동안 로그인할 수 없어요."),
        (
            429,
            "이메일 또는 비밀번호를 5번 잘못 입력해 1분 동안 로그인할 수 없어요. "
            "비밀번호를 잊었다면 아래에서 재설정해 주세요.",
        ),
    ]
    locked = "로그인 실패가 이어져 잠시 잠겼어요. {} 뒤에 다시 시도해 주세요."
    assert answer(attempt(client, email, "demo1234")) == (429, locked.format("1분"))  # 맞는 비밀번호도 잠시 안 된다
    clock[0] += 18
    assert answer(attempt(client, email, "demo1234")) == (429, locked.format("42초"))

    for wait, minutes in ((42, 5), (5 * 60, 15), (15 * 60, 60), (60 * 60, 60)):  # 잠금이 풀린 뒤 다시 5번씩
        clock[0] += wait
        texts = [answer(attempt(client, email, "wrong")) for _ in range(5)]
        assert f"1번 더 틀리면 {minutes}분 동안" in texts[3][1]
        assert texts[4][0] == 429 and f"{minutes}분 동안 로그인할 수 없어요" in texts[4][1]
    assert answer(attempt(client, email, "demo1234")) == (429, locked.format("60분"))
    assert lockouts(seeded, email) == [
        {"failed": 5, "minutes": 1},
        {"failed": 10, "minutes": 5},
        {"failed": 15, "minutes": 15},
        {"failed": 20, "minutes": 60},
        {"failed": 25, "minutes": 60},
    ]

    # 25번을 틀려도 비밀번호·다른 기기의 로그인은 그대로고, 재설정 메일도 가지 않는다
    assert user(seeded, email).password_hash == password_hash and user(seeded, email).failed_logins == 25
    assert other.get("/review").status_code == 200
    assert reset_mails(smtp) == []
    clock[0] += 60 * 60
    assert attempt(client, email, "demo1234").status_code == 303
    assert user(seeded, email).failed_logins == 0
    texts = [answer(attempt(client, email, "wrong")) for _ in range(4)]
    assert "1번 더 틀리면 1분 동안" in texts[3][1]  # 성공하면 처음(1분)부터 다시 센다


def test_stranger_elsewhere_cannot_lock_out_the_owner(client: TestClient, seeded: Session, clock: list[float]) -> None:
    """남이 이메일만 알고 일부러 계속 틀려도, 본인은 자기 자리에서 바로 로그인한다."""
    email = "dkim@msu.example"
    stranger = visitor("203.0.113.9")
    for wait in (0, 60, 5 * 60, 15 * 60):
        clock[0] += wait
        for _ in range(5):
            attempt(stranger, email, "wrong")
    assert answer(attempt(stranger, email, "wrong"))[0] == 429
    assert attempt(client, email, "demo1234").headers["location"] == "/professor"
    assert answer(attempt(stranger, email, "demo1234"))[0] == 429  # 본인이 들어와도 틀린 곳은 계속 잠겨 있다


def test_unknown_and_inactive_emails_get_the_same_answers(client: TestClient, seeded: Session) -> None:
    user(seeded, "jiwon@student.example").is_active = False
    seeded.commit()
    emails = ["rachel@msu.example", "nobody@msu.example", "jiwon@student.example"]
    answers = [
        [answer(attempt(visitor(f"203.0.113.{n}"), email, "wrong")) for _ in range(6)]
        for n, email in enumerate(emails, 1)
    ]
    assert answers[0] == answers[1] == answers[2]
    assert [status for status, _ in answers[0]] == [401, 401, 401, 401, 429, 429]


def test_guessing_from_many_places_locks_everywhere_for_a_while(client: TestClient, seeded: Session) -> None:
    email = "dkim@msu.example"
    user(seeded, email).failed_logins = 99  # 여러 곳에서 이어서 99번 틀린 뒤
    seeded.commit()
    locked = "로그인 실패가 이어져 잠시 잠겼어요. 30분 뒤에 다시 시도해 주세요."
    assert answer(attempt(visitor("203.0.113.9"), email, "wrong")) == (429, locked)
    for _ in range(6):  # 본인도 잠시 못 들어온다. 이때는 확인하지 않으므로 본인 자리의 횟수로 세지 않는다
        assert answer(attempt(client, email, "demo1234")) == (429, locked)
    assert lockouts(seeded, email) == [{"failed": 100, "minutes": 30, "everywhere": True}]
    login(client, "admin@msu.example")
    assert "로그인 잠김" in client.get("/admin/accounts", params={"q": email}).text

    user(seeded, email).locked_until = utcnow() - timedelta(seconds=1)  # 30분이 지난 것처럼
    seeded.commit()
    assert "로그인 잠김" not in client.get("/admin/accounts", params={"q": email}).text
    assert attempt(client, email, "demo1234").status_code == 303
    owner = user(seeded, email)
    assert owner.failed_logins == 0 and owner.locked_until is None


def test_guesses_sent_at_once_are_not_all_checked(client: TestClient, seeded: Session) -> None:
    """한꺼번에 보내도 비밀번호를 확인해 주는 것은 5번뿐이다 (확인하기 전에 먼저 센다)."""

    def guess(n: int) -> int:
        return attempt(visitor("203.0.113.9"), "rachel@msu.example", f"wrong-{n}").status_code

    with ThreadPoolExecutor(12) as pool:
        statuses = list(pool.map(guess, range(12)))
    assert user(seeded, "rachel@msu.example").failed_logins == 5
    assert statuses.count(401) == 4 and statuses.count(429) == 8


def test_new_password_from_mail_unlocks_at_once(
    client: TestClient,
    seeded: Session,
    smtp: list[Any],  # noqa: F811
) -> None:
    email = "rachel@msu.example"
    for _ in range(5):
        attempt(client, email, "forgotten")
    assert answer(attempt(client, email, "demo1234"))[0] == 429
    forgot(client, email)
    body = reset_mails(smtp)[0].get_content()
    path = re.search(r"https://cb\.test(/account/reset\?token=\S+)", body).group(1)  # type: ignore[union-attr]
    client.cookies.clear()
    page = client.get(path).text
    token = re.search(r'name="token" value="([^"]+)"', page).group(1)  # type: ignore[union-attr]
    new = "fresh-password-1"
    r = client.post(
        "/account/reset",
        data={"token": token, "new": new, "confirm": new, "csrf_token": csrf_of(client, path)},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert attempt(client, email, new).status_code == 303  # 기다리지 않아도 된다


def test_password_from_admin_unlocks_at_once(client: TestClient, seeded: Session) -> None:
    email = "dkim@msu.example"
    professor = visitor("198.51.100.5")
    for _ in range(5):
        attempt(professor, email, "forgotten")
    token = login(client, "admin@msu.example")
    r = client.post("/admin/data/password-reset", data={"email": email, "csrf_token": token})
    temp = re.search(r'font-mono text-\[17px\]">([^<]+)</code>', r.text).group(1)  # type: ignore[union-attr]
    assert attempt(professor, email, temp).headers["location"] == "/account/password"


def test_pressing_login_while_locked_does_not_block_others_there(client: TestClient, seeded: Session) -> None:
    """같은 학교 네트워크에서 한 사람이 잠긴 채 계속 눌러도, 같은 곳의 다른 사람은 로그인할 수 있다."""
    for _ in range(45):
        attempt(client, "rachel@msu.example", "wrong")
    assert attempt(client, "dkim@msu.example", "demo1234").status_code == 303
