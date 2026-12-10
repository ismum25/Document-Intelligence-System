from collections.abc import Callable
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.core.config import Settings, is_placeholder

GOOD_SECRET = "Zx9kQm2Lr7Vt4Np8Hs1Jd6Wc3Fb5Gy0Ae2Ku7Ro9Ti4M"  # 45 chars
PROD = {
    "env": "production",
    "public_origin": "https://invoices.example.com",
    "session_secret": GOOD_SECRET,
    "database_url": "postgresql://docintel_app:Rk4vQ9sLm2Xp7Tn@postgres:5432/docintel",
    "redis_url": "redis://docintel:Pq8wE3rT6yU1iO5@redis:6379/0",
    "log_format": None,
}

Make = Callable[..., Settings]


def test_dev_defaults(make_settings: Make) -> None:
    s = make_settings(env="development", log_format=None)
    assert s.log_format == "console"
    assert s.ocr_engine == "tesseract"
    assert s.llm_providers == ["gemini", "openrouter"]


def test_production_accepts_strong_config(make_settings: Make) -> None:
    s = make_settings(**PROD)
    assert s.log_format == "json"


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"session_secret": "short-secret"}, "SESSION_SECRET"),
        ({"session_secret": "<generate-a-random-secret-of-at-least-43-chars>"}, "SESSION_SECRET"),
        ({"public_origin": "http://invoices.example.com"}, "https"),
        ({"llm_providers": ["fake"]}, "fake"),
        ({"gemini_api_key": "change-me"}, "GEMINI_API_KEY"),
        ({"database_url": "postgresql://docintel_app:change-me@postgres/docintel"}, "DATABASE_URL"),
        ({"redis_url": "redis://redis:6379/0"}, "REDIS_URL"),
    ],
)
def test_production_refuses_weak_or_placeholder(
    make_settings: Make, override: dict[str, object], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        make_settings(**{**PROD, **override})


def test_fake_provider_allowed_outside_production(make_settings: Make) -> None:
    assert make_settings(env="development", llm_providers=["fake"]).llm_providers == ["fake"]
    assert make_settings(env="test", llm_providers=["fake"]).llm_providers == ["fake"]


@pytest.mark.parametrize("field", ["max_upload_mb", "max_files_per_batch", "max_pages"])
def test_limits_must_be_positive(make_settings: Make, field: str) -> None:
    with pytest.raises(ValidationError):
        make_settings(**{field: 0})


def test_price_table_parses_dated_entries(
    make_settings: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(
        "LLM_PRICE_TABLE",
        '[{"model":"gemini-3.8-flash","effective_from":"2027-01-01",'
        '"input_per_m":"1.50","output_per_m":"7.50"}]',
    )
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@db/x")
    monkeypatch.setenv("REDIS_URL", "redis://u:p@r:6379/0")
    monkeypatch.setenv("SESSION_SECRET", GOOD_SECRET)
    entry = Settings().llm_price_table[0]
    assert entry.effective_from.isoformat() == "2027-01-01"
    assert entry.input_per_m == Decimal("1.50")
    with pytest.raises(ValidationError):
        make_settings(llm_price_table=[{"model": "m", "effective_from": "x", "input_per_m": "1"}])


@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("https://localhost/", "https://localhost"),
        ("https://localhost:443", "https://localhost"),
        ("https://example.com:8443", "https://example.com:8443"),
    ],
)
def test_public_origin_normalized_like_browsers_send_it(
    make_settings: Make, raw: str, normalized: str
) -> None:
    s = make_settings(public_origin=raw)
    assert s.public_origin == normalized


def test_public_origin_with_path_rejected(make_settings: Make) -> None:
    with pytest.raises(ValidationError):
        make_settings(public_origin="https://example.com/app")


def test_secrets_hidden_from_repr(make_settings: Make) -> None:
    s = make_settings(gemini_api_key="AIzaSyTestKeyThatMustNotLeak0000000000")
    assert "AIzaSyTestKey" not in repr(s)
    assert "unit-test-session-secret" not in repr(s)


def test_driver_urls(make_settings: Make) -> None:
    s = make_settings(migrator_database_url="postgresql://m:pw@db:5432/docintel")
    assert s.async_database_url().startswith("postgresql+asyncpg://docintel_app:pw@")
    assert s.sync_database_url().startswith("postgresql+psycopg://docintel_app:pw@")
    assert s.sync_database_url(migrator=True).startswith("postgresql+psycopg://m:pw@")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("", True),
        ("change-me", True),
        ("CHANGE_ME", True),
        ("your-api-key", True),
        ("<paste key here>", True),
        ("Zx9kQm2LxXx4Np8Hs1Jd6Wc3Fb5Gy0Ae2Ku7Ro9Ti4M", False),  # random, happens to hold xXx
        ("sk-or-v1-placeholderish-but-real-0123456789", False),
    ],
)
def test_is_placeholder_matches_whole_values_only(value: str, expected: bool) -> None:
    assert is_placeholder(value) is expected


def test_random_secret_containing_xxx_accepted_in_production(make_settings: Make) -> None:
    make_settings(**{**PROD, "session_secret": "Zx9kQm2LxXx4Np8Hs1Jd6Wc3Fb5Gy0Ae2Ku7Ro9Ti4M"})


def test_unset_env_means_production(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:Rk4vQ9sLm2Xp7Tn@db/x")
    monkeypatch.setenv("REDIS_URL", "redis://u:Pq8wE3rT6yU1iO5@r:6379/0")
    monkeypatch.setenv("SESSION_SECRET", "weak")
    with pytest.raises(ValidationError, match="SESSION_SECRET"):
        Settings()
    monkeypatch.setenv("SESSION_SECRET", GOOD_SECRET)
    assert Settings().env == "production"


def test_test_env_defaults_to_the_fake_llm(make_settings: Make) -> None:
    assert make_settings(env="test").llm_providers == ["fake"]
    assert make_settings(env="test", llm_providers=["gemini"]).llm_providers == ["gemini"]
