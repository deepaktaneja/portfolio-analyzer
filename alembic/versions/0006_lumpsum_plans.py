"""Save & retrieve MF allocation plans and lumpsum deployment history.

Creates two tables:
1. mf_saved_plan — snapshot of a complete plan (allocation + STP + lumpsum)
   keyed by (person_scope, plan_label) so a person can store multiple named plans.
2. mf_lumpsum_deployment — audit log of actual lumpsum investments so the next
   lumpsum has context of previous deployments (kept for at least 1 year).
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "0006_lumpsum_plans"
down_revision = "0005_person_scoped_plans"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "mf_saved_plan",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("person_scope", sa.String(length=100), nullable=False),
        sa.Column("plan_label", sa.String(length=100), nullable=False),
        sa.Column("plan_type", sa.String(length=20), nullable=False),
        sa.Column("plan_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_mf_saved_plan_person_label",
        "mf_saved_plan",
        ["person_scope", "plan_label"],
        unique=True,
    )
    op.create_index("idx_mf_saved_plan_person", "mf_saved_plan", ["person_scope"])
    op.create_index("idx_mf_saved_plan_created", "mf_saved_plan", ["created_at"])

    op.create_table(
        "mf_lumpsum_deployment",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("person_scope", sa.String(length=100), nullable=False),
        sa.Column("deployment_date", sa.Text(), nullable=False),
        sa.Column("amount", sa.Float(), nullable=False),
        sa.Column("duration_months", sa.Integer(), nullable=False),
        sa.Column("bucket_allocation", sa.Text(), nullable=False),
        sa.Column("fund_allocation", sa.Text(), nullable=False),
        sa.Column("stp_schedule", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_mf_lumpsum_deployment_person_date",
        "mf_lumpsum_deployment",
        ["person_scope", "deployment_date"],
    )
    op.create_index(
        "idx_mf_lumpsum_deployment_date",
        "mf_lumpsum_deployment",
        ["deployment_date"],
    )


def downgrade() -> None:
    op.drop_index("idx_mf_lumpsum_deployment_date", table_name="mf_lumpsum_deployment")
    op.drop_index(
        "idx_mf_lumpsum_deployment_person_date", table_name="mf_lumpsum_deployment"
    )
    op.drop_table("mf_lumpsum_deployment")
    op.drop_index("idx_mf_saved_plan_created", table_name="mf_saved_plan")
    op.drop_index("idx_mf_saved_plan_person", table_name="mf_saved_plan")
    op.drop_index(
        "idx_mf_saved_plan_person_label", table_name="mf_saved_plan"
    )
    op.drop_table("mf_saved_plan")