"""Admin commands: `docker compose exec api python -m app.cli <command>`."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Annotated

import structlog
import typer
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.logging import configure_logging
from app.core.security import PASSWORD_MAX, PASSWORD_MIN, Role, hash_password, utcnow
from app.db.models import Document, User
from app.db.session import worker_session
from app.services.reprocess import reset_for_reprocess
from app.services.retention import purge_older_than
from app.storage import get_storage
from app.workers.celery_app import enqueue

log = structlog.get_logger("app.cli")  # stable name even under `python -m`
cli = typer.Typer(add_completion=False, no_args_is_help=True)

PASSWORD_ENV = "DOCINTEL_ADMIN_PASSWORD"  # noqa: S105  (env var name, not a value)
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_COMMON = frozenset(
    {
        "password1234",
        "passwordpassword",
        "123456789012",
        "qwertyuiopas",
        "adminadminadmin",
        "letmeinletmein",
        "changemechangeme",
        "welcome12345",
    }
)


def password_problem(password: str, email: str) -> str | None:
    """Why `password` is too weak, or None. Length over composition rules (NIST 800-63B)."""
    if not PASSWORD_MIN <= len(password) <= PASSWORD_MAX:
        return f"must be {PASSWORD_MIN}-{PASSWORD_MAX} characters"
    if len(set(password)) < 6:
        return "uses too few distinct characters"
    lowered = password.lower()
    if lowered in _COMMON or "password" in lowered:
        return "is too common"
    local_part = email.split("@", 1)[0].lower()
    if len(local_part) >= 4 and local_part in lowered:
        return "must not contain the email name"
    return None


def _read_password(password_stdin: bool, email: str) -> str:
    if password_stdin:
        password = sys.stdin.readline().rstrip("\r\n")
    elif os.environ.get(PASSWORD_ENV):
        password = os.environ[PASSWORD_ENV]
    else:
        password = typer.prompt("Password", hide_input=True, confirmation_prompt=True)
    problem = password_problem(password, email)
    if problem:
        typer.echo(f"Password {problem}.", err=True)
        raise typer.Exit(code=2)
    return password


def _configure_cli_logging() -> None:
    # stdout only: a second RotatingFileHandler on the API's LOG_FILE could rotate it under
    # the running API.
    configure_logging(get_settings().model_copy(update={"log_file": None}))


@cli.command("create-admin")
def create_admin(
    email: Annotated[str, typer.Option(prompt=True, help="Login email")],
    role: Annotated[str, typer.Option(help="admin or reviewer")] = "admin",
    password_stdin: Annotated[
        bool, typer.Option("--password-stdin", help="Read the password from one stdin line")
    ] = False,
) -> None:
    """Create a user (admin by default). There are no default accounts.

    The password is prompted twice, or read from stdin (--password-stdin) or the
    DOCINTEL_ADMIN_PASSWORD env var for scripted setups. Never from argv (shell history, ps):
    pass the env var as `docker compose exec -e DOCINTEL_ADMIN_PASSWORD api ...` (name only, the
    value comes from your shell).
    """
    _configure_cli_logging()
    email = email.strip().lower()
    if not _EMAIL_RE.fullmatch(email) or len(email) > 254:
        typer.echo("That doesn't look like an email address.", err=True)
        raise typer.Exit(code=2)
    if role not in ("admin", "reviewer"):
        typer.echo("--role must be admin or reviewer.", err=True)
        raise typer.Exit(code=2)
    user_role: Role = "admin" if role == "admin" else "reviewer"
    password_hash = hash_password(_read_password(password_stdin, email))
    with worker_session() as session:
        if session.scalar(select(User.id).where(User.email == email)) is not None:
            typer.echo("A user with that email already exists.", err=True)
            raise typer.Exit(code=1)
        user = User(email=email, password_hash=password_hash, role=user_role)
        session.add(user)
        try:
            session.commit()
        except IntegrityError:
            typer.echo("A user with that email already exists.", err=True)
            raise typer.Exit(code=1) from None
        log.info("cli.user_created", user_id=str(user.id), role=user_role)
    typer.echo(f"Created {user_role} {email}")


def parse_age(value: str) -> int:
    """'90d' or '90' -> 90 days."""
    match = re.fullmatch(r"(\d{1,5})d?", value.strip())
    if not match or int(match.group(1)) < 1:
        raise typer.BadParameter("use a number of days such as 90d")
    return int(match.group(1))


@cli.command("purge-originals")
def purge_originals(
    older_than: Annotated[str, typer.Option(help="Age such as 90d")] = "",
) -> None:
    """Delete stored originals and page images older than N days (default RETENTION_DAYS).

    Extracted results and history are kept; an object still used by a newer duplicate stays.
    """
    _configure_cli_logging()
    settings = get_settings()
    days = parse_age(older_than) if older_than else settings.retention_days
    with worker_session() as session:
        count = purge_older_than(session, get_storage(settings.storage_root), days)
    typer.echo(f"Purged files of {count} document(s) older than {days} days")


@cli.command("reprocess")
def reprocess(
    status: Annotated[str, typer.Option(help="Documents in this status")] = "failed",
    since: Annotated[str | None, typer.Option(help="Created on or after (YYYY-MM-DD)")] = None,
    stale_minutes: Annotated[
        int, typer.Option(help="queued/processing only: untouched for at least this long")
    ] = 30,
) -> None:
    """Queue every matching document for a new run (e.g. after an outage).

    `--status queued` or `processing` is the recovery path for documents stuck because a broker
    or database outage stranded their tasks: only documents not updated for `--stale-minutes`
    are touched, so normal backlog and running work are left alone.
    """
    _configure_cli_logging()
    if status not in ("failed", "completed", "needs_review", "queued", "processing"):
        raise typer.BadParameter(
            "status must be failed, completed, needs_review, queued or processing"
        )
    stuck = status in ("queued", "processing")
    since_date = dt.date.fromisoformat(since) if since else None
    queued = skipped = 0
    with worker_session() as session:
        query = select(Document.id).where(Document.status == status)
        if since_date:
            query = query.where(Document.created_at >= since_date)
        if stuck:
            cutoff = utcnow() - dt.timedelta(minutes=max(1, stale_minutes))
            query = query.where(Document.updated_at < cutoff)
        ids = list(session.scalars(query))
        session.commit()
        for document_id in ids:
            try:
                doc = reset_for_reprocess(
                    session, document_id, None, is_admin=stuck, force=False, stale_processing=stuck
                )
            except AppError as exc:
                session.rollback()  # releases the row lock taken by reset_for_reprocess
                skipped += 1
                log.info("cli.reprocess_skipped", document_id=str(document_id), reason=exc.detail)
                continue
            enqueue("ingest_document", str(document_id), doc.run_no)
            queued += 1
    typer.echo(f"Queued {queued} document(s); skipped {skipped}")


@cli.command("export-openapi")
def export_openapi(
    out: Annotated[Path, typer.Option(help="Output file")] = Path("openapi.json"),
) -> None:
    """Write the OpenAPI spec (served only outside production) for frontend type generation."""
    from app.main import create_app

    settings = get_settings().model_copy(update={"env": "development"})
    out.write_text(json.dumps(create_app(settings).openapi(), indent=2) + "\n")
    typer.echo(f"Wrote {out}")


if __name__ == "__main__":
    cli()
