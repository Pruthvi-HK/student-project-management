import uuid
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from app import crud
from app.core.config import settings
from app.models import (
    Project,
    ProjectCreate,
    ProjectMember,
    ProjectRole,
    User,
    UserCreate,
)
from tests.utils.user import user_authentication_headers
from tests.utils.utils import random_email, random_lower_string


def test_create_project_and_initial_leader(
    client: TestClient, normal_user_token_headers: dict[str, str], db: Session
) -> None:
    response = client.post(
        f"{settings.API_V1_STR}/projects/",
        headers=normal_user_token_headers,
        json={"name": "BuildTrace MVP", "description": "Project foundation"},
    )

    assert response.status_code == 201
    content = response.json()
    assert content["name"] == "BuildTrace MVP"
    assert content["description"] == "Project foundation"
    assert content["archived_at"] is None
    detail_response = client.get(
        f"{settings.API_V1_STR}/projects/{content['id']}",
        headers=normal_user_token_headers,
    )
    assert detail_response.status_code == 200
    assert detail_response.json()["id"] == content["id"]

    user = crud.get_user_by_email(session=db, email=settings.EMAIL_TEST_USER)
    assert user
    membership = db.exec(
        select(ProjectMember).where(
            ProjectMember.project_id == uuid.UUID(content["id"]),
            ProjectMember.user_id == user.id,
        )
    ).one()
    assert membership.role == ProjectRole.LEADER
    assert membership.left_at is None


def test_create_project_rolls_back_if_leader_membership_fails(
    db: Session, normal_user_token_headers: dict[str, str]
) -> None:
    assert normal_user_token_headers
    current_user = crud.get_user_by_email(session=db, email=settings.EMAIL_TEST_USER)
    assert current_user
    project_ids: list[uuid.UUID] = []

    def fail_membership_insert(
        session: Session, _flush_context: object, _instances: object
    ) -> None:
        for instance in session.new:
            if isinstance(instance, Project):
                project_ids.append(instance.id)
            elif isinstance(instance, ProjectMember):
                # Let the real INSERT run, then let PostgreSQL reject its FK.
                instance.user_id = uuid.uuid4()

    event.listen(db, "before_flush", fail_membership_insert)
    try:
        with pytest.raises(IntegrityError):
            crud.create_project(
                session=db,
                project_in=ProjectCreate(name="Should roll back"),
                creator=current_user,
            )
    finally:
        event.remove(db, "before_flush", fail_membership_insert)

    assert len(project_ids) == 1
    with Session(bind=db.get_bind()) as fresh_session:
        assert fresh_session.get(Project, project_ids[0]) is None
        assert (
            fresh_session.exec(
                select(ProjectMember).where(
                    ProjectMember.project_id == project_ids[0]
                )
            ).first()
            is None
        )


def test_create_project_service_commits_exactly_one_active_leader(
    db: Session, normal_user_token_headers: dict[str, str]
) -> None:
    assert normal_user_token_headers
    creator = crud.get_user_by_email(session=db, email=settings.EMAIL_TEST_USER)
    assert creator

    project = crud.create_project(
        session=db,
        project_in=ProjectCreate(name="Service invariant"),
        creator=creator,
    )

    with Session(bind=db.get_bind()) as fresh_session:
        active_memberships = fresh_session.exec(
            select(ProjectMember).where(
                ProjectMember.project_id == project.id,
                ProjectMember.left_at.is_(None),
            )
        ).all()
        assert len(active_memberships) == 1
        assert active_memberships[0].role == ProjectRole.LEADER
        assert active_memberships[0].user_id == creator.id


def test_list_projects_only_returns_active_memberships(
    client: TestClient, normal_user_token_headers: dict[str, str], db: Session
) -> None:
    own_response = client.post(
        f"{settings.API_V1_STR}/projects/",
        headers=normal_user_token_headers,
        json={"name": "My project"},
    )
    _, other_headers = _create_user_and_headers(client=client, db=db)
    other_response = client.post(
        f"{settings.API_V1_STR}/projects/",
        headers=other_headers,
        json={"name": "Other project"},
    )
    assert own_response.status_code == other_response.status_code == 201

    response = client.get(
        f"{settings.API_V1_STR}/projects/", headers=normal_user_token_headers
    )
    assert response.status_code == 200
    content = response.json()
    names = [project["name"] for project in content["data"]]
    assert "My project" in names
    assert "Other project" not in names
    assert content["count"] == len(names)


def test_user_cannot_get_project_without_membership(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    _, owner_headers = _create_user_and_headers(client=client, db=db)
    created = client.post(
        f"{settings.API_V1_STR}/projects/",
        headers=owner_headers,
        json={"name": "Private project"},
    )

    response = client.get(
        f"{settings.API_V1_STR}/projects/{created.json()['id']}",
        headers=normal_user_token_headers,
    )
    assert response.status_code == 404
    assert response.json() == {"detail": "Project not found"}


def test_member_who_left_cannot_access_project(
    client: TestClient, normal_user_token_headers: dict[str, str], db: Session
) -> None:
    created = client.post(
        f"{settings.API_V1_STR}/projects/",
        headers=normal_user_token_headers,
        json={"name": "Former member project"},
    )
    project_id = uuid.UUID(created.json()["id"])
    user = crud.get_user_by_email(session=db, email=settings.EMAIL_TEST_USER)
    assert user
    membership = db.exec(
        select(ProjectMember).where(
            ProjectMember.project_id == project_id,
            ProjectMember.user_id == user.id,
        )
    ).one()
    membership.left_at = datetime.now(UTC)
    db.add(membership)
    db.commit()

    detail_response = client.get(
        f"{settings.API_V1_STR}/projects/{project_id}",
        headers=normal_user_token_headers,
    )
    list_response = client.get(
        f"{settings.API_V1_STR}/projects/", headers=normal_user_token_headers
    )
    assert detail_response.status_code == 404
    assert str(project_id) not in [item["id"] for item in list_response.json()["data"]]


def test_duplicate_active_membership_is_rejected(
    client: TestClient, normal_user_token_headers: dict[str, str], db: Session
) -> None:
    created = client.post(
        f"{settings.API_V1_STR}/projects/",
        headers=normal_user_token_headers,
        json={"name": "Unique membership project"},
    )
    user = crud.get_user_by_email(session=db, email=settings.EMAIL_TEST_USER)
    assert user
    duplicate = ProjectMember(
        project_id=uuid.UUID(created.json()["id"]),
        user_id=user.id,
        role=ProjectRole.STUDENT,
    )
    db.add(duplicate)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_project_cannot_have_two_active_leaders(
    client: TestClient, normal_user_token_headers: dict[str, str], db: Session
) -> None:
    created = client.post(
        f"{settings.API_V1_STR}/projects/",
        headers=normal_user_token_headers,
        json={"name": "Single leader project"},
    )
    other_user, _ = _create_user_and_headers(client=client, db=db)
    db.add(
        ProjectMember(
            project_id=uuid.UUID(created.json()["id"]),
            user_id=other_user.id,
            role=ProjectRole.LEADER,
        )
    )
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_project_create_requires_non_blank_name(
    client: TestClient, normal_user_token_headers: dict[str, str]
) -> None:
    response = client.post(
        f"{settings.API_V1_STR}/projects/",
        headers=normal_user_token_headers,
        json={"name": "   "},
    )
    assert response.status_code == 422


def _create_user_and_headers(
    *, client: TestClient, db: Session
) -> tuple[User, dict[str, str]]:
    email = random_email()
    password = random_lower_string()
    user = crud.create_user(
        session=db,
        user_create=UserCreate(email=email, password=password),
    )
    headers = user_authentication_headers(client=client, email=email, password=password)
    return user, headers
