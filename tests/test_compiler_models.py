"""The compiler's model argument: which model is called, with which options, and what is recorded.

No network and no .env: load_dotenv is stubbed and the Groq client is a fake that records each call.
"""

import json

import pytest

from dishari import compiler

REPLY = {"reference_date": None, "conversions": [], "rule": {
    "field": "age", "op": "gte", "value": 18, "source": "The applicant must be at least 18 years old."}}
ROW = {"scheme_key": "demo", "doc_valid_from": "", "doc_valid_to": ""}


class FakeCompletions:
    def __init__(self):
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        message = type("Message", (), {"content": json.dumps(REPLY)})()
        usage = type("Usage", (), {"prompt_tokens": 10, "completion_tokens": 5, "prompt_tokens_details": None})()
        return type("Response", (), {"choices": [type("Choice", (), {"message": message})()], "usage": usage})()


@pytest.fixture
def completions(monkeypatch):
    fake = FakeCompletions()
    client = type("Client", (), {"chat": type("Chat", (), {"completions": fake})()})()
    monkeypatch.setattr(compiler, "load_dotenv", lambda *args, **kwargs: None)
    monkeypatch.setenv("GROQ_API_KEY", "fake-key-for-tests")
    monkeypatch.setattr(compiler, "Groq", lambda api_key: client)
    return fake


def test_default_model_is_gpt_oss_with_reasoning_effort(completions):
    parsed, usage = compiler.ask_llm("Eligibility: at least 18 years.", "Demo Scheme")
    assert parsed == REPLY and usage["calls"] == 1
    (call,) = completions.calls
    assert call["model"] == compiler.MODEL == "openai/gpt-oss-120b"
    assert call["reasoning_effort"] == compiler.REASONING_EFFORT
    assert call["temperature"] == 0 and call["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize("model", ["llama-3.3-70b-versatile", "qwen/qwen3-32b", "moonshotai/kimi-k2-instruct-0905"])
def test_non_reasoning_model_gets_no_reasoning_effort(completions, model):
    compiler.ask_llm("Eligibility: at least 18 years.", "Demo Scheme", model=model)
    (call,) = completions.calls
    assert call["model"] == model
    assert "reasoning_effort" not in call
    assert call["temperature"] == 0 and call["response_format"] == {"type": "json_object"}


def test_other_gpt_oss_model_keeps_reasoning_effort(completions):
    compiler.ask_llm("chunk", "Demo Scheme", model="openai/gpt-oss-20b")
    assert completions.calls[0]["reasoning_effort"] == compiler.REASONING_EFFORT


def test_same_prompt_for_every_model(completions):
    compiler.ask_llm("chunk", "Demo Scheme")
    compiler.ask_llm("chunk", "Demo Scheme", model="llama-3.3-70b-versatile")
    first, second = completions.calls
    assert first["messages"] == second["messages"]


def test_compiled_with_records_the_model():
    default = compiler.build_envelope(ROW, "text", REPLY)
    other = compiler.build_envelope(ROW, "text", REPLY, model="llama-3.3-70b-versatile")
    assert default["compiled_with"] == {"model": compiler.MODEL, "prompt_version": compiler.PROMPT_VERSION}
    assert other["compiled_with"] == {"model": "llama-3.3-70b-versatile", "prompt_version": compiler.PROMPT_VERSION}
    assert {k: v for k, v in default.items() if k != "compiled_with"} == {
        k: v for k, v in other.items() if k != "compiled_with"}
