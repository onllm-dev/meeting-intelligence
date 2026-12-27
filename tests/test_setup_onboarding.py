"""Setup checks, key entry and the onboarding flag.

No docker command and no provider call runs here. The checks spawn commands
through `setup_checks._run`, which these tests replace. Provider tests replace
the tiny test call in `backend.pipeline.providers`.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import FakeOllie
from backend import config, main, setup_checks


def _client(fake: FakeOllie | None = None) -> TestClient:
    return TestClient(main.create_app(adapter=fake or FakeOllie()))


def _by_id(checks: list[dict], identifier: str) -> dict:
    return next(item for item in checks if item["id"] == identifier)


def _orbstack_run(argv: list[str], timeout: float = 3.0):
    if argv[:2] == ["docker", "context"]:
        return 0, "orbstack\n", ""
    if argv[:2] == ["docker", "info"]:
        return 0, "OrbStack\n", ""
    if argv[:3] == ["docker", "image", "inspect"]:
        return 0, "", ""
    return 0, "", ""


def _docker_desktop_run(argv: list[str], timeout: float = 3.0):
    if argv[:2] == ["docker", "context"]:
        return 0, "desktop-linux\n", ""
    if argv[:2] == ["docker", "info"]:
        return 0, "Docker Desktop\n", ""
    if argv[:3] == ["docker", "image", "inspect"]:
        return 0, "", ""
    return 0, "", ""


class TestSetupChecks:
    def _prepare(self, tmp_store, tmp_path: Path) -> TestClient:
        tmp_store.update_settings(storage_path=str(tmp_path / "meetings"))
        setup_checks.clear_cache()
        setup_checks._TESTED_KEYS.clear()
        return _client()

    def test_orbstack_is_ok(self, tmp_store, tmp_path, monkeypatch):
        client = self._prepare(tmp_store, tmp_path)
        monkeypatch.setattr(setup_checks, "_run", _orbstack_run)
        response = client.get("/api/setup/checks?refresh=true")
        assert response.status_code == 200
        checks = response.json()["checks"]
        assert _by_id(checks, "container_engine")["status"] == "ok"
        assert _by_id(checks, "bot_image")["status"] == "ok"
        assert _by_id(checks, "storage")["status"] == "ok"

    def test_docker_desktop_warns_with_required_text(self, tmp_store, tmp_path, monkeypatch):
        client = self._prepare(tmp_store, tmp_path)
        monkeypatch.setattr(setup_checks, "_run", _docker_desktop_run)
        checks = client.get("/api/setup/checks?refresh=true").json()["checks"]
        engine = _by_id(checks, "container_engine")
        assert engine["status"] == "warn"
        assert engine["detail"] == (
            "Meeting Intelligence is built for OrbStack. Docker Desktop's idle "
            "CPU and memory use is much higher.")
        assert engine["fix"] == "brew install orbstack, then quit Docker Desktop"

    def test_no_engine_fails_and_blocks_the_image(self, tmp_store, tmp_path, monkeypatch):
        client = self._prepare(tmp_store, tmp_path)
        real_which = setup_checks.shutil.which

        def no_docker(name: str):
            if name == "docker":
                return None
            return real_which(name)

        monkeypatch.setattr(setup_checks.shutil, "which", no_docker)
        checks = client.get("/api/setup/checks?refresh=true").json()["checks"]
        assert _by_id(checks, "container_engine")["status"] == "fail"
        assert _by_id(checks, "bot_image")["status"] == "fail"
        assert "OrbStack" in _by_id(checks, "container_engine")["fix"]

    def test_checks_are_cached_until_refreshed(self, tmp_store, tmp_path, monkeypatch):
        client = self._prepare(tmp_store, tmp_path)
        calls = {"context": 0}

        def counting(argv, timeout=3.0):
            if argv[:2] == ["docker", "context"]:
                calls["context"] += 1
            return _orbstack_run(argv, timeout)

        monkeypatch.setattr(setup_checks, "_run", counting)
        client.get("/api/setup/checks")
        client.get("/api/setup/checks")
        assert calls["context"] == 1
        client.get("/api/setup/checks?refresh=true")
        assert calls["context"] == 2

    def test_key_states_never_return_values(self, tmp_store, tmp_path, monkeypatch):
        client = self._prepare(tmp_store, tmp_path)
        monkeypatch.setattr(setup_checks, "_run", _orbstack_run)
        monkeypatch.delenv(config.MINIMAX_KEY_ENV, raising=False)
        monkeypatch.delenv(config.DEEPSEEK_KEY_ENV, raising=False)
        monkeypatch.setenv("OLLIE_VISION_PROVIDER", "minimax")
        monkeypatch.setenv("OLLIE_NOTES_PROVIDER", "deepseek")
        checks = client.get("/api/setup/checks?refresh=true").json()["checks"]
        assert _by_id(checks, "minimax_key")["status"] == "fail"
        assert _by_id(checks, "deepseek_key")["status"] == "fail"

        monkeypatch.setenv(config.MINIMAX_KEY_ENV, "real-secret-value")
        setup_checks.clear_cache()
        checks = client.get("/api/setup/checks?refresh=true")
        assert "real-secret-value" not in checks.text
        assert _by_id(checks.json()["checks"], "minimax_key")["status"] == "warn"

        setup_checks.mark_key_tested("minimax")
        setup_checks.clear_cache()
        checks = client.get("/api/setup/checks?refresh=true")
        assert _by_id(checks.json()["checks"], "minimax_key")["status"] == "ok"
        assert "real-secret-value" not in checks.text

    def test_local_provider_makes_a_missing_key_ok(self, tmp_store, tmp_path, monkeypatch):
        client = self._prepare(tmp_store, tmp_path)
        monkeypatch.setattr(setup_checks, "_run", _orbstack_run)
        monkeypatch.delenv(config.MINIMAX_KEY_ENV, raising=False)
        monkeypatch.delenv(config.DEEPSEEK_KEY_ENV, raising=False)
        monkeypatch.setenv("OLLIE_VISION_PROVIDER", "local")
        monkeypatch.setenv("OLLIE_NOTES_PROVIDER", "local")
        checks = client.get("/api/setup/checks?refresh=true").json()["checks"]
        assert _by_id(checks, "minimax_key")["status"] == "ok"
        assert _by_id(checks, "deepseek_key")["status"] == "ok"

    def test_deepseek_vision_needs_no_minimax_key(self, tmp_store, tmp_path, monkeypatch):
        client = self._prepare(tmp_store, tmp_path)
        monkeypatch.setattr(setup_checks, "_run", _orbstack_run)
        monkeypatch.delenv(config.MINIMAX_KEY_ENV, raising=False)
        monkeypatch.delenv(config.DEEPSEEK_KEY_ENV, raising=False)
        monkeypatch.setenv("OLLIE_VISION_PROVIDER", "deepseek")
        monkeypatch.setenv("OLLIE_NOTES_PROVIDER", "deepseek")
        checks = client.get("/api/setup/checks?refresh=true").json()["checks"]
        assert _by_id(checks, "minimax_key")["status"] == "ok"
        assert _by_id(checks, "deepseek_key")["status"] == "fail"


class TestSetupKeys:
    def test_writes_only_the_given_lines_and_never_echoes(
            self, tmp_store, tmp_path, monkeypatch):
        env_file = tmp_path / ".env"
        env_file.write_text(
            "# keep this comment\n"
            "OLLIE_VISION_PROVIDER=minimax\n"
            "OLLIE_MINIMAX_API_KEY=replace-with-minimax-auth-token\n"
            "OTHER_SETTING=keep-me\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(config, "ENV_FILE", env_file)
        monkeypatch.setenv(config.MINIMAX_KEY_ENV, "old")
        monkeypatch.setenv(config.DEEPSEEK_KEY_ENV, "old")
        client = _client()

        response = client.post("/api/setup/keys", json={
            "minimax": "sk-minimax-secret",
            "deepseek": "sk-deepseek-secret",
        })
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert "sk-minimax-secret" not in response.text
        assert "sk-deepseek-secret" not in response.text

        text = env_file.read_text(encoding="utf-8")
        assert "# keep this comment" in text
        assert "OLLIE_VISION_PROVIDER=minimax" in text
        assert "OTHER_SETTING=keep-me" in text
        assert "OLLIE_MINIMAX_API_KEY=sk-minimax-secret" in text
        assert "OLLIE_DEEPSEEK_API_KEY=sk-deepseek-secret" in text
        assert "replace-with-minimax-auth-token" not in text
        import os
        assert os.environ[config.MINIMAX_KEY_ENV] == "sk-minimax-secret"

    def test_rejects_non_loopback_clients(self, tmp_store, tmp_path, monkeypatch):
        env_file = tmp_path / ".env"
        env_file.write_text("OTHER=1\n", encoding="utf-8")
        monkeypatch.setattr(config, "ENV_FILE", env_file)
        app = main.create_app(adapter=FakeOllie())

        async def call():
            transport = httpx.ASGITransport(app=app, client=("10.1.2.3", 5000))
            async with httpx.AsyncClient(
                    transport=transport, base_url="http://testserver") as client:
                return await client.post("/api/setup/keys", json={"minimax": "nope"})

        import asyncio
        response = asyncio.run(call())
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "loopback_only"
        assert "nope" not in env_file.read_text(encoding="utf-8")

    def test_empty_key_is_rejected(self, tmp_store, tmp_path, monkeypatch):
        monkeypatch.setattr(config, "ENV_FILE", tmp_path / ".env")
        response = _client().post("/api/setup/keys", json={"minimax": "   "})
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "empty_key"

    def test_provider_test_redacts_the_key(self, tmp_store, monkeypatch):
        monkeypatch.setenv(config.DEEPSEEK_KEY_ENV, "sk-very-secret")
        monkeypatch.setattr(
            main.provider_clients, "deepseek_chat",
            lambda *args, **kwargs: {"error": "HTTP 401: sk-very-secret rejected"})
        response = _client().post("/api/setup/test/deepseek")
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is False
        assert "sk-very-secret" not in response.text
        assert "[redacted]" in body["error"]

    def test_provider_test_marks_the_key_tested(self, tmp_store, monkeypatch):
        monkeypatch.setenv(config.DEEPSEEK_KEY_ENV, "sk-good")
        monkeypatch.setattr(
            main.provider_clients, "deepseek_chat",
            lambda *args, **kwargs: {"error": None, "raw_model": "deepseek-v4.1-flash"})
        setup_checks._TESTED_KEYS.clear()
        response = _client().post("/api/setup/test/deepseek")
        assert response.json()["ok"] is True
        assert "sk-good" not in response.text
        assert "deepseek" in setup_checks._TESTED_KEYS


class TestSettingsModels:
    def test_reports_the_models_the_pipeline_uses(self, tmp_store, monkeypatch):
        # Older databases still hold the placeholder that caused "unset-m3.5".
        tmp_store.update_settings(vision_model="unset-m3.5", notes_model="unset-m3.5")
        monkeypatch.setenv("OLLIE_VISION_PROVIDER", "minimax")
        monkeypatch.setenv("OLLIE_NOTES_PROVIDER", "deepseek")
        response = _client().get("/api/settings")
        assert response.status_code == 200
        assert "unset" not in response.text.lower()
        body = response.json()
        models = body["models"]
        assert models["transcription"]["display"] == "Qwen3-ASR"
        assert models["transcription"]["location"] == "local"
        assert models["vision"]["provider"] == "minimax"
        assert models["vision"]["model"] == config.VISION_MINIMAX_MODEL
        assert models["vision"]["display"] == "MiniMax-M3"
        assert models["notes"]["provider"] == "deepseek"
        assert models["notes"]["model"] == config.NOTES_MODEL
        assert models["notes"]["display"] == "DeepSeek V4.1 Flash"
        assert models["notes"]["vendor"] == "OpenCode Go"
        assert body["vision_model"] == f"minimax:{config.VISION_MINIMAX_MODEL}"
        assert body["notes_model"] == f"deepseek:{config.NOTES_MODEL}"

    def test_deepseek_is_the_default_for_notes_and_screens(self, tmp_store, monkeypatch):
        monkeypatch.delenv("OLLIE_VISION_PROVIDER", raising=False)
        monkeypatch.delenv("OLLIE_NOTES_PROVIDER", raising=False)
        monkeypatch.setattr(config, "VISION_MODEL", "deepseek-v4.1-flash")
        monkeypatch.setattr(config, "NOTES_MODEL", "deepseek-v4.1-flash")
        body = _client().get("/api/settings").json()
        models = body["models"]
        assert models["vision"]["provider"] == "deepseek"
        assert models["vision"]["model"] == "deepseek-v4.1-flash"
        assert models["vision"]["display"] == "DeepSeek V4.1 Flash"
        assert models["vision"]["vendor"] == "OpenCode Go"
        assert models["notes"]["provider"] == "deepseek"
        assert models["notes"]["display"] == "DeepSeek V4.1 Flash"
        assert models["notes"]["vendor"] == "OpenCode Go"
        assert body["vision_model"] == "deepseek:deepseek-v4.1-flash"
        assert body["notes_model"] == "deepseek:deepseek-v4.1-flash"

    def test_local_providers_use_local_model_names(self, tmp_store, monkeypatch):
        monkeypatch.setenv("OLLIE_VISION_PROVIDER", "local")
        monkeypatch.setenv("OLLIE_NOTES_PROVIDER", "local")
        models = _client().get("/api/settings").json()["models"]
        assert models["vision"]["local"] is True
        assert models["vision"]["model"] == config.VISION_LOCAL_MODEL
        assert models["vision"]["display"] == "Qwen3-VL-4B"
        assert "vendor" not in models["vision"]
        assert models["notes"]["local"] is True
        assert models["notes"]["model"] == config.NOTES_LOCAL_MODEL
        assert models["notes"]["display"] == "Qwen3.5-4B"


class TestOnboarding:
    def test_onboarded_defaults_to_zero_and_sets_once(self, tmp_store):
        client = _client()
        assert client.get("/api/settings").json()["onboarded"] == 0
        response = client.post("/api/settings", json={"onboarded": 1})
        assert response.status_code == 200
        assert response.json()["onboarded"] == 1
        assert client.get("/api/settings").json()["onboarded"] == 1


if __name__ == "__main__":
    pytest.main([__file__])
