import uuid
from typing import Any

from fastapi import APIRouter, HTTPException, Query, status
from sqlmodel import col, func, select

from app import crud
from app.api.deps import ActiveProjectMember, CurrentUser, SessionDep
from app.models import (
    Project,
    ProjectCreate,
    ProjectMember,
    ProjectPublic,
    ProjectsPublic,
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
        ProjectMember.left_at.is_(None),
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
