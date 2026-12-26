"""로그인, 비밀번호 변경·재설정, 로그인 실패 잠금.

로그인 실패: 잠시 막기만 하고 비밀번호는 건드리지 않는다. 비밀번호를 무효로 하면 이메일만 아는 남이 일부러 틀려
그 계정을 못 쓰게 만들 수 있다. 그래서 잠금도 틀린 곳에만 걸고 틀릴수록 길게 한다. 다만 주소를 바꿔 가며 추측하면
틀린 곳만 막아서는 소용이 없어, 계정에 합쳐 센 횟수가 많아지면 모든 곳에서 막는다. 성공·재설정하면 횟수는 0이 된다.

재설정 링크는 서버에 저장하지 않는 서명 토큰이다(itsdangerous). 30분 동안 유효하고, 토큰에 비밀번호 해시의
지문을 넣어 비밀번호가 바뀌면(재설정 완료 포함) 더는 쓸 수 없다 — 한 번만 쓸 수 있는 링크.
"""

import math
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import quote

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy.orm import Session

from backend.config import Settings, get_settings
from backend.db.base import utcnow
from backend.errors import CreditBridgeError, NotFoundError, PermissionDeniedError
from backend.i18n import N_, normalize, use_locale
from backend.i18n import gettext as tr
from backend.models import User
from backend.models.enums import Role
from backend.repositories import audit as audit_repo
from backend.repositories import users as user_repo
from backend.security.session import password_fingerprint
from backend.security.throttle import LOGIN_FAILURES, LOGIN_STREAKS, Turn
from backend.services import audit, notifications

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


# 틀린 곳만 막는 횟수와 시간은 security/throttle.py에 있다
ACCOUNT_LOCK_EVERY = 100  # 어디서든 이어서 이만큼 틀릴 때마다 모든 곳에서 막는다 (users.failed_logins)
ACCOUNT_LOCK_MINUTES = 30
WRONG_PASSWORD = N_("이메일 또는 비밀번호가 맞지 않아요.")
INACTIVE = N_("비활성화된 계정이에요. 다시 쓰려면 소속 기관 관리자에게 요청해 주세요.")


@dataclass(frozen=True)
class LoginAttempt:
    user: User | None = None  # 성공했을 때만
    error: str = ""
    status_code: int = 200


def login_attempt(session: Session, email: str, password: str, place: str) -> LoginAttempt:
    """place는 접속한 곳(throttle.place_of). 없는 이메일과 비활성 계정도 똑같이 세고 똑같이 안내해,
    그 이메일이 가입돼 있는지 드러나지 않게 한다."""
    if LOGIN_FAILURES.blocked(place):
        return LoginAttempt(error=tr("로그인 시도가 너무 많아요. 10분 뒤에 다시 시도해 주세요."), status_code=429)
    email = email.strip().lower()[:255]
    user = user_repo.get_by_email(session, email)
    now = utcnow()
    if user is not None and user.locked_until is not None and user.locked_until > now:
        return _locked(math.ceil((user.locked_until - now).total_seconds()))
    turn = LOGIN_STREAKS.take(email, place)
    if not turn.allowed:
        return _locked(turn.wait)
    if user is not None and _matches(user.password_hash, password):
        LOGIN_STREAKS.clear(email, place)
        if not user.is_active:
            return LoginAttempt(error=tr(INACTIVE), status_code=403)
        user.failed_logins, user.locked_until = 0, None
        return LoginAttempt(user=user)
    if user is None:
        _hasher.hash(password)  # 있는 계정과 같은 시간이 걸리게
    LOGIN_FAILURES.add(place)  # 비밀번호를 확인한 시도만 센다 (잠긴 사람이 다시 눌러도 같은 곳의 남이 막히지 않게)
    if user is not None and user.is_active and _count_failure(session, user, turn):
        return _locked(ACCOUNT_LOCK_MINUTES * 60)
    return _wrong(turn)


def _matches(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def _locked(seconds: int) -> LoginAttempt:
    if seconds < 60:
        error = tr("로그인 실패가 이어져 잠시 잠겼어요. {n}초 뒤에 다시 시도해 주세요.", n=seconds)
    else:
        error = tr("로그인 실패가 이어져 잠시 잠겼어요. {n}분 뒤에 다시 시도해 주세요.", n=math.ceil(seconds / 60))
    return LoginAttempt(error=error, status_code=429)


def _wrong(turn: Turn) -> LoginAttempt:
    if turn.wait:
        error = tr(
            "이메일 또는 비밀번호를 {n}번 잘못 입력해 {minutes}분 동안 로그인할 수 없어요. "
            "비밀번호를 잊었다면 아래에서 재설정해 주세요.",
            n=turn.failed,
            minutes=turn.wait // 60,
        )
        return LoginAttempt(error=error, status_code=429)
    left = LOGIN_STREAKS.every - turn.failed % LOGIN_STREAKS.every
    if left > 2:
        return LoginAttempt(error=tr(WRONG_PASSWORD), status_code=401)
    minutes = LOGIN_STREAKS.lock_minutes(turn.failed + left)
    hint = tr("{n}번 더 틀리면 {minutes}분 동안 로그인할 수 없어요.", n=left, minutes=minutes)
    return LoginAttempt(error=f"{tr(WRONG_PASSWORD)} {hint}", status_code=401)


def _count_failure(session: Session, user: User, turn: Turn) -> bool:
    """계정에 실패를 더하고 잠금을 감사 로그에 남긴다. 이번 실패로 모든 곳에서 막았으면 True."""
    count = user_repo.add_failed_login(session, user.id)
    everywhere = count % ACCOUNT_LOCK_EVERY == 0
    if everywhere:
        user.locked_until = utcnow() + timedelta(minutes=ACCOUNT_LOCK_MINUTES)
        lock = {"failed": count, "minutes": ACCOUNT_LOCK_MINUTES, "everywhere": True}
    else:
        lock = {"failed": turn.failed, "minutes": turn.wait // 60}
    if everywhere or turn.wait:
        audit.record(session, user, "auth.lockout", "user", str(user.id), **lock)
    session.commit()
    return everywhere


def ensure_not_demo() -> None:
    """공개 데모에서는 방문자 한 명이 데모 계정을 못 쓰게 만들 수 있는 동작을 막는다."""
    if get_settings().demo_mode:
        raise CreditBridgeError(tr("공개 데모에서는 비밀번호와 계정 상태를 바꿀 수 없어요."))


# 헷갈리는 글자(0·O·1·l·I)를 뺀 임시 비밀번호 글자
_TEMP_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
MIN_PASSWORD_LENGTH = 10


def temporary_password(length: int = 12) -> str:
    return "".join(secrets.choice(_TEMP_ALPHABET) for _ in range(length))


def _check_new(new: str, confirm: str) -> None:
    if len(new) < MIN_PASSWORD_LENGTH:
        raise CreditBridgeError(tr("새 비밀번호는 {n}자 이상으로 정해 주세요.", n=MIN_PASSWORD_LENGTH))
    if new != confirm:
        raise CreditBridgeError(tr("새 비밀번호 확인이 일치하지 않아요."))


def change_password(session: Session, user: User, current: str, new: str, confirm: str) -> None:
    """현재 비밀번호를 확인하고 바꾼다. 임시 비밀번호로 만든 계정은 여기서 변경 표시가 풀린다."""
    ensure_not_demo()
    if not _matches(user.password_hash, current):
        raise CreditBridgeError(tr("현재 비밀번호가 맞지 않아요."))
    _check_new(new, confirm)
    if new == current:
        raise CreditBridgeError(tr("지금과 다른 비밀번호로 정해 주세요."))
    user.password_hash = _hasher.hash(new)
    user.must_change_password = False
    audit.record(session, user, "auth.password_change", "user", str(user.id))
    session.commit()


# ---------- 비밀번호 재설정·설정 링크 ----------

RESET_MAX_AGE = 30 * 60  # 초: 본인이 요청한 링크
SETUP_MAX_AGE = 72 * 60 * 60  # 초: 새 계정·관리자 초기화 링크 (바로 메일을 못 볼 수 있어 길게)
RESET_COOLDOWN = timedelta(minutes=5)  # 같은 계정에 재설정 메일을 연달아 보내지 않는다

# 메일 종류 → (토큰 용도, 제목, 첫 줄, 마지막 안내)
_MAILS = {
    "reset": (
        "reset",
        N_("[CreditBridge] 비밀번호 재설정"),
        N_("CreditBridge AI 비밀번호 재설정 요청을 받았어요."),
        N_("요청하지 않았다면 이 메일을 무시하세요. 비밀번호는 바뀌지 않아요."),
    ),
    "admin": (
        "setup",
        N_("[CreditBridge] 비밀번호 재설정"),
        N_("기관 관리자가 CreditBridge AI 비밀번호를 초기화했어요. 이전 비밀번호는 더 이상 쓸 수 없어요."),
        N_("초기화를 요청한 적이 없다면 기관 관리자에게 문의해 주세요."),
    ),
    "welcome": (
        "setup",
        N_("[CreditBridge] 계정이 만들어졌어요"),
        N_("CreditBridge AI 계정이 만들어졌어요. 로그인 이메일은 이 메일을 받은 주소예요."),
        N_("모르는 계정이라면 이 메일을 무시하고 기관 관리자에게 알려 주세요."),
    ),
}


def _serializer(settings: Settings) -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.session_secret, salt="password-reset")


def reset_token(user: User, settings: Settings | None = None, purpose: str = "reset") -> str:
    data = {"u": user.id, "p": password_fingerprint(user), "k": purpose}
    return _serializer(settings or get_settings()).dumps(data)


def user_for_reset_token(session: Session, token: str, settings: Settings | None = None) -> User | None:
    """유효한 토큰의 사용자. 서명이 틀렸거나 기한(재설정 30분, 계정 설정 72시간)이 지났거나
    이미 비밀번호가 바뀌었으면 None."""
    try:
        data, signed_at = _serializer(settings or get_settings()).loads(
            token, max_age=max(RESET_MAX_AGE, SETUP_MAX_AGE), return_timestamp=True
        )
    except BadSignature:  # 만료(SignatureExpired)도 여기에 포함된다
        return None
    if not isinstance(data, dict) or not isinstance(data.get("u"), int):
        return None
    limit = SETUP_MAX_AGE if data.get("k") == "setup" else RESET_MAX_AGE
    if (datetime.now(signed_at.tzinfo) - signed_at).total_seconds() > limit:
        return None
    user = user_repo.get_by_id(session, data["u"])
    if user is None or not user.is_active or data.get("p") != password_fingerprint(user):
        return None
    return user


def request_reset(session: Session, email: str) -> int | None:
    """재설정 메일을 보낼 사용자 id. 없는 이메일이거나 방금 보냈으면 None (화면에는 같은 안내를 보여준다)."""
    user = user_repo.get_by_email(session, email)
    if user is None or not user.is_active:
        return None
    last = audit_repo.last_at(session, user.id, "auth.password_reset_request")
    if last is not None and utcnow() - last < RESET_COOLDOWN:
        return None
    audit.record(session, user, "auth.password_reset_request", "user", str(user.id))
    session.commit()
    return user.id


def send_reset_email(session: Session, user_id: int, settings: Settings | None = None, kind: str = "reset") -> bool:
    """작업 큐에서 부른다. 토큰은 여기서 만들어 메일로만 보낸다(DB·작업 큐·로그에 남기지 않는다).
    kind: reset(본인 요청) / admin(관리자 초기화) / welcome(새 계정)."""
    settings = settings or get_settings()
    user = user_repo.get_by_id(session, user_id)
    if user is None or not user.is_active:
        return False
    purpose, subject, intro, outro = _MAILS[kind]
    token = reset_token(user, settings, purpose)
    link = f"{settings.app_base_url.rstrip('/')}/account/reset?token={quote(token)}"
    with use_locale(user.locale):  # 받는 사람의 언어로
        within = tr("72시간") if purpose == "setup" else tr("{n}분", n=RESET_MAX_AGE // 60)
        body = (
            f"{tr(intro)}\n"
            f"{tr('아래 링크에서 {within} 안에 비밀번호를 정해 주세요. 링크는 한 번만 쓸 수 있어요.', within=within)}\n"
            f"{tr(outro)}\n\n{link}\n"
        )
        subject = tr(subject)
    return notifications.send_email(user.email, subject, body, settings)


def unusable_password() -> str:
    """아무도 모르는 비밀번호의 해시. 메일 링크로만 비밀번호를 정하게 할 때 쓴다."""
    return _hasher.hash(secrets.token_urlsafe(32))


def reset_password(session: Session, token: str, new: str, confirm: str) -> User:
    user = user_for_reset_token(session, token)
    if user is None:
        raise CreditBridgeError(tr("재설정 링크가 만료됐거나 이미 사용됐어요. 다시 요청해 주세요."))
    _check_new(new, confirm)
    user.password_hash = _hasher.hash(new)
    user.must_change_password = False
    user.failed_logins, user.locked_until = 0, None
    audit.record(session, user, "auth.password_reset", "user", str(user.id))
    session.commit()
    LOGIN_STREAKS.clear_email(user.email)  # 잊어서 여러 번 틀린 곳에서도 새 비밀번호로 바로 들어오게
    return user


def admin_reset_password(session: Session, admin: User, email: str, by_email: bool) -> tuple[User, str | None]:
    """기관 관리자가 소속 사용자의 비밀번호를 초기화한다. 이전 비밀번호와 다른 기기 로그인은 무효가 된다.

    by_email이면 아무도 모르는 값으로 바꾸고(호출자가 72시간짜리 설정 링크 메일을 보낸다) 비밀번호를 돌려주지
    않는다. 메일을 쓸 수 없으면 임시 비밀번호를 만들어 돌려주고 다음 로그인 때 바꾸게 한다."""
    if admin.role != Role.ADMIN or admin.institution_id is None:
        raise PermissionDeniedError(tr("기관 관리자만 사용할 수 있어요."))
    ensure_not_demo()
    user = user_repo.get_by_email(session, email)
    if user is None or user.institution_id != admin.institution_id:
        raise NotFoundError(tr("우리 기관에 그 이메일의 계정이 없어요."))
    if user.id == admin.id:
        raise CreditBridgeError(tr("본인 비밀번호는 비밀번호 변경 화면에서 바꿔 주세요."))
    password = None if by_email else temporary_password()
    user.password_hash = unusable_password() if password is None else _hasher.hash(password)
    user.must_change_password = True
    user.failed_logins, user.locked_until = 0, None
    audit.record(session, admin, "account.password_reset_by_admin", "user", str(user.id), by_email=by_email)
    session.commit()
    LOGIN_STREAKS.clear_email(user.email)
    return user, password


def remember_locale(user: User, current: str) -> str:
    """로그인할 때 쓸 화면 언어. 저장된 언어가 없으면 지금 화면 언어를 계정에 저장한다 (알림·메일 언어).
    커밋은 호출한 쪽이 한다."""
    if normalize(user.locale) is None:
        user.locale = current
    return user.locale or current


def set_locale(session: Session, user: User, locale: str) -> None:
    """화면 위 언어 전환: 계정 언어를 바꾼다 (이후 알림·메일도 이 언어)."""
    code = normalize(locale)
    if code is None:
        raise CreditBridgeError(tr("지원하지 않는 언어예요."))
    user.locale = code
    session.commit()
