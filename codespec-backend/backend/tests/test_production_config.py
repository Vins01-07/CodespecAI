"""Unit tests for Stage 1 production configuration validation and Celery URL derivation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.workers.celery_app import derive_celery_result_backend


def _prod_kwargs(**overrides):
    base = {
        "_env_file": None,
        "DEBUG": False,
        "NEO4J_PASSWORD": "strong-unique-test-value-987654",
        "QDRANT_URL": "http://localhost:6333",
        "EMBEDDING_PROVIDER": "dual",
    }
    base.update(overrides)
    return base


def test_debug_defaults_to_false_with_explicit_cors_origins(monkeypatch):
    monkeypatch.delenv("DEBUG", raising=False)
    cfg = Settings(_env_file=None, NEO4J_PASSWORD="strong-unique-test-value-987654")
    assert cfg.DEBUG is False
    assert cfg.CORS_ALLOWED_ORIGINS == ["http://localhost:5173"]
    assert "*" not in cfg.CORS_ALLOWED_ORIGINS


def test_explicit_local_debug_configuration_works():
    cfg = Settings(_env_file=None, DEBUG=True, NEO4J_PASSWORD="password123")
    assert cfg.DEBUG is True
    assert cfg.QDRANT_API_KEY is None


def test_cors_origins_accepts_csv_and_json_list():
    cfg_csv = Settings(
        **_prod_kwargs(CORS_ALLOWED_ORIGINS="https://app.example.com, https://admin.example.com")
    )
    assert cfg_csv.CORS_ALLOWED_ORIGINS == [
        "https://app.example.com",
        "https://admin.example.com",
    ]

    cfg_json = Settings(
        **_prod_kwargs(CORS_ALLOWED_ORIGINS='["https://one.example.com","https://two.example.com"]')
    )
    assert cfg_json.CORS_ALLOWED_ORIGINS == [
        "https://one.example.com",
        "https://two.example.com",
    ]


def test_wildcard_cors_with_credentials_is_rejected():
    with pytest.raises(ValidationError, match="CORS_ALLOWED_ORIGINS"):
        Settings(
            **_prod_kwargs(
                CORS_ALLOWED_ORIGINS=["https://app.example.com", "*"],
                CORS_ALLOW_CREDENTIALS=True,
            )
        )

    # Allowed only when credentials are explicitly disabled
    cfg = Settings(
        **_prod_kwargs(
            CORS_ALLOWED_ORIGINS=["*"],
            CORS_ALLOW_CREDENTIALS=False,
        )
    )
    assert cfg.CORS_ALLOWED_ORIGINS == ["*"]


@pytest.mark.parametrize("bad_password", ["", "   ", "password", "password123", "changeme", "neo4j"])
def test_production_rejects_empty_or_placeholder_neo4j_password(bad_password: str):
    with pytest.raises(ValidationError, match="NEO4J_PASSWORD") as exc_info:
        Settings(**_prod_kwargs(NEO4J_PASSWORD=bad_password))
    # Validation errors must not echo the rejected password value
    if bad_password.strip():
        assert bad_password not in str(exc_info.value)


def test_local_and_docker_qdrant_do_not_require_api_key():
    for url in ("http://localhost:6333", "http://127.0.0.1:6333", "http://qdrant:6333"):
        cfg = Settings(**_prod_kwargs(QDRANT_URL=url, QDRANT_API_KEY=None))
        assert cfg.QDRANT_API_KEY is None


def test_remote_or_authenticated_qdrant_requires_api_key():
    with pytest.raises(ValidationError, match="QDRANT_API_KEY"):
        Settings(
            **_prod_kwargs(
                QDRANT_URL="https://cluster.cloud.qdrant.io:6333",
                QDRANT_API_KEY=None,
            )
        )

    with pytest.raises(ValidationError, match="QDRANT_API_KEY"):
        Settings(
            **_prod_kwargs(
                QDRANT_URL="http://qdrant:6333",
                QDRANT_REQUIRE_API_KEY=True,
                QDRANT_API_KEY="",
            )
        )

    cfg = Settings(
        **_prod_kwargs(
            QDRANT_URL="https://cluster.cloud.qdrant.io:6333",
            QDRANT_API_KEY="test-key-placeholder",
        )
    )
    assert cfg.QDRANT_API_KEY == "test-key-placeholder"


def test_derive_celery_result_backend_preserves_components_and_handles_edge_cases():
    # Standard /0 DB
    assert (
        derive_celery_result_backend("redis://redis:6379/0")
        == "redis://redis:6379/1"
    )
    # No DB suffix
    assert (
        derive_celery_result_backend("redis://redis:6379")
        == "redis://redis:6379/1"
    )
    # Nonzero DB number shifts to separate DB
    assert (
        derive_celery_result_backend("redis://redis:6379/2")
        == "redis://redis:6379/3"
    )
    # Password containing '/0', query params, and fragment are preserved untouched
    url_with_secret = "rediss://user:pass%2F0word@redis.internal:6380/0?ssl_cert_reqs=required#frag"
    assert (
        derive_celery_result_backend(url_with_secret)
        == "rediss://user:pass%2F0word@redis.internal:6380/1?ssl_cert_reqs=required#frag"
    )
    # Explicit override wins
    assert (
        derive_celery_result_backend("redis://redis:6379/0", "redis://other:6380/5")
        == "redis://other:6380/5"
    )


def test_invalid_embedding_provider_rejected():
    with pytest.raises(ValidationError, match="EMBEDDING_PROVIDER"):
        Settings(**_prod_kwargs(EMBEDDING_PROVIDER="unknown_mode"))


def test_tei_provider_requires_endpoint():
    with pytest.raises(ValidationError, match="TEI_ENDPOINT"):
        Settings(**_prod_kwargs(EMBEDDING_PROVIDER="tei", TEI_ENDPOINT=None))

    cfg = Settings(
        **_prod_kwargs(EMBEDDING_PROVIDER="tei", TEI_ENDPOINT="http://tei:80")
    )
    assert cfg.TEI_ENDPOINT == "http://tei:80"
