"""Phase 3: production config, log redaction, health endpoint, deploy files."""

import logging
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from open_llm_vtuber.monetization.log_redaction import (
    TokenRedactingFilter,
    install_log_redaction,
    redact,
)

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("/client-ws?token=abc.def.ghi", "/client-ws?token=REDACTED"),
        ("/client-ws?x=1&token=abc&y=2", "/client-ws?x=1&token=REDACTED&y=2"),
        ('"GET /p?TOKEN=abc HTTP/1.1"', '"GET /p?TOKEN=REDACTED HTTP/1.1"'),
        ("/client-ws?mytoken=abc", "/client-ws?mytoken=abc"),  # not the token param
        ("no query here", "no query here"),
    ],
)
def test_redact(raw, expected):
    assert redact(raw) == expected


def test_filter_keeps_uvicorn_access_args_shape():
    # uvicorn's AccessFormatter unpacks exactly these five args.
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("1.2.3.4:5", "GET", "/client-ws?token=secret123", "1.1", 101),
        None,
    )
    assert TokenRedactingFilter().filter(record)
    assert len(record.args) == 5
    assert record.args[2] == "/client-ws?token=REDACTED"
    assert "secret123" not in record.getMessage()


def test_install_is_idempotent():
    install_log_redaction()
    install_log_redaction()
    for name in ("uvicorn.access", "uvicorn.error"):
        filters = logging.getLogger(name).filters
        assert sum(isinstance(f, TokenRedactingFilter) for f in filters) == 1


@pytest.fixture
def prod_env(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
    monkeypatch.setenv("AZURE_TTS_KEY", "azure-test")
    monkeypatch.setenv("AZURE_TTS_REGION", "eastus")


def test_production_config_reads_secrets_from_env(prod_env):
    from open_llm_vtuber.config_manager import read_yaml, validate_config

    raw_text = (DEPLOY / "conf.production.yaml").read_text()
    assert "sk-ant-" not in raw_text  # placeholders only
    config = validate_config(read_yaml(str(DEPLOY / "conf.production.yaml")))
    assert config.system_config.host == "0.0.0.0"
    assert config.system_config.modes_config.enabled
    agent = config.character_config.agent_config
    assert agent.agent_settings.basic_memory_agent.llm_provider == "claude_llm"
    assert agent.llm_configs.claude_llm.llm_api_key == "sk-ant-test"
    tts = config.character_config.tts_config
    assert tts.tts_model == "azure_tts"
    assert tts.azure_tts.api_key == "azure-test"


def test_healthz(prod_env, tmp_path, monkeypatch):
    from open_llm_vtuber.config_manager import read_yaml, validate_config
    from open_llm_vtuber.server import WebSocketServer

    monkeypatch.chdir(ROOT)
    (ROOT / "frontend").mkdir(exist_ok=True)  # submodule may be empty in CI
    config = validate_config(read_yaml(str(DEPLOY / "conf.production.yaml")))
    server = WebSocketServer(config=config)
    res = TestClient(server.app).get("/healthz")
    assert res.status_code == 200 and res.json() == {"status": "ok"}


def test_dockerignore_keeps_secrets_and_data_out_of_image():
    lines = (ROOT / ".dockerignore").read_text().splitlines()
    for entry in (".env", ".env.*", "!.env.example", "data/", "deploy/conf/"):
        assert entry in lines


def test_compose_isolates_app_and_secrets():
    compose = yaml.safe_load((DEPLOY / "compose.yaml").read_text())
    app, caddy = compose["services"]["app"], compose["services"]["caddy"]
    assert "ports" not in app  # only reachable through Caddy
    assert app["environment"]["TRUST_PROXY_HEADERS"] == "true"
    assert "env_file" not in caddy  # Caddy never sees the app's secrets
    assert set(caddy["environment"]) == {"DOMAIN", "ACME_EMAIL"}
    assert "/healthz" in " ".join(app["healthcheck"]["test"])


def test_caddyfile_strips_token_and_allows_media():
    caddyfile = (DEPLOY / "Caddyfile").read_text()
    assert "delete token" in caddyfile
    assert "microphone=(self)" in caddyfile and "camera=(self)" in caddyfile
    assert "reverse_proxy app:12393" in caddyfile


def test_env_example_lists_production_variables():
    text = (ROOT / ".env.example").read_text()
    for var in ("DOMAIN", "ACME_EMAIL", "ANTHROPIC_API_KEY", "AZURE_TTS_KEY"):
        assert f"\n{var}=" in text
