import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, func, select

from app import crud
from app.api.deps import (
    ActiveProjectMember,
    CurrentUser,
    SessionDep,
    require_project_role,
)
from app.models import (
    Project,
    ProjectCreate,
    ProjectMember,
    ProjectMemberCreate,
    ProjectMemberPublic,
    ProjectMemberRoleUpdate,
    ProjectMembersPublic,
    ProjectMemberUserPublic,
    ProjectPublic,
    ProjectRole,
    ProjectsPublic,
    User,
)

router = APIRouter(prefix="/projects", tags=["projects"])


@router.post("/", response_model=ProjectPublic, status_code=status.HTTP_201_CREATED)
def create_project(
    *, session: SessionDep, current_user: CurrentUser, project_in: ProjectCreate
) -> Project:
    """Create a project and its initial Leader membership atomically."""
    return crud.create_project(
        session=session, project_in=project_in, creator=current_user
    )


@router.get("/", response_model=ProjectsPublic)
def read_projects(
    session: SessionDep,
    current_user: CurrentUser,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=100),
) -> Any:
    """List projects where the current user has an active membership."""
    membership_filter = (
        ProjectMember.user_id == current_user.id,
        col(ProjectMember.left_at).is_(None),
    )
    count = session.exec(
        select(func.count(Project.id))
        .join(ProjectMember, ProjectMember.project_id == Project.id)
        .where(*membership_filter)
    ).one()
    projects = session.exec(
        select(Project)
        .join(ProjectMember, ProjectMember.project_id == Project.id)
        .where(*membership_filter)
        .order_by(col(Project.created_at).desc())
        .offset(skip)
        .limit(limit)
    ).all()
    return ProjectsPublic(
        data=[ProjectPublic.model_validate(project) for project in projects],
        count=count,
    )


@router.post(
    "/{project_id}/members",
    response_model=ProjectMemberPublic,
    status_code=status.HTTP_201_CREATED,
)
def add_project_member(
    project_id: uuid.UUID,
    member_in: ProjectMemberCreate,
    session: SessionDep,
    leader: Annotated[
        ProjectMember, Depends(require_project_role(ProjectRole.LEADER))
    ],
) -> ProjectMemberPublic:
    project = session.exec(
        select(Project).where(Project.id == project_id).with_for_update()
    ).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if project.archived_at is not None:
        raise HTTPException(status_code=409, detail="Archived projects are read-only")

    # Re-check the caller's role after acquiring the project lock.
    current_leader = session.exec(
        select(ProjectMember).where(
            ProjectMember.id == leader.id,
            ProjectMember.project_id == project_id,
            ProjectMember.user_id == leader.user_id,
            ProjectMember.role == ProjectRole.LEADER,
            col(ProjectMember.left_at).is_(None),
        )
    ).first()
    if not current_leader:
        raise HTTPException(status_code=403, detail="Active Leader role required")

    user = session.exec(
        select(User).where(User.email == member_in.email).with_for_update()
    ).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if not user.is_active:
        raise HTTPException(status_code=400, detail="Inactive user")

    active_membership = session.exec(
        select(ProjectMember.id).where(
            ProjectMember.project_id == project_id,
            ProjectMember.user_id == user.id,
            col(column_expression=ProjectMember.left_at).is_(None),
        )
    ).first()
    if active_membership:
        raise HTTPException(
            status_code=409,
            detail="User is already an active member of this project",
        )

    try:
        membership = crud.create_project_member(
            session=session,
            project_id=project_id,
            user_id=user.id,
            role=member_in.role,
        )
    except IntegrityError as exc:
        session.rollback()
        original_error = exc.orig
        error_details = getattr(original_error, "diag", None)
        if (
            getattr(original_error, "sqlstate", None) != "23505"
            or getattr(error_details, "constraint_name", None)
            != "uq_project_member_active_user_project"
        ):
            raise
        raise HTTPException(
            status_code=409,
            detail="User is already an active member of this project",
        ) from exc

    return ProjectMemberPublic(
        id=membership.id,
        user_id=membership.user_id,
        role=membership.role,
        joined_at=membership.joined_at,
        left_at=membership.left_at,
        user=ProjectMemberUserPublic(
            email=user.email,
            full_name=user.full_name,
        ),
    )


@router.get("/{project_id}/members", response_model=ProjectMembersPublic)
def read_project_members(
    project_id: uuid.UUID,
    session: SessionDep,
    _membership: ActiveProjectMember,
    include_inactive: bool = False,
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=100),
) -> ProjectMembersPublic:
    """List current or historical memberships for an active project member."""
    memberships, count = crud.get_project_members(
        session=session,
        project_id=project_id,
        include_inactive=include_inactive,
        skip=skip,
        limit=limit,
    )
    return ProjectMembersPublic(
        data=[
            ProjectMemberPublic(
                id=membership.id,
                user_id=membership.user_id,
                role=membership.role,
                joined_at=membership.joined_at,
                left_at=membership.left_at,
                user=ProjectMemberUserPublic(
                    email=user.email,
                    full_name=user.full_name,
                ),
            )
            for membership, user in memberships
        ],
        count=count,
    )


@router.delete(
    "/{project_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def remove_project_member(
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    session: SessionDep,
    leader: Annotated[ProjectMember, Depends(require_project_role(ProjectRole.LEADER))],
) -> None:
    project = session.exec(
        select(Project).where(Project.id == project_id).with_for_update()
    ).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if project.archived_at is not None:
        raise HTTPException(status_code=409, detail="Archived projects are read-only")

    # Re-check the caller's role after acquiring the project lock.
    current_leader = session.exec(
        select(ProjectMember).where(
            ProjectMember.id == leader.id,
            ProjectMember.project_id == project_id,
            ProjectMember.user_id == leader.user_id,
            ProjectMember.role == ProjectRole.LEADER,
            col(ProjectMember.left_at).is_(None),
        )
    ).first()
    if not current_leader:
        raise HTTPException(status_code=403, detail="Active Leader role required")

    if user_id == leader.user_id:
        raise HTTPException(
            status_code=409,
            detail="The last active Leader cannot be removed",
        )

    membership = session.exec(
        select(ProjectMember).where(
            ProjectMember.project_id == project_id,
            ProjectMember.user_id == user_id,
            col(ProjectMember.left_at).is_(None),
        )
    ).first()
    if not membership:
        raise HTTPException(
            status_code=404, detail="Active project membership not found"
        )

    crud.remove_project_member(session=session, membership=membership)


@router.patch(
    "/{project_id}/members/{user_id}/role",
    response_model=ProjectMemberPublic,
)
def update_project_member_role(
    project_id: uuid.UUID,
    user_id: uuid.UUID,
    role_in: ProjectMemberRoleUpdate,
    session: SessionDep,
    leader: Annotated[
        ProjectMember, Depends(require_project_role(ProjectRole.LEADER))
    ],
) -> ProjectMemberPublic:
    project = session.exec(
        select(Project).where(Project.id == project_id).with_for_update()
    ).first()
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    if project.archived_at is not None:
        raise HTTPException(status_code=409, detail="Archived projects are read-only")

    # Re-check the caller's role after acquiring the project lock.
    current_leader = session.exec(
        select(ProjectMember).where(
            ProjectMember.id == leader.id,
            ProjectMember.project_id == project_id,
            ProjectMember.user_id == leader.user_id,
            ProjectMember.role == ProjectRole.LEADER,
            col(ProjectMember.left_at).is_(None),
        )
    ).first()
    if not current_leader:
        raise HTTPException(status_code=403, detail="Active Leader role required")

    if user_id == leader.user_id:
        raise HTTPException(
            status_code=409,
            detail="A Leader cannot change their own role",
        )

    membership = session.exec(
        select(ProjectMember).where(
            ProjectMember.project_id == project_id,
            ProjectMember.user_id == user_id,
            col(ProjectMember.left_at).is_(None),
        )
    ).first()
    if not membership:
        raise HTTPException(
            status_code=404, detail="Active project membership not found"
        )

    user = session.get(User, membership.user_id)
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    membership = crud.change_project_member_role(
        session=session,
        membership=membership,
        new_role=role_in.role,
        changed_by_user_id=leader.user_id,
    )
    return ProjectMemberPublic(
        id=membership.id,
        user_id=membership.user_id,
        role=membership.role,
        joined_at=membership.joined_at,
        left_at=membership.left_at,
        user=ProjectMemberUserPublic(
            email=user.email,
            full_name=user.full_name,
        ),
    )


@router.get("/{project_id}", response_model=ProjectPublic)
def read_project(
    project_id: uuid.UUID,
    session: SessionDep,
    _membership: ActiveProjectMember,
) -> Project:
    """Get project details for an active project member."""
    project = session.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project
