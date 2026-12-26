"""Per-person, per-plan-label allocation plans.

Changes mf_allocation_plan primary key from (person_scope) to
(person_scope, plan_label) so a person can store multiple named plans.
Backfills existing rows with plan_label = 'Default'.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = "0005_person_scoped_plans"
down_revision = "0004_research_tables"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # SQLite does not support altering a primary key directly, so we rebuild
    # the table with the new composite key.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS mf_allocation_plan_new (
            person_scope TEXT NOT NULL,
            plan_label TEXT NOT NULL DEFAULT 'Default',
            weights_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (person_scope, plan_label)
        )
        """
    )
    op.execute(
        """
        INSERT INTO mf_allocation_plan_new (person_scope, plan_label, weights_json, updated_at)
        SELECT person_scope, 'Default', weights_json, updated_at
        FROM mf_allocation_plan
        """
    )
    op.execute("DROP TABLE mf_allocation_plan")
    op.execute("ALTER TABLE mf_allocation_plan_new RENAME TO mf_allocation_plan")


def downgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS mf_allocation_plan_old (
            person_scope TEXT PRIMARY KEY,
            weights_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    op.execute(
        """
        INSERT INTO mf_allocation_plan_old (person_scope, weights_json, updated_at)
        SELECT person_scope, weights_json, updated_at
        FROM mf_allocation_plan
        GROUP BY person_scope
        """
    )
    op.execute("DROP TABLE mf_allocation_plan")
    op.execute("ALTER TABLE mf_allocation_plan_old RENAME TO mf_allocation_plan")