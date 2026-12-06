import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Annotated

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, col, delete, select

from app import crud
from app.api.deps import require_project_role
from app.core.config import settings
from app.core.security import create_access_token
from app.models import (
    Project,
    ProjectCreate,
    ProjectMember,
    ProjectMemberRoleHistory,
    ProjectRole,
    User,
    UserCreate,
)
from tests.utils.user import user_authentication_headers
from tests.utils.utils import random_email, random_lower_string

role_authorization_app = FastAPI()


@pytest.fixture(scope="module", autouse=True)
def cleanup_project_member_role_history(
    db: Session,
) -> Generator[set[uuid.UUID]]:
    membership_ids: set[uuid.UUID] = set()
    yield membership_ids
    if membership_ids:
        db.exec(
            delete(ProjectMemberRoleHistory).where(
                ProjectMemberRoleHistory.membership_id.in_(membership_ids)
            )
        )
        db.commit()


@role_authorization_app.get("/projects/{project_id}/leader-only")
def leader_only_probe(
    membership: Annotated[
        ProjectMember, Depends(require_project_role(ProjectRole.LEADER))
    ],
) -> dict[str, str]:
    return {"project_id": str(membership.project_id), "role": membership.role}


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
                col(ProjectMember.left_at).is_(None),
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


@pytest.mark.parametrize("role", list(ProjectRole))
def test_all_active_project_roles_can_list_members(
    role: ProjectRole,
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name=f"Member list for {role.value}",
    )
    if role == ProjectRole.LEADER:
        headers = normal_user_token_headers
    else:
        member, headers = _create_user_and_headers(client=client, db=db)
        db.add(
            ProjectMember(project_id=project_id, user_id=member.id, role=role)
        )
        db.commit()

    response = client.get(
        f"{settings.API_V1_STR}/projects/{project_id}/members", headers=headers
    )

    assert response.status_code == 200
    assert response.json()["count"] >= 1
    assert any(entry["role"] == role.value for entry in response.json()["data"])


def test_member_list_rejects_non_members_and_former_members(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Member list authorization",
    )
    former_member, former_headers = _create_user_and_headers(client=client, db=db)
    db.add(
        ProjectMember(
            project_id=project_id,
            user_id=former_member.id,
            role=ProjectRole.STUDENT,
            left_at=datetime.now(UTC),
        )
    )
    db.commit()
    _, non_member_headers = _create_user_and_headers(client=client, db=db)

    former_response = client.get(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=former_headers,
    )
    former_history_response = client.get(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        params={"include_inactive": "true"},
        headers=former_headers,
    )
    non_member_response = client.get(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=non_member_headers,
    )

    assert former_response.status_code == 404
    assert former_response.json() == {"detail": "Project not found"}
    assert former_history_response.status_code == 404
    assert former_history_response.json() == {"detail": "Project not found"}
    assert non_member_response.status_code == 404
    assert non_member_response.json() == {"detail": "Project not found"}


def test_member_list_defaults_to_active_and_can_include_history(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Membership history filters",
    )
    active_member, _ = _create_user_and_headers(client=client, db=db)
    former_member, _ = _create_user_and_headers(client=client, db=db)
    left_at = datetime.now(UTC)
    db.add_all(
        [
            ProjectMember(
                project_id=project_id,
                user_id=active_member.id,
                role=ProjectRole.STUDENT,
            ),
            ProjectMember(
                project_id=project_id,
                user_id=former_member.id,
                role=ProjectRole.STUDENT,
                left_at=left_at,
            ),
        ]
    )
    db.commit()

    active_response = client.get(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=normal_user_token_headers,
    )
    history_response = client.get(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        params={"include_inactive": "true"},
        headers=normal_user_token_headers,
    )

    active_data = active_response.json()
    history_data = history_response.json()
    assert active_data["count"] == 2
    assert all(entry["left_at"] is None for entry in active_data["data"])
    assert history_data["count"] == 3
    assert any(
        entry["user_id"] == str(former_member.id) and entry["left_at"] is not None
        for entry in history_data["data"]
    )


@pytest.mark.parametrize(
    "role", [ProjectRole.STUDENT, ProjectRole.FACULTY_MENTOR]
)
def test_leader_can_add_registered_student_or_faculty_mentor(
    role: ProjectRole,
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name=f"Add member with role {role.value}",
    )
    user, _ = _create_user_and_headers(client=client, db=db)

    response = client.post(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=normal_user_token_headers,
        json={"email": user.email, "role": role.value},
    )

    assert response.status_code == 201
    member_data = response.json()
    assert set(member_data) == {
        "id",
        "user_id",
        "role",
        "joined_at",
        "left_at",
        "user",
    }
    assert member_data["user_id"] == str(user.id)
    assert member_data["role"] == role.value
    assert member_data["left_at"] is None
    assert member_data["user"] == {"email": user.email, "full_name": user.full_name}
    assert "hashed_password" not in response.text
    assert "is_superuser" not in response.text


@pytest.mark.parametrize(
    "role", [ProjectRole.FACULTY_MENTOR, ProjectRole.STUDENT]
)
def test_leader_can_remove_project_member(
    role: ProjectRole,
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name=f"Remove member with role {role.value}",
    )
    target, _ = _create_user_and_headers(client=client, db=db)

    add_response = client.post(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=normal_user_token_headers,
        json={"email": target.email, "role": role.value},
    )
    assert add_response.status_code == 201

    membership_id = uuid.UUID(add_response.json()["id"])

    response = client.delete(
        f"{settings.API_V1_STR}/projects/{project_id}/members/{target.id}",
        headers=normal_user_token_headers,
    )

    assert response.status_code == 204

    # Verify that the membership history is preserved.
    membership = db.get(ProjectMember, membership_id)
    assert membership is not None
    db.refresh(membership)
    assert membership.left_at is not None
    assert membership.user_id == target.id
    assert membership.role == role


@pytest.mark.parametrize(
    ("previous_role", "new_role"),
    [
        (ProjectRole.STUDENT, ProjectRole.FACULTY_MENTOR),
        (ProjectRole.FACULTY_MENTOR, ProjectRole.STUDENT),
    ],
)
def test_leader_changes_member_role_and_records_history(
    previous_role: ProjectRole,
    new_role: ProjectRole,
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
    cleanup_project_member_role_history: set[uuid.UUID],
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name=f"Change role from {previous_role.value}",
    )
    leader = crud.get_user_by_email(session=db, email=settings.EMAIL_TEST_USER)
    assert leader
    target, _ = _create_user_and_headers(client=client, db=db)
    membership = ProjectMember(
        project_id=project_id,
        user_id=target.id,
        role=previous_role,
    )
    db.add(membership)
    db.commit()
    cleanup_project_member_role_history.add(membership.id)

    response = client.patch(
        f"{settings.API_V1_STR}/projects/{project_id}/members/{target.id}/role",
        headers=normal_user_token_headers,
        json={"role": new_role.value},
    )

    assert response.status_code == 200
    response_data = response.json()
    assert response_data["id"] == str(membership.id)
    assert response_data["user_id"] == str(target.id)
    assert response_data["role"] == new_role.value
    assert response_data["left_at"] is None
    assert response_data["user"] == {"email": target.email, "full_name": target.full_name}
    assert set(response_data) == {
        "id",
        "user_id",
        "role",
        "joined_at",
        "left_at",
        "user",
    }

    with Session(bind=db.get_bind()) as verification_session:
        updated_membership = verification_session.get(ProjectMember, membership.id)
        history = verification_session.exec(
            select(ProjectMemberRoleHistory).where(
                ProjectMemberRoleHistory.membership_id == membership.id
            )
        ).all()
    assert updated_membership
    assert updated_membership.role == new_role
    assert len(history) == 1
    assert history[0].membership_id == membership.id
    assert history[0].previous_role == previous_role
    assert history[0].new_role == new_role
    assert history[0].changed_by_user_id == leader.id
    assert history[0].changed_at.utcoffset() == timedelta(0)


def test_same_role_request_succeeds_without_role_history(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Idempotent role update",
    )
    target, _ = _create_user_and_headers(client=client, db=db)
    membership = ProjectMember(
        project_id=project_id,
        user_id=target.id,
        role=ProjectRole.STUDENT,
    )
    db.add(membership)
    db.commit()

    response = client.patch(
        f"{settings.API_V1_STR}/projects/{project_id}/members/{target.id}/role",
        headers=normal_user_token_headers,
        json={"role": ProjectRole.STUDENT.value},
    )

    assert response.status_code == 200
    assert response.json()["role"] == ProjectRole.STUDENT.value
    assert db.exec(
        select(ProjectMemberRoleHistory).where(
            ProjectMemberRoleHistory.membership_id == membership.id
        )
    ).all() == []


@pytest.mark.parametrize(
    "role", [ProjectRole.FACULTY_MENTOR, ProjectRole.STUDENT]
)
def test_non_leader_cannot_change_member_roles(
    role: ProjectRole,
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name=f"Deny role change to {role.value}",
    )
    caller, caller_headers = _create_user_and_headers(client=client, db=db)
    target, _ = _create_user_and_headers(client=client, db=db)
    db.add_all(
        [
            ProjectMember(project_id=project_id, user_id=caller.id, role=role),
            ProjectMember(
                project_id=project_id,
                user_id=target.id,
                role=ProjectRole.STUDENT,
            ),
        ]
    )
    db.commit()

    response = client.patch(
        f"{settings.API_V1_STR}/projects/{project_id}/members/{target.id}/role",
        headers=caller_headers,
        json={"role": ProjectRole.FACULTY_MENTOR.value},
    )

    assert response.status_code == 403


def test_former_member_and_non_member_cannot_change_member_roles(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Deny former and non-member role changes",
    )
    former, former_headers = _create_user_and_headers(client=client, db=db)
    target, _ = _create_user_and_headers(client=client, db=db)
    non_member, non_member_headers = _create_user_and_headers(client=client, db=db)
    db.add_all(
        [
            ProjectMember(
                project_id=project_id,
                user_id=former.id,
                role=ProjectRole.STUDENT,
                left_at=datetime.now(UTC),
            ),
            ProjectMember(
                project_id=project_id,
                user_id=target.id,
                role=ProjectRole.STUDENT,
            ),
        ]
    )
    db.commit()

    former_response = client.patch(
        f"{settings.API_V1_STR}/projects/{project_id}/members/{target.id}/role",
        headers=former_headers,
        json={"role": ProjectRole.FACULTY_MENTOR.value},
    )
    non_member_response = client.patch(
        f"{settings.API_V1_STR}/projects/{project_id}/members/{target.id}/role",
        headers=non_member_headers,
        json={"role": ProjectRole.FACULTY_MENTOR.value},
    )

    for response in (former_response, non_member_response):
        assert response.status_code == 404
        assert response.json() == {"detail": "Project not found"}


def test_leader_cannot_change_their_own_role(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Leader cannot change own role",
    )
    leader = crud.get_user_by_email(session=db, email=settings.EMAIL_TEST_USER)
    assert leader

    response = client.patch(
        f"{settings.API_V1_STR}/projects/{project_id}/members/{leader.id}/role",
        headers=normal_user_token_headers,
        json={"role": ProjectRole.STUDENT.value},
    )

    assert response.status_code == 409
    assert response.json() == {"detail": "A Leader cannot change their own role"}


def test_leader_role_is_rejected_for_member_role_change(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Leader role is not assignable",
    )
    target, _ = _create_user_and_headers(client=client, db=db)

    response = client.patch(
        f"{settings.API_V1_STR}/projects/{project_id}/members/{target.id}/role",
        headers=normal_user_token_headers,
        json={"role": ProjectRole.LEADER.value},
    )

    assert response.status_code == 422


def test_archived_project_rejects_member_role_change(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Archived project role is read-only",
    )
    target, _ = _create_user_and_headers(client=client, db=db)
    db.add(
        ProjectMember(
            project_id=project_id,
            user_id=target.id,
            role=ProjectRole.STUDENT,
        )
    )
    project = db.get(Project, project_id)
    assert project
    project.archived_at = datetime.now(UTC)
    db.add(project)
    db.commit()

    response = client.patch(
        f"{settings.API_V1_STR}/projects/{project_id}/members/{target.id}/role",
        headers=normal_user_token_headers,
        json={"role": ProjectRole.FACULTY_MENTOR.value},
    )

    assert response.status_code == 409
    assert response.json() == {"detail": "Archived projects are read-only"}


def test_former_target_membership_cannot_have_its_role_changed(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Former target membership role change",
    )
    target, _ = _create_user_and_headers(client=client, db=db)
    db.add(
        ProjectMember(
            project_id=project_id,
            user_id=target.id,
            role=ProjectRole.STUDENT,
            left_at=datetime.now(UTC),
        )
    )
    db.commit()

    response = client.patch(
        f"{settings.API_V1_STR}/projects/{project_id}/members/{target.id}/role",
        headers=normal_user_token_headers,
        json={"role": ProjectRole.FACULTY_MENTOR.value},
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Active project membership not found"}


def test_unauthenticated_user_cannot_change_member_roles(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Authentication required for role change",
    )
    target, _ = _create_user_and_headers(client=client, db=db)

    response = client.patch(
        f"{settings.API_V1_STR}/projects/{project_id}/members/{target.id}/role",
        json={"role": ProjectRole.FACULTY_MENTOR.value},
    )

    assert response.status_code == 401


def test_history_insert_failure_rolls_back_member_role_update(
    db: Session,
) -> None:
    leader = crud.get_user_by_email(session=db, email=settings.EMAIL_TEST_USER)
    assert leader
    project = crud.create_project(
        session=db,
        project_in=ProjectCreate(name="Atomic role and history update"),
        creator=leader,
    )
    target = crud.create_user(
        session=db,
        user_create=UserCreate(email=random_email(), password=random_lower_string()),
    )
    membership = ProjectMember(
        project_id=project.id,
        user_id=target.id,
        role=ProjectRole.STUDENT,
    )
    db.add(membership)
    db.commit()

    def invalidate_history_insert(
        session: Session, _flush_context: object, _instances: object
    ) -> None:
        for instance in session.new:
            if isinstance(instance, ProjectMemberRoleHistory):
                instance.new_role = instance.previous_role

    event.listen(db, "before_flush", invalidate_history_insert)
    try:
        with pytest.raises(IntegrityError):
            crud.change_project_member_role(
                session=db,
                membership=membership,
                new_role=ProjectRole.FACULTY_MENTOR,
                changed_by_user_id=leader.id,
            )
    finally:
        event.remove(db, "before_flush", invalidate_history_insert)

    with Session(bind=db.get_bind()) as verification_session:
        saved_membership = verification_session.get(ProjectMember, membership.id)
        history = verification_session.exec(
            select(ProjectMemberRoleHistory).where(
                ProjectMemberRoleHistory.membership_id == membership.id
            )
        ).all()
    assert saved_membership
    assert saved_membership.role == ProjectRole.STUDENT
    assert history == []


@pytest.mark.parametrize(
    "role", [ProjectRole.FACULTY_MENTOR, ProjectRole.STUDENT]
)
def test_non_leader_cannot_add_project_members(
    role: ProjectRole,
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name=f"Deny member add for {role.value}",
    )
    caller, caller_headers = _create_user_and_headers(client=client, db=db)
    db.add(ProjectMember(project_id=project_id, user_id=caller.id, role=role))
    db.commit()
    target, _ = _create_user_and_headers(client=client, db=db)

    response = client.post(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=caller_headers,
        json={"email": target.email, "role": ProjectRole.STUDENT.value},
    )

    assert response.status_code == 403
    assert response.json() == {
        "detail": "The user doesn't have enough privileges"
    }


def test_former_member_and_non_member_cannot_add_project_members(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Deny former and non-member additions",
    )
    former_member, former_headers = _create_user_and_headers(client=client, db=db)
    db.add(
        ProjectMember(
            project_id=project_id,
            user_id=former_member.id,
            role=ProjectRole.STUDENT,
            left_at=datetime.now(UTC),
        )
    )
    db.commit()
    non_member, non_member_headers = _create_user_and_headers(client=client, db=db)
    target, _ = _create_user_and_headers(client=client, db=db)

    former_response = client.post(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=former_headers,
        json={"email": target.email, "role": ProjectRole.STUDENT.value},
    )
    non_member_response = client.post(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=non_member_headers,
        json={"email": target.email, "role": ProjectRole.STUDENT.value},
    )

    for response in (former_response, non_member_response):
        assert response.status_code == 404
        assert response.json() == {"detail": "Project not found"}


def test_add_project_member_rejects_unknown_and_inactive_users(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Reject unknown or inactive users",
    )
    inactive_user, _ = _create_user_and_headers(client=client, db=db)
    inactive_user.is_active = False
    db.add(inactive_user)
    db.commit()

    unknown_response = client.post(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=normal_user_token_headers,
        json={"email": random_email(), "role": ProjectRole.STUDENT.value},
    )
    inactive_response = client.post(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=normal_user_token_headers,
        json={"email": inactive_user.email, "role": ProjectRole.STUDENT.value},
    )

    assert unknown_response.status_code == 404
    assert unknown_response.json() == {"detail": "User not found"}
    assert inactive_response.status_code == 400
    assert inactive_response.json() == {"detail": "Inactive user"}


def test_add_project_member_rejects_existing_active_membership(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Reject duplicate active membership",
    )

    response = client.post(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=normal_user_token_headers,
        json={
            "email": settings.EMAIL_TEST_USER,
            "role": ProjectRole.STUDENT.value,
        },
    )

    assert response.status_code == 409
    assert response.json() == {
        "detail": "User is already an active member of this project"
    }


def test_concurrent_duplicate_add_returns_conflict(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Concurrent duplicate membership",
    )
    target, _ = _create_user_and_headers(client=client, db=db)

    class UniqueViolation(Exception):
        sqlstate = "23505"
        diag = SimpleNamespace(
            constraint_name="uq_project_member_active_user_project"
        )

    def insert_competing_membership(
        *, session: Session, project_id: uuid.UUID, user_id: uuid.UUID, role: ProjectRole
    ) -> ProjectMember:
        session.rollback()
        raise IntegrityError(
            "INSERT INTO project_member",
            {"project_id": project_id, "user_id": user_id, "role": role},
            UniqueViolation("simulated concurrent duplicate"),
        )

    monkeypatch.setattr(crud, "create_project_member", insert_competing_membership)

    response = client.post(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=normal_user_token_headers,
        json={"email": target.email, "role": ProjectRole.STUDENT.value},
    )

    assert response.status_code == 409
    assert response.json() == {
        "detail": "User is already an active member of this project"
    }
    memberships = db.exec(
        select(ProjectMember).where(
            ProjectMember.project_id == project_id,
            ProjectMember.user_id == target.id,
            col(ProjectMember.left_at).is_(None),
        )
    ).all()
    assert memberships == []


@pytest.mark.parametrize(
    ("sqlstate", "constraint_name"),
    [
        ("23505", "unrelated_unique_constraint"),
        ("23503", "project_member_user_id_fkey"),
    ],
)
def test_unrelated_integrity_errors_are_rolled_back_and_reraised(
    sqlstate: str,
    constraint_name: str,
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Unrelated integrity error",
    )
    target, _ = _create_user_and_headers(client=client, db=db)

    class SimulatedIntegrityCause(Exception):
        def __init__(self, sqlstate: str, constraint_name: str) -> None:
            super().__init__("simulated integrity error")
            self.sqlstate = sqlstate
            self.diag = SimpleNamespace(constraint_name=constraint_name)

    original_errors: list[IntegrityError] = []

    def raise_integrity_error(
        *, session: Session, project_id: uuid.UUID, user_id: uuid.UUID, role: ProjectRole
    ) -> ProjectMember:
        original_error = IntegrityError(
            "INSERT INTO project_member",
            {"project_id": project_id, "user_id": user_id, "role": role},
            SimulatedIntegrityCause(sqlstate, constraint_name),
        )
        original_errors.append(original_error)
        session.rollback()
        raise original_error

    monkeypatch.setattr(crud, "create_project_member", raise_integrity_error)

    with pytest.raises(IntegrityError) as error:
        client.post(
            f"{settings.API_V1_STR}/projects/{project_id}/members",
            headers=normal_user_token_headers,
            json={"email": target.email, "role": ProjectRole.STUDENT.value},
        )

    assert error.value is original_errors[0]


def test_readding_former_member_creates_new_row_and_preserves_history(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Re-add former member",
    )
    former_member, _ = _create_user_and_headers(client=client, db=db)
    previous_left_at = datetime(2025, 1, 2, tzinfo=UTC)
    previous_membership = ProjectMember(
        project_id=project_id,
        user_id=former_member.id,
        role=ProjectRole.STUDENT,
        left_at=previous_left_at,
    )
    db.add(previous_membership)
    db.commit()
    previous_membership_id = previous_membership.id

    response = client.post(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=normal_user_token_headers,
        json={"email": former_member.email, "role": ProjectRole.FACULTY_MENTOR.value},
    )

    assert response.status_code == 201
    assert response.json()["id"] != str(previous_membership_id)
    memberships = db.exec(
        select(ProjectMember)
        .where(
            ProjectMember.project_id == project_id,
            ProjectMember.user_id == former_member.id,
        )
        .order_by(col(ProjectMember.joined_at), col(ProjectMember.id))
    ).all()
    assert len(memberships) == 2
    historical = next(
        membership
        for membership in memberships
        if membership.id == previous_membership_id
    )
    new_membership = next(
        membership
        for membership in memberships
        if membership.id != previous_membership_id
    )
    assert historical.left_at == previous_left_at
    assert new_membership.left_at is None
    assert new_membership.role == ProjectRole.FACULTY_MENTOR


def test_add_project_member_rejects_leader_role(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Leader role cannot be assigned",
    )

    response = client.post(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=normal_user_token_headers,
        json={"email": "future-leader@example.edu", "role": ProjectRole.LEADER.value},
    )

    assert response.status_code == 422


def test_archived_project_rejects_member_addition(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Archived project membership is read-only",
    )
    project = db.get(Project, project_id)
    assert project
    project.archived_at = datetime.now(UTC)
    db.add(project)
    db.commit()
    target, _ = _create_user_and_headers(client=client, db=db)

    response = client.post(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=normal_user_token_headers,
        json={"email": target.email, "role": ProjectRole.STUDENT.value},
    )

    assert response.status_code == 409
    assert response.json() == {"detail": "Archived projects are read-only"}


def test_platform_superuser_without_membership_cannot_add_members(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Superuser cannot add project members",
    )
    password = random_lower_string()
    superuser = crud.create_user(
        session=db,
        user_create=UserCreate(
            email=random_email(), password=password, is_superuser=True
        ),
    )
    superuser_headers = user_authentication_headers(
        client=client, email=superuser.email, password=password
    )
    target, _ = _create_user_and_headers(client=client, db=db)

    response = client.post(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=superuser_headers,
        json={"email": target.email, "role": ProjectRole.STUDENT.value},
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Project not found"}


def test_unauthenticated_user_cannot_add_project_members(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Authentication required to add members",
    )
    target, _ = _create_user_and_headers(client=client, db=db)

    response = client.post(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        json={"email": target.email, "role": ProjectRole.STUDENT.value},
    )

    assert response.status_code == 401


def test_member_list_pagination_is_deterministic_and_bounded(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Membership pagination",
    )
    members = [
        _create_user_and_headers(client=client, db=db)[0] for _ in range(4)
    ]
    db.add_all(
        [
            ProjectMember(
                project_id=project_id,
                user_id=member.id,
                role=ProjectRole.STUDENT,
            )
            for member in members
        ]
    )
    db.commit()

    first_response = client.get(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        params={"skip": 1, "limit": 2},
        headers=normal_user_token_headers,
    )
    all_response = client.get(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=normal_user_token_headers,
    )
    oversized_response = client.get(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        params={"limit": 101},
        headers=normal_user_token_headers,
    )

    all_data = all_response.json()["data"]
    page_data = first_response.json()["data"]
    assert first_response.status_code == 200
    assert first_response.json()["count"] == 5
    assert [entry["id"] for entry in page_data] == [
        entry["id"] for entry in all_data[1:3]
    ]
    assert oversized_response.status_code == 422


@pytest.mark.parametrize("role", list(ProjectRole))
def test_archived_project_is_readable_by_all_active_roles_safely(
    role: ProjectRole,
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name=f"Archived project members for {role.value}",
    )
    if role == ProjectRole.LEADER:
        active_user = crud.get_user_by_email(
            session=db, email=settings.EMAIL_TEST_USER
        )
        assert active_user
        active_headers = normal_user_token_headers
    else:
        active_user, active_headers = _create_user_and_headers(
            client=client, db=db
        )
        db.add(
            ProjectMember(
                project_id=project_id,
                user_id=active_user.id,
                role=role,
            )
        )

    former_user, _ = _create_user_and_headers(client=client, db=db)
    db.add(
        ProjectMember(
            project_id=project_id,
            user_id=former_user.id,
            role=ProjectRole.STUDENT,
            left_at=datetime.now(UTC),
        )
    )
    project = db.get(Project, project_id)
    assert project
    project.archived_at = datetime.now(UTC)
    db.add_all([active_user, project])
    db.commit()

    detail_response = client.get(
        f"{settings.API_V1_STR}/projects/{project_id}",
        headers=active_headers,
    )
    members_response = client.get(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=active_headers,
    )
    history_response = client.get(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        params={"include_inactive": "true"},
        headers=active_headers,
    )

    assert detail_response.status_code == 200
    assert detail_response.json()["archived_at"] is not None
    assert members_response.status_code == 200
    assert history_response.status_code == 200
    assert any(
        entry["user_id"] == str(active_user.id) and entry["role"] == role.value
        for entry in members_response.json()["data"]
    )
    assert all(
        entry["left_at"] is None for entry in members_response.json()["data"]
    )
    assert any(
        entry["user_id"] == str(former_user.id) and entry["left_at"] is not None
        for entry in history_response.json()["data"]
    )
    member_data = members_response.json()["data"][0]
    assert set(member_data) == {
        "id",
        "user_id",
        "role",
        "joined_at",
        "left_at",
        "user",
    }
    assert set(member_data["user"]) == {"email", "full_name"}
    assert "hashed_password" not in members_response.text
    assert "is_superuser" not in members_response.text


def test_active_leader_passes_leader_only_authorization(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    role_authorization_client: TestClient,
) -> None:
    project_response = client.post(
        f"{settings.API_V1_STR}/projects/",
        headers=normal_user_token_headers,
        json={"name": "Leader authorization"},
    )
    project_id = project_response.json()["id"]

    response = role_authorization_client.get(
        f"/projects/{project_id}/leader-only", headers=normal_user_token_headers
    )

    assert response.status_code == 200
    assert response.json() == {"project_id": project_id, "role": "LEADER"}


@pytest.mark.parametrize(
    "role", [ProjectRole.FACULTY_MENTOR, ProjectRole.STUDENT]
)
def test_non_leader_active_roles_are_denied_leader_only_authorization(
    role: ProjectRole,
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    role_authorization_client: TestClient,
    db: Session,
) -> None:
    project_response = client.post(
        f"{settings.API_V1_STR}/projects/",
        headers=normal_user_token_headers,
        json={"name": f"{role.value} authorization"},
    )
    project_id = uuid.UUID(project_response.json()["id"])
    member, headers = _create_user_and_headers(client=client, db=db)
    db.add(ProjectMember(project_id=project_id, user_id=member.id, role=role))
    db.commit()

    response = role_authorization_client.get(
        f"/projects/{project_id}/leader-only", headers=headers
    )

    assert response.status_code == 403
    assert response.json() == {
        "detail": "The user doesn't have enough privileges"
    }


def test_former_member_cannot_pass_project_role_authorization(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    role_authorization_client: TestClient,
    db: Session,
) -> None:
    project_response = client.post(
        f"{settings.API_V1_STR}/projects/",
        headers=normal_user_token_headers,
        json={"name": "Former Leader authorization"},
    )
    project_id = uuid.UUID(project_response.json()["id"])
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

    response = role_authorization_client.get(
        f"/projects/{project_id}/leader-only",
        headers=normal_user_token_headers,
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Project not found"}


def test_non_member_cannot_pass_project_role_authorization(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    role_authorization_client: TestClient,
    db: Session,
) -> None:
    project_response = client.post(
        f"{settings.API_V1_STR}/projects/",
        headers=normal_user_token_headers,
        json={"name": "Non-member authorization"},
    )
    project_id = project_response.json()["id"]
    _, non_member_headers = _create_user_and_headers(client=client, db=db)

    response = role_authorization_client.get(
        f"/projects/{project_id}/leader-only", headers=non_member_headers
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Project not found"}


def test_platform_superuser_without_membership_is_denied_project_role(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    role_authorization_client: TestClient,
    db: Session,
) -> None:
    project_response = client.post(
        f"{settings.API_V1_STR}/projects/",
        headers=normal_user_token_headers,
        json={"name": "Superuser authorization"},
    )
    project_id = project_response.json()["id"]
    password = random_lower_string()
    superuser = crud.create_user(
        session=db,
        user_create=UserCreate(
            email=random_email(), password=password, is_superuser=True
        ),
    )
    superuser_headers = user_authentication_headers(
        client=client, email=superuser.email, password=password
    )

    response = role_authorization_client.get(
        f"/projects/{project_id}/leader-only", headers=superuser_headers
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "Project not found"}


def test_project_role_authorization_preserves_authentication_statuses(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    role_authorization_client: TestClient,
    db: Session,
) -> None:
    project_response = client.post(
        f"{settings.API_V1_STR}/projects/",
        headers=normal_user_token_headers,
        json={"name": "Authentication authorization"},
    )
    project_id = project_response.json()["id"]
    inactive_user = crud.create_user(
        session=db,
        user_create=UserCreate(email=random_email(), password=random_lower_string()),
    )
    db.add(
        ProjectMember(
            project_id=uuid.UUID(project_id),
            user_id=inactive_user.id,
            role=ProjectRole.STUDENT,
        )
    )
    inactive_user.is_active = False
    db.add(inactive_user)
    db.commit()
    inactive_token = create_access_token(
        subject=inactive_user.id, expires_delta=timedelta(minutes=5)
    )

    unauthenticated_response = role_authorization_client.get(
        f"/projects/{project_id}/leader-only"
    )
    inactive_response = role_authorization_client.get(
        f"/projects/{project_id}/leader-only",
        headers={"Authorization": f"Bearer {inactive_token}"},
    )

    assert unauthenticated_response.status_code == 401
    assert inactive_response.status_code == 400
    assert inactive_response.json() == {"detail": "Inactive user"}


@pytest.fixture
def role_authorization_client() -> TestClient:
    return TestClient(role_authorization_app)


def _create_project(
    *, client: TestClient, headers: dict[str, str], name: str
) -> uuid.UUID:
    response = client.post(
        f"{settings.API_V1_STR}/projects/",
        headers=headers,
        json={"name": name},
    )
    assert response.status_code == 201
    return uuid.UUID(response.json()["id"])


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

@pytest.mark.parametrize(
    "role", [ProjectRole.FACULTY_MENTOR, ProjectRole.STUDENT]
)
def test_non_leader_cannot_remove_project_members(
    role: ProjectRole,
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name=f"Deny member removal for {role.value}",
    )
    caller, caller_headers = _create_user_and_headers(client=client, db=db)
    db.add(ProjectMember(project_id=project_id, user_id=caller.id, role=role))
    db.commit()

    target, _ = _create_user_and_headers(client=client, db=db)
    db.add(
        ProjectMember(
            project_id=project_id,
            user_id=target.id,
            role=ProjectRole.STUDENT,
        )
    )
    db.commit()

    response = client.delete(
        f"{settings.API_V1_STR}/projects/{project_id}/members/{target.id}",
        headers=caller_headers,
    )

    assert response.status_code == 403
    assert response.json() == {
        "detail": "The user doesn't have enough privileges"
    }

def test_archived_project_rejects_member_removal(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Archived project membership removal is read-only",
    )
    target, _ = _create_user_and_headers(client=client, db=db)

    add_response = client.post(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=normal_user_token_headers,
        json={"email": target.email, "role": ProjectRole.STUDENT.value},
    )
    assert add_response.status_code == 201

    project = db.get(Project, project_id)
    assert project is not None
    project.archived_at = datetime.now(UTC)
    db.add(project)
    db.commit()

    response = client.delete(
        f"{settings.API_V1_STR}/projects/{project_id}/members/{target.id}",
        headers=normal_user_token_headers,
    )

    assert response.status_code == 409
    assert response.json() == {"detail": "Archived projects are read-only"}



def test_leader_cannot_remove_themselves(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Leader cannot remove themselves",
    )

    leader_membership = db.exec(
        select(ProjectMember).where(
            ProjectMember.project_id == project_id,
            ProjectMember.role == ProjectRole.LEADER,
            col(ProjectMember.left_at).is_(None),
        )
    ).first()
    assert leader_membership is not None

    response = client.delete(
        f"{settings.API_V1_STR}/projects/{project_id}/members/{leader_membership.user_id}",
        headers=normal_user_token_headers,
    )

    assert response.status_code == 409
    assert response.json() == {
        "detail": "The last active Leader cannot be removed"
    }

def test_leader_cannot_remove_already_removed_member(
    client: TestClient,
    normal_user_token_headers: dict[str, str],
    db: Session,
) -> None:
    project_id = _create_project(
        client=client,
        headers=normal_user_token_headers,
        name="Prevent repeated member removal",
    )
    target, _ = _create_user_and_headers(client=client, db=db)

    add_response = client.post(
        f"{settings.API_V1_STR}/projects/{project_id}/members",
        headers=normal_user_token_headers,
        json={"email": target.email, "role": ProjectRole.STUDENT.value},
    )
    assert add_response.status_code == 201

    membership_id = uuid.UUID(add_response.json()["id"])
    member_url = (
        f"{settings.API_V1_STR}/projects/{project_id}/members/{target.id}"
    )

    first_response = client.delete(
        member_url, headers=normal_user_token_headers
    )
    assert first_response.status_code == 204

    membership = db.get(ProjectMember, membership_id)
    assert membership is not None
    db.refresh(membership)
    original_left_at = membership.left_at
    assert original_left_at is not None

    second_response = client.delete(
        member_url, headers=normal_user_token_headers
    )

    assert second_response.status_code == 404
    assert second_response.json() == {
        "detail": "Active project membership not found"
    }

    db.refresh(membership)
    assert membership.left_at == original_left_at
