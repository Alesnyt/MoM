import asyncio

import pytest
from fastapi.testclient import TestClient

from backend import config, context_budget, main


@pytest.fixture
def profile(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr(config, "OPENAI_BASE_URL", "https://provider.example/v1")
    monkeypatch.setattr(config, "OPENAI_MODEL", "model-a")
    monkeypatch.setattr(config, "PROTOCOL_MODEL_LIMITS", "")
    monkeypatch.setenv("PROTOCOL_MODEL_LIMITS", "")
    monkeypatch.setattr(config, "PROTOCOL_CONTEXT_TOKENS", 98304)
    monkeypatch.setattr(config, "PROTOCOL_OUTPUT_TOKENS", 8192)
    monkeypatch.setattr(config, "PROTOCOL_TOKENIZER_PATH", "")
    return config.get_protocol_limits().profile_id


def test_defaults_and_per_model_endpoint_persistence(profile, monkeypatch):
    assert context_budget.output_tokens() == 8192
    config.save_protocol_limits(profile, 196608, 32768)
    assert config.get_protocol_limits().context_tokens == 196608
    assert context_budget.output_tokens() == 32768
    from dotenv import dotenv_values
    assert dotenv_values(config.ENV_PATH)["PROTOCOL_MODEL_LIMITS"] == config.PROTOCOL_MODEL_LIMITS
    monkeypatch.setattr(config, "OPENAI_MODEL", "model-b")
    assert config.get_protocol_limits().context_tokens == 98304
    with pytest.raises(ValueError, match="изменились"):
        config.save_protocol_limits(profile, 98304, None)
    monkeypatch.setattr(config, "OPENAI_MODEL", "model-a")
    monkeypatch.setattr(config, "OPENAI_BASE_URL", "https://another.example/v1")
    assert context_budget.output_tokens() == 8192
    monkeypatch.setattr(config, "OPENAI_BASE_URL", "https://provider.example/v1")
    assert context_budget.output_tokens() == 32768
    config.save_protocol_limits(profile, None, None)
    assert context_budget.output_tokens() == 8192
    assert config.get_protocol_limits().context_override is None


def test_explicit_output_independent_but_must_leave_input(profile):
    config.save_protocol_limits(profile, 32768, 16384)
    assert context_budget.output_tokens() == 16384
    with pytest.raises(ValueError, match="1024"):
        config.save_protocol_limits(profile, 4096, 4096)
    assert context_budget.output_tokens() == 16384


def test_settings_snapshot_is_immutable_for_active_job(profile, monkeypatch):
    async def check():
        with config.model_settings_scope():
            old = config.get_protocol_limits()
            # A settings request is outside the worker's ContextVar scope.
            token = config._model_settings.set(None)
            try:
                config.save_protocol_limits(profile, 131072, 16384)
            finally:
                config._model_settings.reset(token)
            assert config.get_protocol_limits() == old
            assert context_budget.output_tokens() == 8192
        assert config.get_protocol_limits().context_tokens == 131072
    asyncio.run(check())


def test_admin_limits_api_validation_and_stale_profile(profile, monkeypatch):
    monkeypatch.setitem(main.app.dependency_overrides, main.require_admin, lambda: {"username": "admin"})
    monkeypatch.setattr(main.store, "record_audit", lambda *args: None)
    monkeypatch.setattr(main, "_health", lambda **_: {"protocol_limits": config.protocol_limits_snapshot()})
    # Avoid real startup/worker/LLM activity: ASGI requests alone suffice.
    client = TestClient(main.app)
    try:
        url = "/api/settings/protocol-limits"
        valid = {"profile_id": profile, "context_tokens": 131072, "output_tokens": 16384}
        response = client.post(url, json=valid)
        assert response.status_code == 200
        assert response.json()["protocol_limits"]["output_tokens"] == 16384
        assert client.post(url, json={**valid, "context_tokens": True}).status_code == 422
        assert client.post(url, json={**valid, "context_tokens": 4096}).status_code == 400
        assert client.post(url, json={**valid, "profile_id": "0" * 64}).status_code == 400
        assert client.post(url, json={"profile_id": profile}).status_code == 200
        assert config.get_protocol_limits().context_override is None
    finally:
        client.close()
