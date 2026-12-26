"""로그인 실패가 이어지는 곳을 잠시 막는다 (비밀번호 대입 방지).

- LOGIN_STREAKS: 같은 곳에서 같은 이메일로 이어서 틀리면 그곳에서만, 틀릴수록 길게 막는다.
- LOGIN_FAILURES: 같은 곳에서 이메일을 바꿔 가며 틀린 것까지 합친 상한.

주소를 바꿔 가며 한 계정을 노리는 시도는 계정에 합쳐 센다 (users.failed_logins, services/auth.py).
주소를 DB에 남기지 않으려고 웹 프로세스 메모리에만 둔다(운영은 웹 컨테이너 하나). 다시 시작하면 처음부터 센다."""

import ipaddress
import math
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass


def place_of(host: str | None) -> str:
    """접속한 곳의 이름. IPv6는 한 곳에서 주소를 수없이 바꿔 쓸 수 있어 앞 64비트로 묶는다."""
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError:
        return "unknown"
    if isinstance(ip, ipaddress.IPv6Address):
        return str(ip.ipv4_mapped or ipaddress.ip_network((int(ip), 64), strict=False))
    return str(ip)


class FailureWindow:
    """곳마다 최근에 틀린 시각을 limit개까지 기억하고, 그 limit번이 모두 seconds초 안이면 막는다."""

    def __init__(self, limit: int, seconds: int) -> None:
        self.limit = limit
        self.seconds = seconds
        self.clock: Callable[[], float] = time.monotonic
        self._hits: dict[str, deque[float]] = {}  # 틀릴 때마다 맨 뒤로 옮겨, 오래된 곳이 앞에 있다
        self._lock = threading.Lock()

    def blocked(self, key: str) -> bool:
        with self._lock:
            hits = self._hits.get(key)
            return hits is not None and len(hits) == self.limit and hits[0] > self.clock() - self.seconds

    def add(self, key: str) -> None:
        with self._lock:
            now = self.clock()
            hits = self._hits.pop(key, None) or deque(maxlen=self.limit)
            hits.append(now)
            self._hits[key] = hits
            while next(iter(self._hits.values()))[-1] <= now - self.seconds:  # 시간이 지난 곳은 잊는다
                del self._hits[next(iter(self._hits))]

    def clear(self) -> None:
        with self._lock:
            self._hits.clear()


@dataclass(frozen=True)
class Turn:
    """로그인을 한 번 해 보려 할 때의 답."""

    allowed: bool  # False면 아직 잠겨 있다 (비밀번호를 확인하지 않는다)
    failed: int  # 이어서 틀린 횟수. 이번에도 틀린다고 보고 먼저 더한 값
    wait: int  # 잠긴 시간(초). 잠기지 않았으면 0


@dataclass(frozen=True)
class _Streak:
    failed: int
    at: float  # 마지막으로 센 때
    locked_until: float


class StreakLock:
    """이메일 + 접속한 곳마다 이어서 틀린 횟수를 세고, `every`번마다 `minutes`의 다음 시간만큼 잠근다.

    비밀번호를 확인하기 전에 먼저 세고(take) 맞으면 지운다(clear). 확인한 뒤에 세면 한꺼번에 보낸 시도가
    잠기기 전에 모두 지나간다."""

    def __init__(self, every: int, minutes: tuple[int, ...], forget: int, max_keys: int = 10_000) -> None:
        self.every = every
        self.minutes = minutes  # 마지막 값이 가장 긴 잠금
        self.forget = forget  # 마지막으로 틀린 뒤 이만큼(초) 지나면 처음부터 다시 센다
        self.max_keys = max_keys  # 메모리 상한
        self.clock: Callable[[], float] = time.monotonic
        self._streaks: dict[tuple[str, str], _Streak] = {}  # 셀 때마다 맨 뒤로 옮겨, 오래된 것이 앞에 있다
        self._lock = threading.Lock()

    def lock_minutes(self, failed: int) -> int:
        """이어서 failed번 틀렸을 때 잠그는 시간(분). 잠글 차례가 아니면 0."""
        step, rest = divmod(failed, self.every)
        return self.minutes[min(step, len(self.minutes)) - 1] if step and not rest else 0

    def take(self, email: str, place: str) -> Turn:
        key, now = (email, place), self.clock()
        with self._lock:
            self._drop_old(now)
            last = self._streaks.get(key)
            if last is not None and now < last.locked_until:
                return Turn(False, last.failed, math.ceil(last.locked_until - now))
            failed = last.failed + 1 if last is not None else 1
            wait = self.lock_minutes(failed) * 60
            self._streaks.pop(key, None)
            self._streaks[key] = _Streak(failed, now, now + wait)
            return Turn(True, failed, wait)

    def _drop_old(self, now: float) -> None:
        while self._streaks:
            key, oldest = next(iter(self._streaks.items()))
            if now - oldest.at < self.forget and len(self._streaks) < self.max_keys:
                return
            del self._streaks[key]

    def clear(self, email: str, place: str) -> None:
        with self._lock:
            self._streaks.pop((email, place), None)

    def clear_email(self, email: str) -> None:
        """그 이메일을 모든 곳에서 푼다 (비밀번호를 새로 정했을 때)."""
        with self._lock:
            for key in [k for k in self._streaks if k[0] == email]:
                del self._streaks[key]

    def clear_all(self) -> None:
        with self._lock:
            self._streaks.clear()


# 같은 곳에서 같은 이메일로 이어서 5번 틀릴 때마다 1분 → 5분 → 15분 → 1시간(그 뒤로도 1시간) 잠근다
LOGIN_STREAKS = StreakLock(every=5, minutes=(1, 5, 15, 60), forget=24 * 60 * 60)
# 같은 곳에서 10분에 로그인 실패 30번이면 잠시 막는다 (학교 공용 IP도 있어 넉넉히)
LOGIN_FAILURES = FailureWindow(limit=30, seconds=600)
