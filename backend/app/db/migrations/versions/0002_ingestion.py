"""Ingestion: files rejected before storage have no hash/key; indexes for the purge check.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-09
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

UPGRADE = r"""
-- A file over MAX_UPLOAD_MB is cut off mid-stream: it is still recorded (failed, FILE_TOO_LARGE)
-- but has no complete hash and nothing stored.
alter table documents alter column sha256 drop not null;
alter table documents alter column storage_key drop not null;
alter table documents add constraint documents_stored_file_check
  check ((sha256 is null) = (storage_key is null));

-- Processing runs: reprocessing bumps documents.run_no; a page counts as done only when it was
-- written by the current run (pages are upserted, never deleted, by the app role).
alter table documents add column run_no int not null default 1 check (run_no >= 1);
alter table pages add column run_no int not null default 1 check (run_no >= 1);

-- updated_at: bump on every update unless the statement sets it explicitly (backfills, and
-- the stale-document recovery tests, need to place it in the past).
create or replace function set_updated_at() returns trigger language plpgsql as $$
begin
  if new.updated_at is not distinct from old.updated_at then
    new.updated_at := now();
  end if;
  return new;
end
$$;

-- purge-originals: "is this content-addressed object still used by a live document?"
create index documents_live_storage_key_idx on documents (storage_key)
  where file_purged_at is null and storage_key is not null;
create index pages_image_key_idx on pages (image_key) where image_key is not null;
"""

DOWNGRADE = r"""
create or replace function set_updated_at() returns trigger language plpgsql as $$
begin
  new.updated_at := now();
  return new;
end
$$;
alter table pages drop column if exists run_no;
alter table documents drop column if exists run_no;
drop index if exists pages_image_key_idx;
drop index if exists documents_live_storage_key_idx;
alter table documents drop constraint if exists documents_stored_file_check;
alter table documents alter column storage_key set not null;
alter table documents alter column sha256 set not null;
"""


def upgrade() -> None:
    op.execute(UPGRADE)


def downgrade() -> None:
    op.execute(DOWNGRADE)
