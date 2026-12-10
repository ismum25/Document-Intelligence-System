-- Runs once, as the bootstrap superuser, when the database volume is first created.
-- Role passwords come from the environment (psql \getenv) and are stored as scram-sha-256.
-- Table grants live in the migrations (backend/app/db/migrations/versions/0001_initial.py).
\set ON_ERROR_STOP on
\getenv db_name POSTGRES_DB
\getenv migrator_pw DOCINTEL_MIGRATOR_PASSWORD
\getenv app_pw DOCINTEL_APP_PASSWORD
\getenv readonly_pw DOCINTEL_READONLY_PASSWORD

set password_encryption = 'scram-sha-256';

-- Owns the schema and every table; cannot log in.
create role docintel_owner nologin;
-- Used only by Alembic; acts as the owner via `set role docintel_owner`.
create role docintel_migrator login noinherit password :'migrator_pw' in role docintel_owner;
-- API and workers: DML only, granted per table by the migrations.
create role docintel_app login password :'app_pw' connection limit 60;
-- Eval and reporting.
create role docintel_readonly login password :'readonly_pw' connection limit 5;

-- API sets 15 s and workers 60 s per connection; these are ceilings for anything else.
alter role docintel_app set statement_timeout = '60s';
alter role docintel_app set idle_in_transaction_session_timeout = '60s';
alter role docintel_readonly set statement_timeout = '120s';
alter role docintel_readonly set idle_in_transaction_session_timeout = '60s';
alter role docintel_readonly set default_transaction_read_only = on;
alter role docintel_migrator set idle_in_transaction_session_timeout = '300s';

-- Lock down defaults: nobody gets anything implicitly.
revoke all on database :"db_name" from public;
grant connect on database :"db_name" to docintel_migrator, docintel_app, docintel_readonly;
revoke all on schema public from public;
alter schema public owner to docintel_owner;
grant usage on schema public to docintel_app, docintel_readonly;

-- Extensions need superuser (pgvector is not a trusted extension); the migration re-asserts them.
create extension if not exists vector;
create extension if not exists pg_trgm;
create extension if not exists citext;
