"""테스트 공통 설정. 통합 테스트는 실제 PostgreSQL(TEST_DATABASE_URL)에 마이그레이션을 적용해 실행한다."""

import os
import re
from collections.abc import Iterator
from pathlib import Path

os.environ["DATABASE_URL"] = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+psycopg://creditbridge:change-me@localhost:5432/creditbridge_test"
)
os.environ["CELERY_TASK_ALWAYS_EAGER"] = "true"
os.environ["CLAUDE_MODEL"] = "fake-claude"
os.environ["SESSION_SECRET"] = "test-secret"
os.environ["APP_ENV"] = "test"

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from tests.fakes import FakeLLM, FakeStorage

DEMO = Path(__file__).parent.parent / "scripts" / "demo_data"


@pytest.fixture(scope="session")
def migrated() -> None:
    from alembic.config import Config

    from alembic import command
    from backend.db.session import engine

    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    cfg = Config(str(Path(__file__).parent.parent / "alembic.ini"))
    cfg.attributes["database_url"] = os.environ["DATABASE_URL"]
    command.upgrade(cfg, "head")


@pytest.fixture
def db(migrated: None) -> Iterator[Session]:
    from backend.db.session import SessionLocal, engine

    with engine.begin() as conn:
        tables = conn.execute(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' AND tablename <> 'alembic_version'")
        ).scalars()
        quoted = ", ".join(f'"{t}"' for t in tables)
        conn.execute(text(f"TRUNCATE TABLE {quoted} RESTART IDENTITY CASCADE"))
    # 앱이 다른 연결에서 커밋한 결과를 바로 읽을 수 있게 테스트 세션은 READ COMMITTED로
    with SessionLocal(bind=engine.execution_options(isolation_level="READ COMMITTED")) as session:
        yield session


@pytest.fixture
def fake_llm() -> FakeLLM:
    return FakeLLM()


@pytest.fixture
def fake_storage() -> FakeStorage:
    return FakeStorage()


@pytest.fixture
def seeded(db: Session) -> Session:
    from scripts.seed_demo import seed

    seed(db)
    give_transcripts(db)
    return db


def give_transcripts(db: Session) -> None:
    """학생은 처음 들어오면 성적표부터 올린다. 다른 흐름을 시험할 수 있게 데모 학생에게 과목 줄이 없는
    계정 성적표를 미리 붙여 둔다 (성적표 흐름 자체는 test_account_transcript.py에서 시험)."""
    from sqlalchemy import select

    from backend.db.base import utcnow
    from backend.models import StudentTranscript, User

    for student in db.scalars(select(User).where(User.role == "student")):
        db.add(StudentTranscript(student_id=student.id, status="ready", lines=[], uploaded_at=utcnow()))
    db.commit()


@pytest.fixture
def client(
    seeded: Session,
    fake_llm: FakeLLM,
    fake_storage: FakeStorage,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TestClient]:
    from backend.main import app
    from backend.security.throttle import LOGIN_FAILURES, LOGIN_STREAKS

    LOGIN_FAILURES.clear()  # 테스트마다 로그인 실패 횟수를 비운다 (모두 같은 곳에서 접속한 것으로 센다)
    LOGIN_STREAKS.clear_all()
    from backend.web.routes import admin as admin_routes
    from backend.web.routes import review as review_routes
    from backend.web.routes import shared as shared_routes
    from backend.web.routes import student as student_routes
    from backend.workers import tasks

    monkeypatch.setattr(tasks, "get_llm", lambda: fake_llm)
    monkeypatch.setattr(tasks, "get_storage", lambda: fake_storage)
    monkeypatch.setattr(student_routes, "get_storage", lambda: fake_storage)
    monkeypatch.setattr(admin_routes, "get_storage", lambda: fake_storage)
    monkeypatch.setattr(review_routes, "get_storage", lambda: fake_storage)
    monkeypatch.setattr(shared_routes, "get_storage", lambda: fake_storage)
    with TestClient(app) as c:
        yield c


def csrf_of(client: TestClient, path: str = "/login") -> str:
    html = client.get(path).text
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    assert m, f"no csrf token on {path}"
    return m.group(1)


def login(client: TestClient, email: str, password: str = "demo1234") -> str:
    client.cookies.clear()
    token = csrf_of(client)
    r = client.post("/login", data={"email": email, "password": password, "csrf_token": token}, follow_redirects=False)
    assert r.status_code == 303, r.text
    # 로그인하면 세션이 새로 만들어지므로 토큰도 새로 받는다
    return csrf_of(client, r.headers["location"])


def demo_text(name: str) -> str:
    return (DEMO / name).read_text(encoding="utf-8")


def send_transcript(client: TestClient, token: str, text: str) -> httpx.Response:
    """계정 성적표 올리기 (글을 PDF로 바꿔서)."""
    from scripts.make_demo_pdfs import text_to_pdf

    return client.post(
        "/student/transcript",
        files={"file": ("transcript.pdf", text_to_pdf(text), "application/pdf")},
        data={"csrf_token": token},
        follow_redirects=False,
    )


def demo_pdf(name: str, extra: str = "") -> bytes:
    """demo_data의 .txt 강의계획서를 업로드용 PDF로 (업로드는 PDF·JPG·PNG만 받는다)."""
    from scripts.make_demo_pdfs import text_to_pdf

    return text_to_pdf(demo_text(name) + extra)
