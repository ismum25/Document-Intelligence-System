"""Extraction: invoices belong to a processing run; index for the fuzzy duplicate lookup.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-09
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

UPGRADE = r"""
-- Invoices are upserted per (document_id, segment_no) and never deleted by the app role (that
-- would cascade into the corrections audit trail). A reprocess that finds fewer segments leaves
-- older rows behind; only rows whose run_no equals documents.run_no are current.
alter table invoices add column run_no int not null default 1 check (run_no >= 1);

-- POSSIBLE_DUPLICATE: same total, invoice date within 3 days, then trigram similarity on the
-- few rows left. Equality on total plus a range on date makes this a tight index scan.
create index invoices_total_date_idx on invoices (total, invoice_date) where total is not null;
"""

DOWNGRADE = r"""
drop index if exists invoices_total_date_idx;
alter table invoices drop column if exists run_no;
"""


def upgrade() -> None:
    op.execute(UPGRADE)


def downgrade() -> None:
    op.execute(DOWNGRADE)
