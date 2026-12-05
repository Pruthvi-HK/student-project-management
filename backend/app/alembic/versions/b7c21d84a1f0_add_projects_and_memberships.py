"""Add projects and project memberships.

Revision ID: b7c21d84a1f0
Revises: fe56fa70289e
Create Date: 2026-12-05

"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision = "b7c21d84a1f0"
down_revision = "fe56fa70289e"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "project",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("description", sa.String(length=2000), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "length(trim(name)) > 0", name="ck_project_name_not_blank"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_project_archived_at", "project", ["archived_at"])

    op.create_table(
        "project_member",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("project_id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column(
            "role",
            sa.Enum("LEADER", "FACULTY_MENTOR", "STUDENT", name="projectrole"),
            nullable=False,
        ),
        sa.Column("joined_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("left_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "role IN ('LEADER', 'FACULTY_MENTOR', 'STUDENT')",
            name="ck_project_member_role",
        ),
        sa.ForeignKeyConstraint(
            ["project_id"], ["project.id"], ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"], ondelete="RESTRICT"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_project_member_active_user_project",
        "project_member",
        ["project_id", "user_id"],
        unique=True,
        postgresql_where=sa.text("left_at IS NULL"),
    )
    op.create_index(
        "uq_project_member_active_leader",
        "project_member",
        ["project_id"],
        unique=True,
        postgresql_where=sa.text("left_at IS NULL AND role = 'LEADER'"),
    )
    op.create_index(
        "ix_project_member_user_left_at", "project_member", ["user_id", "left_at"]
    )
    op.create_index(
        "ix_project_member_project_left_at",
        "project_member",
        ["project_id", "left_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_project_member_project_left_at", table_name="project_member")
    op.drop_index("ix_project_member_user_left_at", table_name="project_member")
    op.drop_index("uq_project_member_active_leader", table_name="project_member")
    op.drop_index(
        "uq_project_member_active_user_project", table_name="project_member"
    )
    op.drop_table("project_member")
    op.drop_index("ix_project_archived_at", table_name="project")
    op.drop_table("project")
    postgresql.ENUM(name="projectrole").drop(op.get_bind(), checkfirst=True)
