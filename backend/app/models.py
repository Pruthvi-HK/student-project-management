import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal

from pydantic import EmailStr, field_validator
from sqlalchemy import CheckConstraint, Index, text
from sqlmodel import Field, Relationship, SQLModel


def get_datetime_utc() -> datetime:
    return datetime.now(UTC)


# Shared properties
class UserBase(SQLModel):
    email: EmailStr = Field(unique=True, index=True, max_length=255)
    is_active: bool = True
    is_superuser: bool = False
    full_name: str | None = Field(default=None, max_length=255)


# Properties to receive via API on creation
class UserCreate(UserBase):
    password: str = Field(min_length=8, max_length=128)


class UserRegister(SQLModel):
    email: EmailStr = Field(max_length=255)
    password: str = Field(min_length=8, max_length=128)
    full_name: str | None = Field(default=None, max_length=255)


# Properties to receive via API on update, all are optional
class UserUpdate(SQLModel):
    email: EmailStr | None = Field(default=None, max_length=255)
    is_active: bool | None = None
    is_superuser: bool | None = None
    full_name: str | None = Field(default=None, max_length=255)
    password: str | None = Field(default=None, min_length=8, max_length=128)


class UserUpdateMe(SQLModel):
    full_name: str | None = Field(default=None, max_length=255)
    email: EmailStr | None = Field(default=None, max_length=255)


class UpdatePassword(SQLModel):
    current_password: str = Field(min_length=8, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


# Database model, database table inferred from class name
class User(UserBase, table=True):
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    hashed_password: str
    created_at: datetime | None = Field(default_factory=get_datetime_utc)
    items: list[Item] = Relationship(back_populates="owner", cascade_delete=True)


# Properties to return via API, id is always required
class UserPublic(UserBase):
    id: uuid.UUID
    created_at: datetime | None = None


class UsersPublic(SQLModel):
    data: list[UserPublic]
    count: int


# Shared properties
class ItemBase(SQLModel):
    title: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=255)


# Properties to receive on item creation
class ItemCreate(ItemBase):
    pass


# Properties to receive on item update
class ItemUpdate(SQLModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=255)


# Database model, database table inferred from class name
class Item(ItemBase, table=True):
    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    created_at: datetime | None = Field(default_factory=get_datetime_utc)
    owner_id: uuid.UUID = Field(
        foreign_key="user.id", nullable=False, ondelete="CASCADE"
    )
    owner: User | None = Relationship(back_populates="items")


# Properties to return via API, id is always required
class ItemPublic(ItemBase):
    id: uuid.UUID
    owner_id: uuid.UUID
    created_at: datetime | None = None


class ItemsPublic(SQLModel):
    data: list[ItemPublic]
    count: int


# Generic message
class Message(SQLModel):
    message: str


# JSON payload containing access token
class Token(SQLModel):
    access_token: str
    token_type: str = "bearer"


# Contents of JWT token
class TokenPayload(SQLModel):
    sub: str | None = None


class NewPassword(SQLModel):
    token: str
    new_password: str = Field(min_length=8, max_length=128)


class ProjectRole(StrEnum):
    LEADER = "LEADER"
    FACULTY_MENTOR = "FACULTY_MENTOR"
    STUDENT = "STUDENT"


class ProjectCreate(SQLModel):
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        name = value.strip()
        if not name:
            raise ValueError("Project name must not be blank")
        return name


class ProjectMemberCreate(SQLModel):
    email: EmailStr
    role: Literal[ProjectRole.STUDENT, ProjectRole.FACULTY_MENTOR]


class ProjectMemberRoleUpdate(SQLModel):
    role: Literal[ProjectRole.STUDENT, ProjectRole.FACULTY_MENTOR]


class Project(SQLModel, table=True):
    __tablename__ = "project"
    __table_args__ = (
        CheckConstraint("length(trim(name)) > 0", name="ck_project_name_not_blank"),
        Index("ix_project_archived_at", "archived_at"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    name: str = Field(max_length=255)
    description: str | None = Field(default=None, max_length=2000)
    created_at: datetime = Field(default_factory=get_datetime_utc)
    updated_at: datetime = Field(default_factory=get_datetime_utc)
    archived_at: datetime | None = None


class ProjectMember(SQLModel, table=True):
    __tablename__ = "project_member"
    __table_args__ = (
        CheckConstraint(
            "role IN ('LEADER', 'FACULTY_MENTOR', 'STUDENT')",
            name="ck_project_member_role",
        ),
        Index(
            "uq_project_member_active_user_project",
            "project_id",
            "user_id",
            unique=True,
            postgresql_where=text("left_at IS NULL"),
            sqlite_where=text("left_at IS NULL"),
        ),
        Index(
            "uq_project_member_active_leader",
            "project_id",
            unique=True,
            postgresql_where=text("left_at IS NULL AND role = 'LEADER'"),
            sqlite_where=text("left_at IS NULL AND role = 'LEADER'"),
        ),
        Index("ix_project_member_user_left_at", "user_id", "left_at"),
        Index("ix_project_member_project_left_at", "project_id", "left_at"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    project_id: uuid.UUID = Field(
        foreign_key="project.id", nullable=False, ondelete="RESTRICT"
    )
    user_id: uuid.UUID = Field(
        foreign_key="user.id", nullable=False, ondelete="RESTRICT"
    )
    role: ProjectRole = Field(nullable=False)
    joined_at: datetime = Field(default_factory=get_datetime_utc)
    left_at: datetime | None = None

class ProjectMemberRoleHistory(SQLModel, table=True):
    __tablename__ = "project_member_role_history"
    __table_args__ = (
        CheckConstraint(
            "previous_role <> new_role",
            name="ck_project_member_role_history_role_changed",
        ),
        Index(
            "ix_project_member_role_history_membership_changed_at",
            "membership_id",
            "changed_at",
        ),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    membership_id: uuid.UUID = Field(
        foreign_key="project_member.id", nullable=False, ondelete="RESTRICT"
    )
    previous_role: ProjectRole = Field(nullable=False)
    new_role: ProjectRole = Field(nullable=False)
    changed_by_user_id: uuid.UUID = Field(
        foreign_key="user.id", nullable=False, ondelete="RESTRICT"
    )
    changed_at: datetime = Field(default_factory=get_datetime_utc)


class ProjectPublic(SQLModel):
    id: uuid.UUID
    name: str
    description: str | None = None
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None = None


class ProjectsPublic(SQLModel):
    data: list[ProjectPublic]
    count: int


class ProjectMemberUserPublic(SQLModel):
    email: str
    full_name: str | None = None


class ProjectMemberPublic(SQLModel):
    id: uuid.UUID
    user_id: uuid.UUID
    role: ProjectRole
    joined_at: datetime
    left_at: datetime | None = None
    user: ProjectMemberUserPublic


class ProjectMembersPublic(SQLModel):
    data: list[ProjectMemberPublic]
    count: int
