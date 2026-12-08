"""`create-admin` against the real database (rows persist; emails are random)."""

import secrets

import pytest
from sqlalchemy import select
from typer.testing import CliRunner

from app.cli import cli
from app.core.config import Settings
from app.core.security import verify_password
from app.db.models import User
from app.db.session import worker_session

PASSWORD = "tram-violet-ember-42-quiet"


@pytest.fixture
def email(env_settings: Settings, migrated: None) -> str:
    return f"admin-{secrets.token_hex(4)}@example.com"


def _user(email: str) -> User | None:
    with worker_session() as session:
        return session.scalar(select(User).where(User.email == email))


def test_create_admin_from_stdin(email: str) -> None:
    result = CliRunner().invoke(
        cli, ["create-admin", "--email", email, "--password-stdin"], input=PASSWORD + "\n"
    )
    assert result.exit_code == 0, result.output
    user = _user(email)
    assert user is not None and user.role == "admin" and user.is_active
    assert verify_password(user.password_hash, PASSWORD)
    assert PASSWORD not in result.output

    again = CliRunner().invoke(
        cli, ["create-admin", "--email", email, "--password-stdin"], input=PASSWORD + "\n"
    )
    assert again.exit_code == 1  # no silent overwrite of an existing account


def test_interactive_prompt_needs_matching_confirmation(email: str) -> None:
    mismatch = CliRunner().invoke(
        cli, ["create-admin", "--email", email], input=f"{PASSWORD}\nsomething-else-123\n"
    )
    assert mismatch.exit_code != 0 and _user(email) is None
    ok = CliRunner().invoke(
        cli,
        ["create-admin", "--email", email, "--role", "reviewer"],
        input=f"{PASSWORD}\n{PASSWORD}\n",
    )
    assert ok.exit_code == 0, ok.output
    user = _user(email)
    assert user is not None and user.role == "reviewer"


def test_weak_password_refused(email: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DOCINTEL_ADMIN_PASSWORD", "password1234")
    result = CliRunner().invoke(cli, ["create-admin", "--email", email])
    assert result.exit_code == 2
    assert _user(email) is None
