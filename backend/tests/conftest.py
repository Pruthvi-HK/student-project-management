import os
from collections.abc import Generator
from urllib.parse import unquote, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlmodel import Session, delete

# Tests must opt in to a dedicated PostgreSQL database. Never use DATABASE_URL
# as a fallback: it commonly points at the developer's application database.
_TEST_DATABASE_URL = os.environ.get("BUILDTRACE_TEST_DATABASE_URL")
if not _TEST_DATABASE_URL:
    raise RuntimeError(
        "Set BUILDTRACE_TEST_DATABASE_URL to a dedicated PostgreSQL database "
        "whose name ends in '_test' before running backend tests."
    )

_TEST_DATABASE = unquote(
    urlsplit(_TEST_DATABASE_URL).path.strip("/")
).rsplit("/", 1)[-1]
if (
    urlsplit(_TEST_DATABASE_URL).scheme
    not in {"postgresql", "postgresql+psycopg", "postgres"}
    or not _TEST_DATABASE.endswith("_test")
):
    raise RuntimeError(
        "BUILDTRACE_TEST_DATABASE_URL must use PostgreSQL and a database name "
        "ending in '_test'."
    )

os.environ["DATABASE_URL"] = _TEST_DATABASE_URL

from app.core.config import settings  # noqa: E402
from app.core.db import engine, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Item, Project, ProjectMember, User  # noqa: E402
from tests.utils.user import authentication_token_from_email  # noqa: E402
from tests.utils.utils import get_superuser_token_headers  # noqa: E402


def _verify_test_database(session: Session) -> None:
    connected_database = session.execute(
        text("SELECT current_database()")
    ).scalar_one()
    if (
        connected_database != _TEST_DATABASE
        or not connected_database.endswith("_test")
    ):
        raise RuntimeError(
            "Refusing test database setup or cleanup: the connected database "
            "does not match BUILDTRACE_TEST_DATABASE_URL."
        )


@pytest.fixture(scope="session", autouse=True)
def db() -> Generator[Session]:
    with Session(engine) as session:
        _verify_test_database(session)
        init_db(session)
        try:
            yield session
        finally:
            # Recheck immediately before the fixture's destructive cleanup.
            _verify_test_database(session)
            session.execute(delete(ProjectMember))
            session.execute(delete(Project))
            session.execute(delete(Item))
            session.execute(delete(User))
            session.commit()


@pytest.fixture(scope="module")
def client() -> Generator[TestClient]:
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module")
def superuser_token_headers(client: TestClient) -> dict[str, str]:
    return get_superuser_token_headers(client)


@pytest.fixture(scope="module")
def normal_user_token_headers(client: TestClient, db: Session) -> dict[str, str]:
    return authentication_token_from_email(
        client=client, email=settings.EMAIL_TEST_USER, db=db
    )
