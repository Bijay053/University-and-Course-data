from __future__ import annotations

import pytest

from app.main import app
from app.services.scraper.config.context import current_uni_config


@pytest.fixture
def require_real_redis():
    """Fail clearly when an integration test's local Redis is unavailable."""
    import redis

    client = redis.from_url(
        "redis://127.0.0.1:6379",
        socket_connect_timeout=1,
        socket_timeout=1,
    )
    try:
        client.ping()
    except redis.RedisError as exc:
        pytest.fail(
            "Redis integration-test dependency is unavailable at "
            f"127.0.0.1:6379 ({exc}). Start Redis before running this test."
        )
    finally:
        client.close()


@pytest.fixture
def fastapi_app():
    return app


@pytest.fixture(autouse=True)
def _generous_pdf_parse_budget(monkeypatch):
    """Real-parser tests check parsed text, not the 4 s production budget.

    Under a loaded parallel suite the isolated parser can exceed 4 s, which is
    now (correctly) reported as an unchecked source and fails unrelated
    assertions. Tests of the budget itself set their own short value.
    """
    from app.services import scrape_assistant_tools
    monkeypatch.setattr(scrape_assistant_tools, "PDF_PARSE_SECONDS", 60)


@pytest.fixture(autouse=True)
def _isolate_uni_config():
    """Prevent one scraper test's ContextVar config leaking into the next."""
    current_uni_config.set(None)
    yield
    current_uni_config.set(None)
