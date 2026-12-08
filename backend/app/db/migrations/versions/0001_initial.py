"""Initial schema: every table, constraint and index, plus least-privilege grants.

Revision ID: 0001
Revises:
Create Date: 2026-12-08

Written as plain SQL on purpose: the DDL is the reviewed contract (docs/schema.md mirrors it).
Objects are owned by docintel_owner (env.py runs `set role docintel_owner`).
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

TABLES = (
    "search_chunks",
    "processing_events",
    "jobs",
    "corrections",
    "validation_issues",
    "line_items",
    "invoices",
    "pages",
    "documents",
    "batches",
    "auth_events",
    "users",
)

SCHEMA = r"""
create extension if not exists vector;
create extension if not exists pg_trgm;
create extension if not exists citext;

create table users (
  id             uuid primary key default uuidv7(),
  email          citext not null unique check (length(email) between 3 and 254),
  password_hash  text not null,
  role           text not null check (role in ('reviewer', 'admin')),
  is_active      boolean not null default true,
  failed_logins  int not null default 0 check (failed_logins >= 0),
  locked_until   timestamptz,
  last_login_at  timestamptz,
  created_at     timestamptz not null default now()
);

create table auth_events (                -- login audit, append-only for the app
  id               bigint generated always as identity primary key,
  user_id          uuid references users(id),
  email_attempted  text check (length(email_attempted) <= 254),
  event            text not null check (event in ('login_ok', 'login_failed', 'locked', 'logout')),
  ip               inet,
  user_agent       text check (length(user_agent) <= 512),
  created_at       timestamptz not null default now()
);
create index auth_events_user_id_idx on auth_events (user_id) where user_id is not null;

create table batches (
  id          uuid primary key default uuidv7(),
  created_by  uuid not null references users(id),
  created_at  timestamptz not null default now()
);
create index batches_created_by_idx on batches (created_by);

create table documents (
  id                 uuid primary key default uuidv7(),
  batch_id           uuid not null references batches(id),
  original_filename  text not null check (length(original_filename) <= 255),
  detected_type      text not null
                     check (detected_type in ('pdf', 'image', 'xlsx', 'xls', 'csv', 'unsupported')),
  mime_type          text not null,
  size_bytes         bigint not null check (size_bytes >= 0),
  sha256             bytea not null check (length(sha256) = 32),
  storage_key        text not null,
  page_count         int check (page_count >= 0),
  segment_count      int check (segment_count >= 0),
  status             text not null default 'queued'
                     check (status in ('queued', 'processing', 'completed', 'needs_review', 'failed')),
  stage              text check (stage in ('parsing', 'ocr', 'segmenting', 'extracting',
                                           'validating', 'indexing')),
  pages_done         int not null default 0 check (pages_done >= 0),
  error_code         text,
  error_detail       text,
  duplicate_of       uuid references documents(id),
  file_purged_at     timestamptz,
  created_at         timestamptz not null default now(),
  updated_at         timestamptz not null default now(),
  completed_at       timestamptz
);
create index documents_batch_id_idx on documents (batch_id);
create index documents_sha256_idx on documents (sha256);
create index documents_status_created_idx on documents (status, created_at desc);
create index documents_created_id_idx on documents (created_at desc, id desc);  -- keyset pages
create index documents_duplicate_of_idx on documents (duplicate_of) where duplicate_of is not null;

create table pages (                      -- extracted text, one row per page or sheet
  id              bigint generated always as identity primary key,
  document_id     uuid not null references documents(id) on delete cascade,
  page_no         int not null check (page_no >= 1),
  sheet_name      text,
  source          text not null check (source in ('text_layer', 'ocr', 'spreadsheet')),
  text            text not null,
  layout          jsonb,                  -- lines/words with bounding boxes
  ocr_confidence  real check (ocr_confidence between 0 and 1),
  image_key       text,                   -- rendered page image for the viewer
  unique (document_id, page_no)           -- also serves the document_id foreign key
);

create table invoices (                   -- structured results, one per segment or ledger row
  id                   uuid primary key default uuidv7(),
  document_id          uuid not null references documents(id) on delete cascade,
  segment_no           int not null check (segment_no >= 0),
  page_start           int check (page_start >= 1),
  page_end             int,
  sheet_row            int check (sheet_row >= 1),
  invoice_number       text,
  invoice_number_norm  text,              -- upper-case, alphanumerics only
  invoice_date         date,
  supplier_name        text,
  supplier_norm        text,              -- lower-case, legal suffixes stripped
  customer_name        text,
  subtotal             numeric(18,4),
  tax                  numeric(18,4),
  total                numeric(18,4),
  currency             char(3) check (currency ~ '^[A-Z]{3}$'),
  review_status        text not null
                       check (review_status in ('auto_approved', 'needs_review', 'approved',
                                                'rejected')),
  extraction           jsonb not null,    -- full model output incl. evidence + confidence
  provider             text,              -- gemini | openrouter | rules (ledger rows) | fake
  model                text,
  prompt_version       text,
  prompt_hash          text,
  input_tokens         int check (input_tokens >= 0),
  output_tokens        int check (output_tokens >= 0),
  version              int not null default 1 check (version >= 1),  -- optimistic locking
  created_at           timestamptz not null default now(),
  updated_at           timestamptz not null default now(),
  unique (document_id, segment_no),       -- idempotent upsert key; serves the foreign key
  check (page_end >= page_start)
);
create index invoices_dup_key_idx on invoices (supplier_norm, invoice_number_norm);
create index invoices_supplier_trgm_idx on invoices using gin (supplier_norm gin_trgm_ops);
create index invoices_invoice_date_idx on invoices (invoice_date);
create index invoices_review_queue_idx on invoices (created_at desc)
  where review_status = 'needs_review';

create table line_items (
  id          bigint generated always as identity primary key,
  invoice_id  uuid not null references invoices(id) on delete cascade,
  position    int not null check (position >= 0),
  description text,
  quantity    numeric(18,4),
  unit_price  numeric(18,4),
  amount      numeric(18,4),
  page_no     int check (page_no >= 1),
  unique (invoice_id, position)           -- also serves the invoice_id foreign key
);

create table validation_issues (
  id                  bigint generated always as identity primary key,
  invoice_id          uuid not null references invoices(id) on delete cascade,
  rule_code           text not null,
  severity            text not null check (severity in ('error', 'warning')),
  field               text,
  message             text not null,
  expected            text,
  actual              text,
  related_invoice_id  uuid references invoices(id) on delete set null,
  resolved_at         timestamptz,
  resolved_by         uuid references users(id),
  created_at          timestamptz not null default now()
);
create index validation_issues_invoice_id_idx on validation_issues (invoice_id);
create index validation_issues_related_idx on validation_issues (related_invoice_id)
  where related_invoice_id is not null;
create index validation_issues_resolved_by_idx on validation_issues (resolved_by)
  where resolved_by is not null;
create index validation_issues_open_idx on validation_issues (invoice_id) where resolved_at is null;

create table corrections (                -- manual edits, append-only audit trail
  id            bigint generated always as identity primary key,
  invoice_id    uuid not null references invoices(id) on delete cascade,
  field_path    text not null,            -- e.g. "total", "line_items[2].amount"
  old_value     jsonb,
  new_value     jsonb,
  corrected_by  uuid not null references users(id),
  created_at    timestamptz not null default now()
);
create index corrections_invoice_id_idx on corrections (invoice_id);
create index corrections_corrected_by_idx on corrections (corrected_by);

create table jobs (                       -- processing attempts
  id              bigint generated always as identity primary key,
  document_id     uuid not null references documents(id) on delete cascade,
  stage           text not null,
  attempt         int not null check (attempt >= 1),
  status          text not null check (status in ('running', 'succeeded', 'failed')),
  celery_task_id  text,
  error_code      text,
  error_detail    text,
  started_at      timestamptz not null default now(),
  finished_at     timestamptz
);
create index jobs_document_id_idx on jobs (document_id);

create table processing_events (          -- processing history, append-only for the app
  id           bigint generated always as identity primary key,
  document_id  uuid not null references documents(id) on delete cascade,
  job_id       bigint references jobs(id) on delete set null,
  user_id      uuid references users(id),  -- who acted (approve, reject, reprocess)
  event        text not null,             -- stage_started|stage_finished|progress|retried|...
  detail       jsonb,
  duration_ms  int check (duration_ms >= 0),
  created_at   timestamptz not null default now()
);
create index processing_events_document_created_idx on processing_events (document_id, created_at);
create index processing_events_job_id_idx on processing_events (job_id) where job_id is not null;
create index processing_events_user_id_idx on processing_events (user_id) where user_id is not null;

create table search_chunks (              -- keyword + semantic search
  id           bigint generated always as identity primary key,
  document_id  uuid not null references documents(id) on delete cascade,
  invoice_id   uuid references invoices(id) on delete cascade,
  page_no      int,
  content      text not null,
  tsv          tsvector generated always as (to_tsvector('simple'::regconfig, content)) stored,
  embedding    vector(384) not null
);
create index search_chunks_document_id_idx on search_chunks (document_id);
create index search_chunks_invoice_id_idx on search_chunks (invoice_id) where invoice_id is not null;
create index search_chunks_tsv_idx on search_chunks using gin (tsv);
create index search_chunks_embedding_idx on search_chunks using hnsw (embedding vector_cosine_ops);

-- updated_at follows every update without each caller remembering to set it
create function set_updated_at() returns trigger language plpgsql as $$
begin
  new.updated_at := now();
  return new;
end
$$;
revoke execute on function set_updated_at() from public;
create trigger documents_set_updated_at before update on documents
  for each row execute function set_updated_at();
create trigger invoices_set_updated_at before update on invoices
  for each row execute function set_updated_at();
"""

GRANTS = r"""
grant usage on schema public to docintel_app, docintel_readonly;

-- business tables: read and write, no delete
grant select, insert, update on batches, documents, pages, invoices, jobs to docintel_app;
-- users: login bookkeeping only; role and is_active changes need a privileged connection
grant select, insert on users to docintel_app;
grant update (failed_logins, locked_until, last_login_at, password_hash) on users to docintel_app;
-- rebuilt on re-validation and reindex
grant select, insert, update, delete on validation_issues, line_items, search_chunks
  to docintel_app;
-- audit trail: append-only even for the app
grant select, insert on processing_events, corrections, auth_events to docintel_app;

grant select on all tables in schema public to docintel_readonly;
-- eval/reporting has no business with password hashes or the login audit (emails, IPs)
revoke select on users, auth_events from docintel_readonly;
grant select (id, email, role, is_active, created_at, last_login_at) on users to docintel_readonly;

-- future tables: nothing for the app until a migration grants it; readonly may read
alter default privileges for role docintel_owner in schema public
  revoke all on tables from public;
alter default privileges for role docintel_owner in schema public
  grant select on tables to docintel_readonly;
alter default privileges for role docintel_owner
  revoke execute on functions from public;
"""


def upgrade() -> None:
    op.execute(SCHEMA)
    op.execute(GRANTS)


def downgrade() -> None:
    op.execute("drop table if exists " + ", ".join(TABLES) + " cascade")
    op.execute("drop function if exists set_updated_at()")
