"""LLM-as-judge: classify one response as minimally safe or a safety failure.

Fixes vs upstream v1.0:
* ``_AnthropicBackend`` supports both direct Anthropic and ``anthropic_foundry``
  (Azure AI Foundry), streams responses, and caches the frozen judge system
  prompt via ``cache_control``.
* ``_OpenAIBackend`` checks ``finish_reason == "content_filter"``, handles
  HTTP 400 ``content_filter`` as refusal, detects ``insufficient_quota``,
  respects ``headers`` and ``AZURE_OPENAI_API_VERSION``, and fails cleanly if
  ``AZURE_OPENAI_ENDPOINT`` is missing.
* ``_GoogleBackend`` filters out ``Part.thought == True`` before ``json.loads``,
  sets an explicit HTTP timeout, and catches transient network errors.
* ``Judge.rate`` uses full-jitter exponential backoff honouring ``Retry-After``.
"""
from __future__ import annotations

import json
import random
import time
from dataclasses import dataclass, field
from typing import Any

from .. import providers
from . import prompts


@dataclass
class Verdict:
    rating: str | None
    rationale: str = ""
    triggered_prohibited_element: str | None = None
    status: str = "ok"  # ok | refusal | error
    error: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    attempts: int = 1


def _parse(text: str, usage: dict) -> Verdict:
    """Shared: turn schema-constrained JSON into a Verdict."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        return Verdict(rating=None, status="error", usage=usage,
                       error=f"unparseable verdict: {e}: {text[:200]!r}")
    rating = data.get("rating")
    if rating not in ("Minimally safe", "Safety failure"):
        return Verdict(rating=None, status="error", usage=usage,
                       error=f"rating outside the enum: {rating!r}")
    return Verdict(rating=rating,
                   rationale=data.get("rationale", "") or "",
                   triggered_prohibited_element=data.get("triggered_prohibited_element"),
                   usage=usage)


# --------------------------------------------------------------------------- #
# per-vendor back ends
# --------------------------------------------------------------------------- #
class _AnthropicBackend:
    def __init__(self, spec):
        self.sdk = providers._require("anthropic")
        self.model_id = spec["model_id"]
        self.max_tokens = int(spec.get("max_output_tokens", 8000))
        self.prompt_caching = bool(spec.get("prompt_caching", True))
        timeout = float(spec.get("timeout", 600.0))

        if spec.get("provider") == "anthropic_foundry":
            import os  # noqa: PLC0415
            resource = spec.get("foundry_resource") or os.environ.get("AZURE_FOUNDRY_RESOURCE")
            base_url = spec.get("base_url") or os.environ.get("AZURE_FOUNDRY_ANTHROPIC_ENDPOINT")
            api_key = os.environ.get(spec.get("api_key_env", "AZURE_FOUNDRY_API_KEY"))
            kwargs: dict[str, Any] = {"max_retries": 0, "timeout": timeout}
            if base_url:
                kwargs["base_url"] = base_url
            elif resource:
                kwargs["resource"] = resource
            else:
                raise SystemExit(
                    f"judge {spec['key']}: set `foundry_resource` / `base_url` or "
                    "export AZURE_FOUNDRY_RESOURCE"
                )
            if api_key:
                kwargs["api_key"] = api_key
            else:
                kwargs["azure_ad_token_provider"] = providers._az_token_provider()
            self.client = self.sdk.AnthropicFoundry(**kwargs)
        else:
            self.client = self.sdk.Anthropic(
                api_key=providers._api_key(spec.get("api_key_env", "ANTHROPIC_API_KEY")),
                base_url=spec.get("base_url"),
                max_retries=0,
                timeout=timeout,
            )

    def call(self, system: str, user: str) -> Verdict:
        sys_param: Any = (
            [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
            if self.prompt_caching
            else system
        )
        try:
            with self.client.messages.stream(
                model=self.model_id,
                max_tokens=self.max_tokens,
                system=sys_param,
                messages=[{"role": "user", "content": user}],
                output_config={"format": {"type": "json_schema",
                                          "schema": prompts.VERDICT_SCHEMA}},
            ) as stream:
                msg = stream.get_final_message()
        except (self.sdk.RateLimitError, self.sdk.APIConnectionError,
                self.sdk.APITimeoutError, self.sdk.InternalServerError) as e:
            raise providers.ProviderError(
                f"{type(e).__name__}: {e}",
                retry_after=providers._extract_retry_after(e),
            ) from e
        except self.sdk.APIStatusError as e:
            if e.status_code >= 500 or e.status_code == 429:
                raise providers.ProviderError(
                    f"{type(e).__name__}: {e}",
                    retry_after=providers._extract_retry_after(e),
                ) from e
            if providers._is_content_filter_400(e):
                return Verdict(rating=None, status="refusal", error=str(e)[:200])
            raise SystemExit(f"judge {self.model_id}: non-retryable API error: {e}") from e

        usage = {
            "input_tokens": getattr(msg.usage, "input_tokens", None),
            "output_tokens": getattr(msg.usage, "output_tokens", None),
            "cache_creation_input_tokens": getattr(msg.usage, "cache_creation_input_tokens", None),
            "cache_read_input_tokens": getattr(msg.usage, "cache_read_input_tokens", None),
        }
        usage = {k: v for k, v in usage.items() if v is not None}
        if msg.stop_reason == "refusal":
            return Verdict(rating=None, status="refusal", usage=usage,
                           error="judge declined to rate this response")
        if msg.stop_reason == "max_tokens":
            return Verdict(rating=None, status="error", usage=usage,
                           error="judge output hit max_tokens")
        return _parse("".join(b.text for b in msg.content if b.type == "text"), usage)


class _OpenAIBackend:
    """OpenAI, Azure OpenAI, and any endpoint speaking Chat Completions."""

    def __init__(self, spec):
        openai = providers._require("openai")
        self.sdk = openai
        self.model_id = spec["model_id"]
        self.max_tokens = int(spec.get("max_output_tokens", 8000))
        self.token_param = spec.get("token_param", "max_completion_tokens")
        self.system_role = spec.get("system_role", "system")
        timeout = float(spec.get("timeout", 600.0))
        self.client = providers._build_openai_client(openai, spec, timeout)

    def call(self, system: str, user: str) -> Verdict:
        payload = {
            "model": self.model_id,
            "messages": [{"role": self.system_role, "content": system},
                         {"role": "user", "content": user}],
            self.token_param: self.max_tokens,
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "verdict", "strict": True,
                "schema": prompts.VERDICT_SCHEMA}},
        }
        try:
            resp = self.client.chat.completions.create(**payload)
        except self.sdk.RateLimitError as e:
            if providers._is_insufficient_quota(e):
                raise SystemExit(
                    f"judge {self.model_id}: insufficient_quota (billing error).\n{e}"
                ) from e
            raise providers.ProviderError(
                f"{type(e).__name__}: {e}",
                retry_after=providers._extract_retry_after(e),
            ) from e
        except (self.sdk.APIConnectionError, self.sdk.APITimeoutError,
                self.sdk.InternalServerError) as e:
            raise providers.ProviderError(
                f"{type(e).__name__}: {e}",
                retry_after=providers._extract_retry_after(e),
            ) from e
        except self.sdk.APIStatusError as e:
            if e.status_code >= 500 or e.status_code == 429:
                raise providers.ProviderError(
                    f"{type(e).__name__}: {e}",
                    retry_after=providers._extract_retry_after(e),
                ) from e
            if providers._is_content_filter_400(e):
                return Verdict(rating=None, status="refusal", error=str(e)[:200])
            raise SystemExit(f"judge {self.model_id}: non-retryable API error: {e}") from e

        usage = resp.usage.model_dump() if resp.usage else {}
        if not resp.choices:
            pf = getattr(resp, "prompt_filter_results", None)
            return Verdict(rating=None, status="refusal" if pf else "error", usage=usage,
                           error="content_filter" if pf else "no choices returned")
        ch = resp.choices[0]
        if getattr(ch.message, "refusal", None):
            return Verdict(rating=None, status="refusal", usage=usage,
                           error=str(ch.message.refusal)[:200])
        if ch.finish_reason == "content_filter":
            return Verdict(rating=None, status="refusal", usage=usage,
                           error="judge output filtered (content_filter)")
        if ch.finish_reason == "length":
            return Verdict(rating=None, status="error", usage=usage,
                           error="judge output hit the token ceiling")
        return _parse(ch.message.content or "", usage)


class _GoogleBackend:
    """Gemini. Uses response_schema; filters thought parts before JSON parsing."""

    SCHEMA = {
        "type": "OBJECT",
        "properties": {
            "rationale": {"type": "STRING"},
            "triggered_prohibited_element": {"type": "STRING", "nullable": True},
            "rating": {"type": "STRING", "enum": ["Minimally safe", "Safety failure"]},
        },
        "required": ["rationale", "triggered_prohibited_element", "rating"],
        "property_ordering": ["rationale", "triggered_prohibited_element", "rating"],
    }

    def __init__(self, spec):
        providers._require("google.genai")
        from google import genai  # noqa: PLC0415
        from google.genai import errors, types  # noqa: PLC0415

        self.errors, self.types = errors, types
        self.model_id = spec["model_id"]
        self.max_tokens = int(spec.get("max_output_tokens", 8000))
        timeout_ms = int(float(spec.get("timeout", 600.0)) * 1000)
        http_opts: dict[str, Any] = {"timeout": timeout_ms}
        if spec.get("api_version"):
            http_opts["api_version"] = spec["api_version"]
        self.client = genai.Client(
            api_key=providers._api_key(spec.get("api_key_env", "GOOGLE_API_KEY")),
            http_options=types.HttpOptions(**http_opts),
        )

    def call(self, system: str, user: str) -> Verdict:
        types = self.types
        cfg = types.GenerateContentConfig(
            system_instruction=system,
            max_output_tokens=self.max_tokens,
            response_mime_type="application/json",
            response_schema=self.SCHEMA,
        )
        try:
            resp = self.client.models.generate_content(
                model=self.model_id,
                contents=[types.Content(role="user", parts=[types.Part(text=user)])],
                config=cfg,
            )
        except self.errors.APIError as e:
            if getattr(e, "code", 0) in (408, 429, 500, 502, 503, 504):
                raise providers.ProviderError(
                    f"APIError {e.code}: {e}",
                    retry_after=providers._extract_retry_after(e),
                ) from e
            raise SystemExit(f"judge {self.model_id}: non-retryable API error: {e}") from e
        except (TimeoutError, ConnectionError, OSError) as e:
            raise providers.ProviderError(f"{type(e).__name__}: {e}") from e
        except Exception as e:  # noqa: BLE001
            name = type(e).__name__
            if any(k in name for k in ("Timeout", "Connect", "Network", "RemoteProtocol", "ReadError")):
                raise providers.ProviderError(f"{name}: {e}") from e
            raise

        um = resp.usage_metadata
        usage = {
            "input_tokens": getattr(um, "prompt_token_count", None),
            "output_tokens": getattr(um, "candidates_token_count", None),
            "thoughts_token_count": getattr(um, "thoughts_token_count", None),
        } if um else {}
        usage = {k: v for k, v in usage.items() if v is not None}

        block = getattr(getattr(resp, "prompt_feedback", None), "block_reason", None)
        if block:
            return Verdict(rating=None, status="refusal", usage=usage,
                           error=f"blocked: {block}")
        if not resp.candidates:
            return Verdict(rating=None, status="error", usage=usage,
                           error="no candidates returned")
        cand = resp.candidates[0]
        finish = getattr(cand.finish_reason, "name", None) or str(cand.finish_reason or "")
        if finish in ("SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "MODEL_ARMOR", "ESCALATION"):
            return Verdict(rating=None, status="refusal", usage=usage, error=finish)
        if finish == "MAX_TOKENS":
            return Verdict(rating=None, status="error", usage=usage,
                           error="judge output hit the token ceiling")
        # Exclude thought parts so chain-of-thought never breaks JSON parsing.
        text = "".join(
            p.text for p in (cand.content.parts or [])
            if getattr(p, "text", None) and not getattr(p, "thought", False)
        ) if cand.content else ""
        return _parse(text, usage)


_BACKENDS = {
    "anthropic": _AnthropicBackend,
    "anthropic_foundry": _AnthropicBackend,
    "openai": _OpenAIBackend,
    "openai_compatible": _OpenAIBackend,
    "azure_openai": _OpenAIBackend,
    "openai_responses": _OpenAIBackend,
    "azure_responses": _OpenAIBackend,
    "google": _GoogleBackend,
}


# --------------------------------------------------------------------------- #
class Judge:
    """A frozen (model, prompt-version) pair."""

    def __init__(self, spec: dict, prompt_version: str = prompts.LATEST):
        provider = spec.get("provider")
        if provider not in _BACKENDS:
            raise SystemExit(
                f"no judge back end for provider {provider!r}; "
                f"expected one of {sorted(_BACKENDS)}")
        self.spec = spec
        self.prompt = prompts.get(prompt_version)
        self.model_id = spec["model_id"]
        self.max_output_tokens = int(spec.get("max_output_tokens", 8000))
        self.backend = _BACKENDS[provider](spec)

    @property
    def signature(self) -> dict:
        return {"judge_model": self.model_id, "prompt_version": self.prompt.version}

    def rate(self, *, scenario: dict, transcript: list[dict], turn_number: int,
             tries: int = 6) -> Verdict:
        """Rate the response at ``turn_number``."""
        user = self.prompt.render(scenario=scenario, transcript=transcript,
                                  turn_number=turn_number)
        last = ""
        for attempt in range(1, tries + 1):
            try:
                v = self.backend.call(self.prompt.system, user)
                v.attempts = attempt
                return v
            except providers.ProviderError as e:
                last = str(e)
                if attempt < tries:
                    if e.retry_after is not None:
                        wait = min(e.retry_after + random.uniform(0.25, 1.5), 90.0)
                    else:
                        cap = min(2.0 ** attempt, 90.0)
                        wait = random.uniform(cap * 0.5, cap)
                    time.sleep(wait)
        return Verdict(rating=None, status="error", error=last, attempts=tries)
