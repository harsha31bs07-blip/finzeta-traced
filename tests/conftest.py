"""Keep the tests off the developer's real accounts: no test may reach Gemini, its quota file or Sentry."""

import pytest


@pytest.fixture(autouse=True)
def no_real_keys(monkeypatch):
    for name in ("SENTRY_DSN", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
