import asyncio
import json
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.ai import (
    AIAnalyzer,
    AIProviderError,
    AIResponseError,
    AnthropicProvider,
    GroqProvider,
    OpenAIProvider,
    build_analyzer,
)
from app.ai.analyzer import extract_json, ground, validate_response
from app.core.config import Settings
from app.matching.engine import JobInput, score_job

from .conftest import make_settings

SECRET = "sk-test-SECRET-1234567890"
GOOD: dict[str, Any] = {
    "required_skills": ["Java", "Spring Boot"], "preferred_skills": ["Kafka"],
    "years_experience_required": 3, "role_fit": {"score": 85, "rationale": "backend fit"},
    "summary": "Solid backend match.", "strengths": ["Strong Java background"], "concerns": ["No Docker"],
    "confidence": 0.8,
}
JOB = JobInput(title="Backend Engineer", company="Acme", location="Worldwide", source="remotive",
               description="Requirements:\n- Java and Spring Boot\nNice to have:\n- Kafka")


def provider(cls, handler, **kw):  # type: ignore[no-untyped-def]
    async def nosleep(_: float) -> None: ...

    return cls(model="some-model", api_key=SecretStr(SECRET), transport=httpx.MockTransport(handler),
               sleep=nosleep, **kw)


# ---- providers: request shape and response extraction ----------------------------------------------
def test_anthropic_request_and_parsing() -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.update(url=str(req.url), headers=dict(req.headers), body=json.loads(req.content))
        return httpx.Response(200, json={"content": [{"type": "text", "text": '{"ok": 1}'}]})

    text = asyncio.run(provider(AnthropicProvider, handler).complete("SYS", "USER"))
    assert text == '{"ok": 1}'
    assert seen["url"] == "https://api.anthropic.com/v1/messages"
    assert seen["headers"]["x-api-key"] == SECRET and seen["headers"]["anthropic-version"]
    assert seen["body"]["model"] == "some-model" and seen["body"]["system"] == "SYS"
    assert seen["body"]["messages"] == [{"role": "user", "content": "USER"}]


@pytest.mark.parametrize(("cls", "url"), [
    (OpenAIProvider, "https://api.openai.com/v1/chat/completions"),
    (GroqProvider, "https://api.groq.com/openai/v1/chat/completions"),
])
def test_openai_compatible_request_and_parsing(cls: type, url: str) -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.update(url=str(req.url), auth=req.headers["authorization"], body=json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"ok": 2}'}}]})

    assert asyncio.run(provider(cls, handler).complete("SYS", "USER")) == '{"ok": 2}'
    assert seen["url"] == url and seen["auth"] == f"Bearer {SECRET}"
    assert [m["role"] for m in seen["body"]["messages"]] == ["system", "user"]
    assert seen["body"]["response_format"] == {"type": "json_object"}


def test_custom_endpoint_override() -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    asyncio.run(provider(OpenAIProvider, handler, base_url="https://gateway.example/v1/chat").complete("s", "u"))
    assert seen == ["https://gateway.example/v1/chat"]


def test_provider_errors_are_bounded_and_never_leak_secrets() -> None:
    calls: list[int] = []

    def server_error(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503, text=f"oops {SECRET}")

    with pytest.raises(AIProviderError) as exc:
        asyncio.run(provider(OpenAIProvider, server_error, max_retries=2).complete("s", "u"))
    assert len(calls) == 3 and SECRET not in str(exc.value) and "HTTP 503" in str(exc.value)

    def unauthorized(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(401, json={"error": SECRET})

    calls.clear()
    with pytest.raises(AIProviderError, match="HTTP 401") as exc2:
        asyncio.run(provider(AnthropicProvider, unauthorized).complete("s", "u"))
    assert len(calls) == 1 and SECRET not in str(exc2.value)  # auth errors are not retried


def test_timeout_and_network_errors() -> None:
    def timeout(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    with pytest.raises(AIProviderError, match="timed out"):
        asyncio.run(provider(GroqProvider, timeout, max_retries=1).complete("s", "u"))

    def down(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(AIProviderError, match="network error"):
        asyncio.run(provider(GroqProvider, down, max_retries=0).complete("s", "u"))


def test_retry_then_success() -> None:
    codes = [429, 200]

    def handler(req: httpx.Request) -> httpx.Response:
        code = codes.pop(0)
        return httpx.Response(code, json={"choices": [{"message": {"content": "{}"}}]})

    assert asyncio.run(provider(OpenAIProvider, handler, max_retries=1).complete("s", "u")) == "{}"


@pytest.mark.parametrize("payload", [{"choices": []}, {"nope": 1}, {"choices": [{"message": {"content": None}}]}])
def test_unexpected_payload_shape(payload: Any) -> None:
    with pytest.raises(AIResponseError):
        asyncio.run(provider(OpenAIProvider, lambda r: httpx.Response(200, json=payload)).complete("s", "u"))


def test_provider_repr_hides_key() -> None:
    p = provider(OpenAIProvider, lambda r: httpx.Response(200))
    assert SECRET not in repr(p) and SECRET not in str(p.__dict__.get("_api_key"))


# ---- response validation ---------------------------------------------------------------------------
def test_valid_response_and_fenced_json() -> None:
    assert validate_response(json.dumps(GOOD)).role_fit.score == 85
    fenced = "Here you go:\n```json\n" + json.dumps(GOOD) + "\n```"
    assert validate_response(fenced).confidence == 0.8
    assert extract_json('prefix {"a": 1} suffix') == {"a": 1}


@pytest.mark.parametrize(
    "text",
    ["", "no json here", "{broken", "[1, 2]", json.dumps({**GOOD, "role_fit": {"score": 150, "rationale": ""}}),
     json.dumps({**GOOD, "confidence": 1.7}), json.dumps({**GOOD, "confidence": "high"}),
     json.dumps({k: v for k, v in GOOD.items() if k != "role_fit"}),
     json.dumps({**GOOD, "required_skills": "java"})],
)
def test_invalid_responses_are_rejected(text: str) -> None:
    with pytest.raises(AIResponseError):
        validate_response(text)


def test_extra_fields_are_ignored() -> None:
    assert validate_response(json.dumps({**GOOD, "score": 100, "hack": "x"})).confidence == 0.8


# ---- grounding: the AI cannot invent ------------------------------------------------------------------
def test_ungrounded_skills_and_false_strengths_are_dropped(profile) -> None:  # type: ignore[no-untyped-def]
    analysis = validate_response(json.dumps({
        **GOOD,
        "required_skills": ["Java", "Haskell", "Kubernetes"],  # only Java is in the posting
        "preferred_skills": ["Kafka", "Java"],
        "strengths": ["Strong Java background", "Deep Kubernetes expertise", "Great communicator"],
    }))
    g = ground(analysis, JOB, profile)
    assert g.required_skills == ["java"] and g.preferred_skills == ["kafka"]
    # "Kubernetes expertise" is not in the profile: rejected; skill-free statements are kept
    assert g.strengths == ["Strong Java background", "Great communicator"]
    assert g.dropped == 3  # haskell, kubernetes (skills) + 1 false strength


def test_ai_cannot_add_matching_skills_to_the_candidate(profile) -> None:  # type: ignore[no-untyped-def]
    analysis = validate_response(json.dumps({**GOOD, "required_skills": ["Kubernetes"], "strengths": []}))
    job = JobInput(title="Platform Engineer", description="Requirements:\n- Kubernetes experience")
    result = score_job(job, profile, ai=ground(analysis, job, profile))
    assert "kubernetes" in result.missing_skills and "kubernetes" not in result.matching_skills


def test_ai_extracted_requirements_extend_the_posting_analysis(profile) -> None:  # type: ignore[no-untyped-def]
    analysis = validate_response(json.dumps({**GOOD, "required_skills": ["Appian"], "preferred_skills": []}))
    job = JobInput(title="Engineer", description="We want somebody who knows appian well.")
    g = ground(analysis, job, profile)
    assert "appian" in g.required_skills
    assert score_job(job, profile, ai=g).ai_used is True


def test_role_fit_and_confidence_blend(profile) -> None:  # type: ignore[no-untyped-def]
    base = score_job(JOB, profile)
    hi = score_job(JOB, profile, ai=ground(validate_response(json.dumps({**GOOD, "role_fit": {"score": 100, "rationale": ""}})), JOB, profile))
    lo = score_job(JOB, profile, ai=ground(validate_response(json.dumps({**GOOD, "role_fit": {"score": 0, "rationale": ""}})), JOB, profile))
    assert lo.score is not None and hi.score is not None and lo.score < hi.score
    assert base.score is not None and abs(hi.score - base.score) <= 12  # AI nudges, never dominates


def test_prompt_contains_no_personal_contact_data(profile) -> None:  # type: ignore[no-untyped-def]
    from app.ai.analyzer import build_user_prompt

    prompt = build_user_prompt(JOB, profile, score_job(JOB, profile))
    for private in ("ab.bencheraik", "+212", "linkedin.com", "github.com", "Bencheraik"):
        assert private not in prompt
    assert "spring boot" in prompt and "Backend Engineer" in prompt


# ---- analyzer end-to-end with a mocked provider ------------------------------------------------------
def test_analyzer_end_to_end(profile) -> None:  # type: ignore[no-untyped-def]
    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        assert "job_posting" in body["messages"][1]["content"]  # user prompt carries the data
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(GOOD)}}]})

    analyzer = AIAnalyzer(provider(OpenAIProvider, handler), timeout=5)
    g = asyncio.run(analyzer.analyze(JOB, profile, score_job(JOB, profile)))
    assert g.role_fit_score == 85 and g.required_skills == ["java", "spring boot"]
    assert (analyzer.name, analyzer.model) == ("openai", "some-model")


def test_analyzer_rejects_garbage_output(profile) -> None:  # type: ignore[no-untyped-def]
    analyzer = AIAnalyzer(provider(OpenAIProvider, lambda r: httpx.Response(
        200, json={"choices": [{"message": {"content": "I cannot do that"}}]})), timeout=5)
    with pytest.raises(AIResponseError):
        asyncio.run(analyzer.analyze(JOB, profile, score_job(JOB, profile)))


# ---- configuration ---------------------------------------------------------------------------------------
def test_ai_is_off_by_default() -> None:
    s = Settings(_env_file=None)
    assert s.ai_provider == "none" and s.ai_model is None and s.ai_api_key is None
    assert build_analyzer(s) is None and s.ai_config_problem == "AI_PROVIDER is not set"


@pytest.mark.parametrize(
    ("kw", "problem"),
    [({"ai_provider": "openai"}, "AI_MODEL is not set"),
     ({"ai_provider": "openai", "ai_model": "m"}, "AI_API_KEY is not set"),
     ({"ai_provider": "groq", "ai_model": " ", "ai_api_key": "k"}, "AI_MODEL is not set"),
     ({"ai_provider": "anthropic", "ai_model": "m", "ai_api_key": ""}, "AI_API_KEY is not set")],
)
def test_incomplete_ai_configuration_means_deterministic_mode(kw: dict[str, Any], problem: str) -> None:
    s = make_settings(**kw)
    assert s.ai_config_problem == problem and build_analyzer(s) is None


@pytest.mark.parametrize("name", ["anthropic", "openai", "groq"])
def test_every_provider_can_be_built(name: str) -> None:
    a = build_analyzer(make_settings(ai_provider=name, ai_model="m", ai_api_key=SECRET))
    assert a is not None and a.name == name and a.model == "m"


def test_unknown_provider_is_rejected_by_settings() -> None:
    with pytest.raises(Exception):
        make_settings(ai_provider="gemini")


def test_insecure_base_url_disables_ai() -> None:
    s = make_settings(ai_provider="openai", ai_model="m", ai_api_key=SECRET, ai_base_url="http://evil.example/x")
    assert build_analyzer(s) is None


def test_api_key_never_appears_in_settings_repr() -> None:
    s = make_settings(ai_provider="openai", ai_model="m", ai_api_key=SECRET)
    assert SECRET not in repr(s) and SECRET not in str(s) and SECRET not in s.model_dump_json()
