import asyncio
import os
from types import SimpleNamespace

import pytest

from micro_agent.core.config import AppConfig


@pytest.fixture
def profile_file(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith("LLM_") or name == "RAG_ENABLED":
            monkeypatch.delenv(name)
    path = tmp_path / "profiles.toml"
    path.write_text(
        '[llm.default]\nmodel="original/default"\n'
        '[llm.reasoning]\nmodel="original/reasoning"\n'
        'base_url="https://original.example/v1"\nmax_tokens=16384\n',
        encoding="utf-8",
    )
    return path


def test_reasoning_provider_override_preserves_task_parameters(profile_file, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "replacement/chat")
    monkeypatch.setenv("LLM_API_KEY", "test-default-key")
    monkeypatch.setenv("LLM_BASE_URL", "https://replacement.example/v1")
    monkeypatch.setenv("LLM_REASONING_MODEL", "replacement/chat")
    monkeypatch.setenv("LLM_REASONING_BASE_URL", "https://replacement.example/v1")
    cfg = AppConfig.load(profile_file)
    reasoning = cfg.get_llm("reasoning")
    assert reasoning.model == cfg.llm.model
    assert reasoning.base_url == cfg.llm.base_url
    assert reasoning.api_key == "test-default-key"
    assert reasoning.max_tokens == 16384


def test_unconfigured_named_profile_keeps_its_provider(profile_file, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "replacement/chat")
    monkeypatch.setenv("LLM_API_KEY", "test-default-key")
    monkeypatch.setenv("LLM_REASONING_API_KEY", "test-separate-key")
    cfg = AppConfig.load(profile_file)
    assert cfg.get_llm("reasoning").model == "original/reasoning"
    assert cfg.get_llm("reasoning").base_url == "https://original.example/v1"
    assert cfg.get_llm("reasoning").api_key == "test-separate-key"
    assert cfg.rag.enabled is True


def test_disable_embedding_and_reject_invalid_flag(profile_file, monkeypatch):
    monkeypatch.setenv("RAG_ENABLED", "false")
    assert AppConfig.load(profile_file).rag.enabled is False
    monkeypatch.setenv("RAG_ENABLED", "invalid")
    with pytest.raises(ValueError, match="RAG_ENABLED"):
        AppConfig.load(profile_file)


def test_disabled_retrieval_skips_even_existing_cached_retrievers(monkeypatch):
    from api.routes import agent

    monkeypatch.setattr(agent, "config", SimpleNamespace(rag=SimpleNamespace(enabled=False)))
    monkeypatch.setattr(agent, "_aml_retrievers", {"clinical": object()})
    monkeypatch.setattr(agent, "_packaging_retriever", object())
    assert asyncio.run(agent._get_aml_retriever("clinical")) is None
    assert asyncio.run(agent._get_packaging_retriever()) is None
