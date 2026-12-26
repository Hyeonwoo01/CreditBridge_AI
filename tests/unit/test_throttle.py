"""로그인을 막는 규칙: 틀린 곳에서만, 틀릴수록 길게 (backend/security/throttle.py)."""

import threading

import pytest

from backend.security.throttle import FailureWindow, StreakLock, place_of

HOME, CAFE = "198.51.100.5", "203.0.113.9"


def make(**options: int) -> tuple[StreakLock, list[float]]:
    lock = StreakLock(every=5, minutes=(1, 5, 15, 60), **{"forget": 24 * 60 * 60, **options})
    now = [1000.0]
    lock.clock = lambda: now[0]
    return lock, now


def test_waits_grow_and_stay_at_the_longest() -> None:
    lock, now = make()
    waits = []
    while len(waits) < 6:
        turn = lock.take("a@x.example", HOME)
        assert turn.allowed
        if turn.wait:
            waits.append(turn.wait // 60)
            now[0] += turn.wait - 1  # 끝나기 1초 전까지는 확인도, 세지도 않는다
            refused = lock.take("a@x.example", HOME)
            assert (refused.allowed, refused.failed, refused.wait) == (False, turn.failed, 1)
            now[0] += 1
    assert waits == [1, 5, 15, 60, 60, 60]


def test_only_the_failing_place_and_email_are_locked() -> None:
    lock, _ = make()
    for _i in range(5):
        lock.take("a@x.example", CAFE)
    assert not lock.take("a@x.example", CAFE).allowed
    assert lock.take("a@x.example", HOME).failed == 1  # 다른 곳의 본인
    assert lock.take("b@x.example", CAFE).failed == 1  # 같은 곳의 다른 사람


def test_clear_starts_over() -> None:
    lock, _ = make()
    for place in (HOME, CAFE):
        for _i in range(5):
            lock.take("a@x.example", place)
    lock.clear("a@x.example", HOME)  # 로그인에 성공한 곳만
    assert lock.take("a@x.example", HOME).failed == 1
    assert not lock.take("a@x.example", CAFE).allowed
    lock.clear_email("a@x.example")  # 비밀번호를 새로 정하면 모든 곳
    assert lock.take("a@x.example", CAFE).failed == 1


def test_old_failures_are_forgotten() -> None:
    lock, now = make(forget=3600)
    for _i in range(4):
        lock.take("a@x.example", HOME)
    now[0] += 3599
    assert lock.take("a@x.example", HOME).wait == 60  # 아직 이어서 센다 (5번째)
    now[0] += 3600
    assert lock.take("a@x.example", HOME).failed == 1


def test_memory_is_bounded_by_dropping_the_oldest() -> None:
    lock, now = make(max_keys=3)
    for n in range(4):
        now[0] += 1
        lock.take(f"{n}@x.example", HOME)
    now[0] += 1
    assert lock.take("3@x.example", HOME).failed == 2  # 최근 것은 남는다
    assert lock.take("0@x.example", HOME).failed == 1  # 가장 오래된 것부터 지운다


def test_attempts_sent_at_once_cannot_slip_past_the_lock() -> None:
    lock, _ = make()
    start, allowed = threading.Barrier(40), []

    def attempt() -> None:
        start.wait()
        allowed.append(lock.take("a@x.example", HOME).allowed)

    threads = [threading.Thread(target=attempt) for _i in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert allowed.count(True) == 5


def make_window(limit: int, seconds: int) -> tuple[FailureWindow, list[float]]:
    window, now = FailureWindow(limit, seconds), [0.0]
    window.clock = lambda: now[0]
    return window, now


def test_window_blocks_only_while_all_recent_failures_are_inside() -> None:
    window, now = make_window(limit=3, seconds=600)
    for at in (0, 100, 200):
        now[0] = at
        assert not window.blocked(HOME)
        window.add(HOME)
    assert window.blocked(HOME) and not window.blocked(CAFE)
    now[0] = 599
    assert window.blocked(HOME)
    now[0] = 600  # 첫 실패가 10분 밖으로 나가면 풀린다
    assert not window.blocked(HOME)
    window.add(HOME)
    assert window.blocked(HOME)  # 그 뒤로도 최근 3번(100·200·600초)이 10분 안이면 막는다


def test_window_forgets_places_that_never_came_back() -> None:
    window, now = make_window(limit=30, seconds=600)
    for n in range(12_000):  # 1초마다 처음 보는 곳에서 한 번씩
        now[0] += 1
        window.add(f"place-{n}")
    assert len(window._hits) == 600  # 최근 10분만 기억한다


@pytest.mark.parametrize(
    ("host", "place"),
    [
        ("203.0.113.9", "203.0.113.9"),
        ("::ffff:203.0.113.9", "203.0.113.9"),  # IPv6 모양으로 온 IPv4
        ("2001:db8:1:2:aaaa::1", "2001:db8:1:2::/64"),  # 같은 곳에서 뒷자리만 바꾼 주소는 한 곳
        ("2001:db8:1:2:bbbb::9", "2001:db8:1:2::/64"),
        ("2001:db8:1:3::1", "2001:db8:1:3::/64"),
        ("fe80::1%eth0", "fe80::/64"),
        ("testclient", "unknown"),
        ("9" * 5000, "unknown"),
        (None, "unknown"),
    ],
)
def test_place_of(host: str | None, place: str) -> None:
    assert place_of(host) == place
