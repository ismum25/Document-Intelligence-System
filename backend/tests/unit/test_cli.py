import pytest

from app.cli import password_problem


@pytest.mark.parametrize(
    "password",
    [
        "short",
        "aaaaaaaaaaaaaaaa",  # too few distinct characters
        "MyPassword2026!",  # contains "password"
        "qwertyuiopas",
        "alice.smith-2026!",  # contains the email name
        "x" * 257,
    ],
)
def test_weak_passwords_rejected(password: str) -> None:
    assert password_problem(password, "alice.smith@example.com") is not None


def test_strong_password_accepted() -> None:
    assert password_problem("tram-violet-ember-42-quiet", "alice.smith@example.com") is None
