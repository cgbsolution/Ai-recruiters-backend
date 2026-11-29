"""Candidate ID per tenant (CAND-00001)

Revision ID: f1q6r7s8t9u0
Revises: e0p5q6r7s8t9
Create Date: 2026-11-27 12:00:00.000000

Every candidate row gets a number of its own inside its tenant (the job's
organization): candidates.candidate_seq, issued from
candidate_code_counters, which only ever goes up — so a number is never handed
out twice, not even after the candidate is deleted. Shown as CAND-00042.

Existing rows are numbered here in the order they were created (by id),
separately per organization; candidates with no tenant (no job, or a job
without an organization) share scope 0. Each tenant's counter then starts after
its highest number. The unique index enforces one number per tenant.

Additive only — safe on a live database. Re-running it numbers only rows that
still have no number.
"""
import sqlalchemy as sa
from alembic import op

from app.migration_helpers import add_column_if_missing, create_table_if_missing, has_column, has_index, has_table

revision = "f1q6r7s8t9u0"
down_revision = "e0p5q6r7s8t9"
branch_labels = None
depends_on = None

_INDEX = "uq_candidates_seq_per_org"


def upgrade() -> None:
    add_column_if_missing("candidates", sa.Column("candidate_seq", sa.Integer(), nullable=True))
    add_column_if_missing("candidates", sa.Column("candidate_seq_org_id", sa.Integer(), nullable=True))
    create_table_if_missing(
        "candidate_code_counters",
        sa.Column("scope_id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("last_number", sa.Integer(), nullable=False),
    )

    # Number rows that have none yet, continuing after any number already used
    # in the same tenant — on a re-run that includes the counter, which also
    # remembers numbers whose candidates were deleted since.
    op.execute(
        """
        WITH used AS (
            SELECT scope, MAX(top) AS top
              FROM (
                    SELECT COALESCE(candidate_seq_org_id, 0) AS scope, MAX(candidate_seq) AS top
                      FROM candidates
                     WHERE candidate_seq IS NOT NULL
                     GROUP BY 1
                    UNION ALL
                    SELECT scope_id, last_number FROM candidate_code_counters
                   ) issued
             GROUP BY scope
        ),
        numbered AS (
            SELECT c.id,
                   j.organization_id AS org_id,
                   COALESCE(u.top, 0)
                     + ROW_NUMBER() OVER (PARTITION BY COALESCE(j.organization_id, 0) ORDER BY c.id) AS seq
              FROM candidates c
              LEFT JOIN jobs j ON j.id = c.job_id
              LEFT JOIN used u ON u.scope = COALESCE(j.organization_id, 0)
             WHERE c.candidate_seq IS NULL
        )
        UPDATE candidates
           SET candidate_seq = numbered.seq,
               candidate_seq_org_id = numbered.org_id
          FROM numbered
         WHERE candidates.id = numbered.id
        """
    )

    op.execute(
        """
        INSERT INTO candidate_code_counters (scope_id, last_number)
        SELECT COALESCE(candidate_seq_org_id, 0), MAX(candidate_seq)
          FROM candidates
         WHERE candidate_seq IS NOT NULL
         GROUP BY 1
        ON CONFLICT (scope_id)
        DO UPDATE SET last_number = GREATEST(candidate_code_counters.last_number, EXCLUDED.last_number)
        """
    )

    if not has_index("candidates", _INDEX):
        op.execute(
            f"CREATE UNIQUE INDEX {_INDEX} ON candidates (COALESCE(candidate_seq_org_id, 0), candidate_seq)"
        )


def downgrade() -> None:
    if has_index("candidates", _INDEX):
        op.drop_index(_INDEX, table_name="candidates")
    if has_table("candidate_code_counters"):
        op.drop_table("candidate_code_counters")
    for column in ("candidate_seq_org_id", "candidate_seq"):
        if has_column("candidates", column):
            op.drop_column("candidates", column)
