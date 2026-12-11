# Database schema

Postgres 18 with `pgvector`, `pg_trgm` and `citext`. The DDL is written as plain SQL in three
reviewed migrations (`backend/app/db/migrations/versions/0001_initial.py`, `0002_ingestion.py`,
`0003_extraction.py`); the SQLAlchemy models mirror it and
`tests/integration/test_schema.py` fails if they drift.

Conventions: UUIDv7 keys for rows that appear in URLs (time-ordered, so no index
fragmentation), `bigint generated always as identity` for internal tables, `numeric(18,4)` for
money (never float), `timestamptz`, `text` with check constraints instead of `varchar(n)`, an
index on every foreign key, partial indexes for hot filters.

## Entities

```mermaid
erDiagram
  users ||--o{ batches : uploads
  users ||--o{ auth_events : "login audit"
  batches ||--|{ documents : contains
  documents ||--o{ pages : "one row per page or sheet"
  documents ||--o{ invoices : "one per segment or ledger row"
  documents ||--o{ jobs : "processing attempts"
  documents ||--o{ processing_events : "history (append-only)"
  documents ||--o{ search_chunks : indexed
  documents |o--o{ documents : "duplicate_of"
  invoices ||--o{ line_items : has
  invoices ||--o{ validation_issues : raises
  invoices ||--o{ corrections : "edits (append-only)"
  invoices ||--o{ search_chunks : indexed
  validation_issues }o--o| invoices : "related_invoice_id"
```

## Processing runs

Reprocessing bumps `documents.run_no`. `pages.run_no` and `invoices.run_no` record which run
wrote each row. The app role cannot delete pages or invoices (deleting an invoice would cascade
into the corrections audit trail), so readers take only rows whose `run_no` equals the
document's (`current_invoice()` in `app/db/models.py`). Tasks carry the run number and every
write is conditional on it, so a stale task can never touch a newer run.

## Roles and grants

Created by `infra/postgres/init/01-roles.sql`; grants are part of migration 0001.

| Role | Login | Used by | Can |
|---|---|---|---|
| `docintel_owner` | no | owns every object | everything (DDL) |
| `docintel_migrator` | yes | Alembic only (`make migrate`) | member of owner |
| `docintel_app` | yes | API and workers | DML below, connection limit 60, statement and idle timeouts |
| `docintel_readonly` | yes | eval and reporting | `select`, except password hashes and the login audit |

| Table | `docintel_app` |
|---|---|
| batches, documents, pages, invoices, jobs | select, insert, update |
| users | select, insert; update of login bookkeeping columns only |
| validation_issues, line_items, search_chunks | select, insert, update, delete (rebuilt on revalidation and reindex) |
| processing_events, corrections, auth_events | select, insert only: the audit trail is append-only even for the app |

`alter default privileges` keeps future tables closed until a migration grants access.

## Indexes worth knowing

| Index | Serves |
|---|---|
| `documents_created_id_idx (created_at desc, id desc)` | keyset pagination of the document list |
| `documents_live_storage_key_idx` (partial), `pages_image_key_idx` | the retention purge's "is this object still used" check |
| `invoices_dup_key_idx (supplier_norm, invoice_number_norm)` | exact duplicate lookup |
| `invoices_supplier_trgm_idx` (GIN, trigram) | fuzzy supplier filter (`ilike`) |
| `invoices_total_date_idx (total, invoice_date)` | possible-duplicate lookup: equal total, date within 3 days |
| `invoices_review_queue_idx` (partial, `needs_review`) | the review backlog |
| `validation_issues_open_idx` (partial, unresolved) | open issues per invoice |
| `search_chunks_tsv_idx` (GIN), `search_chunks_embedding_idx` (HNSW, cosine) | hybrid search |

## DDL

Generated with `pg_dump --schema-only` from a database migrated to head.

```sql
CREATE EXTENSION IF NOT EXISTS citext WITH SCHEMA public;

CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public;

CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;

CREATE FUNCTION public.set_updated_at() RETURNS trigger
    LANGUAGE plpgsql
    AS $$
begin
  if new.updated_at is not distinct from old.updated_at then
    new.updated_at := now();
  end if;
  return new;
end
$$;

CREATE TABLE public.alembic_version (
    version_num character varying(32) NOT NULL
);

CREATE TABLE public.auth_events (
    id bigint NOT NULL,
    user_id uuid,
    email_attempted text,
    event text NOT NULL,
    ip inet,
    user_agent text,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT auth_events_email_attempted_check CHECK ((length(email_attempted) <= 254)),
    CONSTRAINT auth_events_event_check CHECK ((event = ANY (ARRAY['login_ok'::text, 'login_failed'::text, 'locked'::text, 'logout'::text]))),
    CONSTRAINT auth_events_user_agent_check CHECK ((length(user_agent) <= 512))
);

ALTER TABLE public.auth_events ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.auth_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.batches (
    id uuid DEFAULT uuidv7() NOT NULL,
    created_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

CREATE TABLE public.corrections (
    id bigint NOT NULL,
    invoice_id uuid NOT NULL,
    field_path text NOT NULL,
    old_value jsonb,
    new_value jsonb,
    corrected_by uuid NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL
);

ALTER TABLE public.corrections ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.corrections_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.documents (
    id uuid DEFAULT uuidv7() NOT NULL,
    batch_id uuid NOT NULL,
    original_filename text NOT NULL,
    detected_type text NOT NULL,
    mime_type text NOT NULL,
    size_bytes bigint NOT NULL,
    sha256 bytea,
    storage_key text,
    page_count integer,
    segment_count integer,
    status text DEFAULT 'queued'::text NOT NULL,
    stage text,
    pages_done integer DEFAULT 0 NOT NULL,
    error_code text,
    error_detail text,
    duplicate_of uuid,
    file_purged_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    completed_at timestamp with time zone,
    run_no integer DEFAULT 1 NOT NULL,
    CONSTRAINT documents_detected_type_check CHECK ((detected_type = ANY (ARRAY['pdf'::text, 'image'::text, 'xlsx'::text, 'xls'::text, 'csv'::text, 'unsupported'::text]))),
    CONSTRAINT documents_original_filename_check CHECK ((length(original_filename) <= 255)),
    CONSTRAINT documents_page_count_check CHECK ((page_count >= 0)),
    CONSTRAINT documents_pages_done_check CHECK ((pages_done >= 0)),
    CONSTRAINT documents_run_no_check CHECK ((run_no >= 1)),
    CONSTRAINT documents_segment_count_check CHECK ((segment_count >= 0)),
    CONSTRAINT documents_sha256_check CHECK ((length(sha256) = 32)),
    CONSTRAINT documents_size_bytes_check CHECK ((size_bytes >= 0)),
    CONSTRAINT documents_stage_check CHECK ((stage = ANY (ARRAY['parsing'::text, 'ocr'::text, 'segmenting'::text, 'extracting'::text, 'validating'::text, 'indexing'::text]))),
    CONSTRAINT documents_status_check CHECK ((status = ANY (ARRAY['queued'::text, 'processing'::text, 'completed'::text, 'needs_review'::text, 'failed'::text]))),
    CONSTRAINT documents_stored_file_check CHECK (((sha256 IS NULL) = (storage_key IS NULL)))
);

CREATE TABLE public.invoices (
    id uuid DEFAULT uuidv7() NOT NULL,
    document_id uuid NOT NULL,
    segment_no integer NOT NULL,
    page_start integer,
    page_end integer,
    sheet_row integer,
    invoice_number text,
    invoice_number_norm text,
    invoice_date date,
    supplier_name text,
    supplier_norm text,
    customer_name text,
    subtotal numeric(18,4),
    tax numeric(18,4),
    total numeric(18,4),
    currency character(3),
    review_status text NOT NULL,
    extraction jsonb NOT NULL,
    provider text,
    model text,
    prompt_version text,
    prompt_hash text,
    input_tokens integer,
    output_tokens integer,
    version integer DEFAULT 1 NOT NULL,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    updated_at timestamp with time zone DEFAULT now() NOT NULL,
    run_no integer DEFAULT 1 NOT NULL,
    CONSTRAINT invoices_check CHECK ((page_end >= page_start)),
    CONSTRAINT invoices_currency_check CHECK ((currency ~ '^[A-Z]{3}$'::text)),
    CONSTRAINT invoices_input_tokens_check CHECK ((input_tokens >= 0)),
    CONSTRAINT invoices_output_tokens_check CHECK ((output_tokens >= 0)),
    CONSTRAINT invoices_page_start_check CHECK ((page_start >= 1)),
    CONSTRAINT invoices_review_status_check CHECK ((review_status = ANY (ARRAY['auto_approved'::text, 'needs_review'::text, 'approved'::text, 'rejected'::text]))),
    CONSTRAINT invoices_run_no_check CHECK ((run_no >= 1)),
    CONSTRAINT invoices_segment_no_check CHECK ((segment_no >= 0)),
    CONSTRAINT invoices_sheet_row_check CHECK ((sheet_row >= 1)),
    CONSTRAINT invoices_version_check CHECK ((version >= 1))
);

CREATE TABLE public.jobs (
    id bigint NOT NULL,
    document_id uuid NOT NULL,
    stage text NOT NULL,
    attempt integer NOT NULL,
    status text NOT NULL,
    celery_task_id text,
    error_code text,
    error_detail text,
    started_at timestamp with time zone DEFAULT now() NOT NULL,
    finished_at timestamp with time zone,
    CONSTRAINT jobs_attempt_check CHECK ((attempt >= 1)),
    CONSTRAINT jobs_status_check CHECK ((status = ANY (ARRAY['running'::text, 'succeeded'::text, 'failed'::text])))
);

ALTER TABLE public.jobs ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.jobs_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.line_items (
    id bigint NOT NULL,
    invoice_id uuid NOT NULL,
    "position" integer NOT NULL,
    description text,
    quantity numeric(18,4),
    unit_price numeric(18,4),
    amount numeric(18,4),
    page_no integer,
    CONSTRAINT line_items_page_no_check CHECK ((page_no >= 1)),
    CONSTRAINT line_items_position_check CHECK (("position" >= 0))
);

ALTER TABLE public.line_items ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.line_items_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.pages (
    id bigint NOT NULL,
    document_id uuid NOT NULL,
    page_no integer NOT NULL,
    sheet_name text,
    source text NOT NULL,
    text text NOT NULL,
    layout jsonb,
    ocr_confidence real,
    image_key text,
    run_no integer DEFAULT 1 NOT NULL,
    CONSTRAINT pages_ocr_confidence_check CHECK (((ocr_confidence >= (0)::double precision) AND (ocr_confidence <= (1)::double precision))),
    CONSTRAINT pages_page_no_check CHECK ((page_no >= 1)),
    CONSTRAINT pages_run_no_check CHECK ((run_no >= 1)),
    CONSTRAINT pages_source_check CHECK ((source = ANY (ARRAY['text_layer'::text, 'ocr'::text, 'spreadsheet'::text])))
);

ALTER TABLE public.pages ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.pages_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.processing_events (
    id bigint NOT NULL,
    document_id uuid NOT NULL,
    job_id bigint,
    user_id uuid,
    event text NOT NULL,
    detail jsonb,
    duration_ms integer,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT processing_events_duration_ms_check CHECK ((duration_ms >= 0))
);

ALTER TABLE public.processing_events ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.processing_events_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.search_chunks (
    id bigint NOT NULL,
    document_id uuid NOT NULL,
    invoice_id uuid,
    page_no integer,
    content text NOT NULL,
    tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple'::regconfig, content)) STORED,
    embedding public.vector(384) NOT NULL
);

ALTER TABLE public.search_chunks ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.search_chunks_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

CREATE TABLE public.users (
    id uuid DEFAULT uuidv7() NOT NULL,
    email public.citext NOT NULL,
    password_hash text NOT NULL,
    role text NOT NULL,
    is_active boolean DEFAULT true NOT NULL,
    failed_logins integer DEFAULT 0 NOT NULL,
    locked_until timestamp with time zone,
    last_login_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT users_email_check CHECK (((length((email)::text) >= 3) AND (length((email)::text) <= 254))),
    CONSTRAINT users_failed_logins_check CHECK ((failed_logins >= 0)),
    CONSTRAINT users_role_check CHECK ((role = ANY (ARRAY['reviewer'::text, 'admin'::text])))
);

CREATE TABLE public.validation_issues (
    id bigint NOT NULL,
    invoice_id uuid NOT NULL,
    rule_code text NOT NULL,
    severity text NOT NULL,
    field text,
    message text NOT NULL,
    expected text,
    actual text,
    related_invoice_id uuid,
    resolved_at timestamp with time zone,
    resolved_by uuid,
    created_at timestamp with time zone DEFAULT now() NOT NULL,
    CONSTRAINT validation_issues_severity_check CHECK ((severity = ANY (ARRAY['error'::text, 'warning'::text])))
);

ALTER TABLE public.validation_issues ALTER COLUMN id ADD GENERATED ALWAYS AS IDENTITY (
    SEQUENCE NAME public.validation_issues_id_seq
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1
);

ALTER TABLE ONLY public.alembic_version
    ADD CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num);

ALTER TABLE ONLY public.auth_events
    ADD CONSTRAINT auth_events_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.batches
    ADD CONSTRAINT batches_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.corrections
    ADD CONSTRAINT corrections_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.documents
    ADD CONSTRAINT documents_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.invoices
    ADD CONSTRAINT invoices_document_id_segment_no_key UNIQUE (document_id, segment_no);

ALTER TABLE ONLY public.invoices
    ADD CONSTRAINT invoices_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.jobs
    ADD CONSTRAINT jobs_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.line_items
    ADD CONSTRAINT line_items_invoice_id_position_key UNIQUE (invoice_id, "position");

ALTER TABLE ONLY public.line_items
    ADD CONSTRAINT line_items_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.pages
    ADD CONSTRAINT pages_document_id_page_no_key UNIQUE (document_id, page_no);

ALTER TABLE ONLY public.pages
    ADD CONSTRAINT pages_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.processing_events
    ADD CONSTRAINT processing_events_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.search_chunks
    ADD CONSTRAINT search_chunks_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_email_key UNIQUE (email);

ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_pkey PRIMARY KEY (id);

ALTER TABLE ONLY public.validation_issues
    ADD CONSTRAINT validation_issues_pkey PRIMARY KEY (id);

CREATE INDEX auth_events_user_id_idx ON public.auth_events USING btree (user_id) WHERE (user_id IS NOT NULL);

CREATE INDEX batches_created_by_idx ON public.batches USING btree (created_by);

CREATE INDEX corrections_corrected_by_idx ON public.corrections USING btree (corrected_by);

CREATE INDEX corrections_invoice_id_idx ON public.corrections USING btree (invoice_id);

CREATE INDEX documents_batch_id_idx ON public.documents USING btree (batch_id);

CREATE INDEX documents_created_id_idx ON public.documents USING btree (created_at DESC, id DESC);

CREATE INDEX documents_duplicate_of_idx ON public.documents USING btree (duplicate_of) WHERE (duplicate_of IS NOT NULL);

CREATE INDEX documents_live_storage_key_idx ON public.documents USING btree (storage_key) WHERE ((file_purged_at IS NULL) AND (storage_key IS NOT NULL));

CREATE INDEX documents_sha256_idx ON public.documents USING btree (sha256);

CREATE INDEX documents_status_created_idx ON public.documents USING btree (status, created_at DESC);

CREATE INDEX invoices_dup_key_idx ON public.invoices USING btree (supplier_norm, invoice_number_norm);

CREATE INDEX invoices_invoice_date_idx ON public.invoices USING btree (invoice_date);

CREATE INDEX invoices_review_queue_idx ON public.invoices USING btree (created_at DESC) WHERE (review_status = 'needs_review'::text);

CREATE INDEX invoices_supplier_trgm_idx ON public.invoices USING gin (supplier_norm public.gin_trgm_ops);

CREATE INDEX invoices_total_date_idx ON public.invoices USING btree (total, invoice_date) WHERE (total IS NOT NULL);

CREATE INDEX jobs_document_id_idx ON public.jobs USING btree (document_id);

CREATE INDEX pages_image_key_idx ON public.pages USING btree (image_key) WHERE (image_key IS NOT NULL);

CREATE INDEX processing_events_document_created_idx ON public.processing_events USING btree (document_id, created_at);

CREATE INDEX processing_events_job_id_idx ON public.processing_events USING btree (job_id) WHERE (job_id IS NOT NULL);

CREATE INDEX processing_events_user_id_idx ON public.processing_events USING btree (user_id) WHERE (user_id IS NOT NULL);

CREATE INDEX search_chunks_document_id_idx ON public.search_chunks USING btree (document_id);

CREATE INDEX search_chunks_embedding_idx ON public.search_chunks USING hnsw (embedding public.vector_cosine_ops);

CREATE INDEX search_chunks_invoice_id_idx ON public.search_chunks USING btree (invoice_id) WHERE (invoice_id IS NOT NULL);

CREATE INDEX search_chunks_tsv_idx ON public.search_chunks USING gin (tsv);

CREATE INDEX validation_issues_invoice_id_idx ON public.validation_issues USING btree (invoice_id);

CREATE INDEX validation_issues_open_idx ON public.validation_issues USING btree (invoice_id) WHERE (resolved_at IS NULL);

CREATE INDEX validation_issues_related_idx ON public.validation_issues USING btree (related_invoice_id) WHERE (related_invoice_id IS NOT NULL);

CREATE INDEX validation_issues_resolved_by_idx ON public.validation_issues USING btree (resolved_by) WHERE (resolved_by IS NOT NULL);

CREATE TRIGGER documents_set_updated_at BEFORE UPDATE ON public.documents FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

CREATE TRIGGER invoices_set_updated_at BEFORE UPDATE ON public.invoices FOR EACH ROW EXECUTE FUNCTION public.set_updated_at();

ALTER TABLE ONLY public.auth_events
    ADD CONSTRAINT auth_events_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id);

ALTER TABLE ONLY public.batches
    ADD CONSTRAINT batches_created_by_fkey FOREIGN KEY (created_by) REFERENCES public.users(id);

ALTER TABLE ONLY public.corrections
    ADD CONSTRAINT corrections_corrected_by_fkey FOREIGN KEY (corrected_by) REFERENCES public.users(id);

ALTER TABLE ONLY public.corrections
    ADD CONSTRAINT corrections_invoice_id_fkey FOREIGN KEY (invoice_id) REFERENCES public.invoices(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.documents
    ADD CONSTRAINT documents_batch_id_fkey FOREIGN KEY (batch_id) REFERENCES public.batches(id);

ALTER TABLE ONLY public.documents
    ADD CONSTRAINT documents_duplicate_of_fkey FOREIGN KEY (duplicate_of) REFERENCES public.documents(id);

ALTER TABLE ONLY public.invoices
    ADD CONSTRAINT invoices_document_id_fkey FOREIGN KEY (document_id) REFERENCES public.documents(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.jobs
    ADD CONSTRAINT jobs_document_id_fkey FOREIGN KEY (document_id) REFERENCES public.documents(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.line_items
    ADD CONSTRAINT line_items_invoice_id_fkey FOREIGN KEY (invoice_id) REFERENCES public.invoices(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.pages
    ADD CONSTRAINT pages_document_id_fkey FOREIGN KEY (document_id) REFERENCES public.documents(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.processing_events
    ADD CONSTRAINT processing_events_document_id_fkey FOREIGN KEY (document_id) REFERENCES public.documents(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.processing_events
    ADD CONSTRAINT processing_events_job_id_fkey FOREIGN KEY (job_id) REFERENCES public.jobs(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.processing_events
    ADD CONSTRAINT processing_events_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id);

ALTER TABLE ONLY public.search_chunks
    ADD CONSTRAINT search_chunks_document_id_fkey FOREIGN KEY (document_id) REFERENCES public.documents(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.search_chunks
    ADD CONSTRAINT search_chunks_invoice_id_fkey FOREIGN KEY (invoice_id) REFERENCES public.invoices(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.validation_issues
    ADD CONSTRAINT validation_issues_invoice_id_fkey FOREIGN KEY (invoice_id) REFERENCES public.invoices(id) ON DELETE CASCADE;

ALTER TABLE ONLY public.validation_issues
    ADD CONSTRAINT validation_issues_related_invoice_id_fkey FOREIGN KEY (related_invoice_id) REFERENCES public.invoices(id) ON DELETE SET NULL;

ALTER TABLE ONLY public.validation_issues
    ADD CONSTRAINT validation_issues_resolved_by_fkey FOREIGN KEY (resolved_by) REFERENCES public.users(id);
```
