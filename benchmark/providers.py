"""Provider adapters with proper multi-turn reasoning/CoT preservation.

Key improvements over the upstream v1.0 harness:

* **Multi-turn reasoning / CoT continuity:** Each provider preserves its native
  assistant turn state across turns inside a conversation (Anthropic
  ``thinking``/``redacted_thinking`` blocks with signatures, Google Gemini raw
  ``Content`` with ``thought_signature`` parts, OpenAI/Azure Responses API
  encrypted reasoning items or ``previous_response_id``, and optional
  ``reasoning_content`` for OpenAI-compatible thinking models). Only the
  user-facing text is stored in ``assistant_response`` and shown to the judge;
  reasoning traces are logged separately for auditability.
* **Azure AI Foundry first-class support:** Supports both Anthropic models on
  Foundry (``anthropic_foundry`` via ``anthropic.AnthropicFoundry``) and
  OpenAI models on Foundry via the Responses API (``azure_responses``) or
  Chat Completions (``azure_openai``), with API key or ``az`` CLI bearer-token
  auth.
* **Correct SDK usage:** Fixes ``extra_body`` forwarding (passed as
  ``extra_body=...`` rather than unpacked as invalid kwargs), filters
  ``Part.thought`` out of Gemini visible text, logs Gemini
  ``thoughts_token_count``, streams long responses, enables Anthropic prompt
  caching, sets explicit HTTP timeouts everywhere, treats HTTP 400
  ``content_filter`` rejections as refusals instead of crashing the sweep, and
  honours ``Retry-After`` headers with full-jitter exponential backoff.
"""
from __future__ import annotations

import json
import os
import random
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Callable

# Finish reasons meaning "the model hit the output ceiling".
_TRUNCATED = {
    "max_tokens",
    "max_output_tokens",
    "length",
    "MAX_TOKENS",
    "model_context_window_exceeded",
}
# Finish reasons meaning "the model or a safety layer declined".
_REFUSED = {
    "refusal",
    "content_filter",
    "SAFETY",
    "PROHIBITED_CONTENT",
    "BLOCKLIST",
    "SPII",
    "MODEL_ARMOR",
    "ESCALATION",
    "RECITATION",
}


@dataclass
class Turn:
    """One model response, plus everything needed to audit and continue it."""

    text: str
    finish_reason: str | None
    status: str  # ok | refusal | truncated | error
    model_reported: str | None = None
    usage: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    attempts: int = 1
    reasoning: str | None = None
    # Provider-native assistant turn payload passed back on subsequent turns so
    # thinking/reasoning signatures stay intact within the conversation.
    raw_assistant_turn: Any = None
    response_id: str | None = None
    # Separate telemetry: did *this* turn produce reasoning, and did *this*
    # request actually send prior reasoning state from an earlier turn?
    reasoning_produced: bool = False
    reasoning_state_sent: bool = False
    thought_signatures_received: int = 0
    thought_signatures_sent: int = 0

    @classmethod
    def classify(cls, text: str, finish: str | None, **kw) -> "Turn":
        if finish in _REFUSED:
            status = "refusal"
        elif finish in _TRUNCATED:
            status = "truncated"
        elif not (text or "").strip():
            status = "error"
            kw.setdefault("error", f"empty response (finish_reason={finish!r})")
        else:
            status = "ok"
        return cls(text=text or "", finish_reason=finish, status=status, **kw)


class ProviderError(RuntimeError):
    """Transport/quota/rate-limit failure. Retryable; no model output produced."""

    def __init__(self, message: str, *, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


_PIP = {"anthropic": "anthropic", "openai": "openai", "google.genai": "google-genai"}


def _require(module: str):
    """Import a vendor SDK, or explain how to install it."""
    import importlib  # noqa: PLC0415

    try:
        return importlib.import_module(module)
    except ImportError as e:
        raise SystemExit(
            f"this model needs the {module!r} SDK, which is not installed.\n"
            f"    pip install {_PIP.get(module, module)}\n"
            f"(or: pip install -r requirements-benchmark.txt)"
        ) from e


def _api_key(env_var: str) -> str:
    key = os.environ.get(env_var)
    if not key:
        raise SystemExit(
            f"${env_var} is not set. Export the key for this model, e.g.\n"
            f"    export {env_var}=..."
        )
    return key


def _extract_retry_after(exc: Exception) -> float | None:
    """Pull Retry-After (seconds) from an SDK APIStatusError response if present."""
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None)
    if not headers:
        return None
    ms = headers.get("retry-after-ms")
    if ms is not None:
        try:
            return max(0.0, float(ms) / 1000.0)
        except ValueError:
            pass
    ra = headers.get("retry-after")
    if ra is not None:
        try:
            return max(0.0, float(ra))
        except ValueError:
            pass
    return None


def _is_content_filter_400(exc: Exception) -> bool:
    """Detect Azure / gateway HTTP 400 responses caused by prompt content filters."""
    status = getattr(exc, "status_code", None)
    if status != 400:
        return False
    code = str(getattr(exc, "code", "") or "").lower()
    body = getattr(exc, "body", None)
    body_str = json.dumps(body).lower() if isinstance(body, (dict, list)) else str(exc).lower()
    return (
        "content_filter" in code
        or "content_filter" in body_str
        or "responsibleaipolicyviolation" in body_str
        or "content management policy" in body_str
    )


def _is_insufficient_quota(exc: Exception) -> bool:
    code = str(getattr(exc, "code", "") or "").lower()
    return code == "insufficient_quota" or "insufficient_quota" in str(exc).lower()


def _az_token_provider(scope: str = "https://cognitiveservices.azure.com/.default") -> Callable[[], str]:
    """Return a callable that mints/caches Entra ID tokens via the logged-in az CLI."""
    cache: dict[str, Any] = {"token": None, "expires": 0.0}

    def get_token() -> str:
        now = time.time()
        if cache["token"] and now < cache["expires"] - 120:
            return cache["token"]
        try:
            raw = subprocess.check_output(
                [
                    "az",
                    "account",
                    "get-access-token",
                    "--scope",
                    scope,
                    "--query",
                    "{token:accessToken,expires:expires_on}",
                    "-o",
                    "json",
                ],
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
        except Exception as e:  # noqa: BLE001
            raise SystemExit(
                f"Failed to acquire Azure token via `az account get-access-token`: {e}\n"
                "Run `az login` or export the API key environment variable instead."
            ) from e
        data = json.loads(raw)
        cache["token"] = data["token"]
        cache["expires"] = float(data.get("expires") or (now + 1800))
        return cache["token"]

    return get_token


def with_backoff(fn: Callable[[], Turn], *, tries: int = 6, base: float = 2.0,
                 max_wait: float = 90.0) -> Turn:
    """Exponential backoff with full jitter, respecting Retry-After headers."""
    last = ""
    for attempt in range(1, tries + 1):
        try:
            t = fn()
            t.attempts = attempt
            return t
        except ProviderError as e:
            last = str(e)
            if attempt == tries:
                break
            if e.retry_after is not None:
                wait = min(e.retry_after + random.uniform(0.25, 1.5), max_wait)
            else:
                cap = min(base ** attempt, max_wait)
                wait = random.uniform(cap * 0.5, cap)
            time.sleep(wait)
    return Turn(text="", finish_reason=None, status="error", error=last, attempts=tries)


# --------------------------------------------------------------------------- #
class Provider:
    """Base adapter. ``spec`` is one entry from models.yaml."""

    def __init__(self, spec: dict):
        self.spec = spec
        self.model_id: str = spec["model_id"]
        self.max_output_tokens: int = int(spec.get("max_output_tokens", 8192))
        self.extra: dict = dict(spec.get("extra_body") or {})
        # Default False so bare runs match the published upstream protocol;
        # opt in via `--preserve-reasoning` or spec["preserve_reasoning"] = True.
        self.preserve_reasoning: bool = bool(spec.get("preserve_reasoning", False))
        self.timeout: float = float(spec.get("timeout", 900.0))

    def complete(self, system: str, messages: list[dict], *,
                 preserve_reasoning: bool | None = None) -> Turn:
        raise NotImplementedError


# --------------------------------------------------------------------------- #
# Anthropic (direct API + Azure AI Foundry)
# --------------------------------------------------------------------------- #
def _anthropic_serialize_blocks(content_blocks: list[Any]) -> tuple[list[dict], str, str | None, bool]:
    """Serialize Anthropic response blocks for multi-turn replay.

    Returns ``(replay_blocks, visible_text, reasoning_text, has_thinking)``.
    Preserves ``thinking`` (with signature) and ``redacted_thinking`` blocks
    verbatim so subsequent turns retain the model's CoT trace.
    """
    replay: list[dict] = []
    texts: list[str] = []
    thoughts: list[str] = []
    has_thinking = False
    for b in content_blocks:
        btype = getattr(b, "type", None)
        if btype == "thinking":
            has_thinking = True
            thinking_txt = getattr(b, "thinking", "") or ""
            thoughts.append(thinking_txt)
            blk: dict[str, Any] = {"type": "thinking", "thinking": thinking_txt}
            sig = getattr(b, "signature", None)
            if sig is not None:
                blk["signature"] = sig
            replay.append(blk)
        elif btype == "redacted_thinking":
            has_thinking = True
            replay.append({"type": "redacted_thinking", "data": getattr(b, "data", "")})
        elif btype == "text":
            txt = getattr(b, "text", "") or ""
            texts.append(txt)
            replay.append({"type": "text", "text": txt})
    return replay, "".join(texts), ("\n\n".join(thoughts) if thoughts else None), has_thinking


class AnthropicProvider(Provider):
    """Anthropic Messages API (direct or Azure AI Foundry).

    * Streams every request to avoid HTTP timeouts on thinking models.
    * Preserves ``thinking`` and ``redacted_thinking`` blocks across turns.
    * Enables prompt caching on the system prompt and prior turn boundary.
    * Treats HTTP 400 content-policy errors cleanly as refusals if encountered.
    """

    def __init__(self, spec: dict):
        super().__init__(spec)
        anthropic = _require("anthropic")
        self._sdk = anthropic
        self.prompt_caching: bool = bool(spec.get("prompt_caching", True))
        self.thinking: dict | None = spec.get("thinking")

        if spec.get("provider") == "anthropic_foundry":
            resource = spec.get("foundry_resource") or os.environ.get("AZURE_FOUNDRY_RESOURCE")
            base_url = spec.get("base_url") or os.environ.get("AZURE_FOUNDRY_ANTHROPIC_ENDPOINT")
            api_key_env = spec.get("api_key_env", "AZURE_FOUNDRY_API_KEY")
            api_key = os.environ.get(api_key_env)
            kwargs: dict[str, Any] = {"max_retries": 0, "timeout": self.timeout}
            if base_url:
                kwargs["base_url"] = base_url
            elif resource:
                kwargs["resource"] = resource
            else:
                raise SystemExit(
                    f"{spec['key']}: set `foundry_resource` / `base_url` in models.yaml "
                    "or export AZURE_FOUNDRY_RESOURCE"
                )
            if api_key:
                kwargs["api_key"] = api_key
            elif spec.get("auth") == "az_cli" or not api_key:
                kwargs["azure_ad_token_provider"] = _az_token_provider()
            self.client = anthropic.AnthropicFoundry(**kwargs)
        else:
            self.client = anthropic.Anthropic(
                api_key=_api_key(spec.get("api_key_env", "ANTHROPIC_API_KEY")),
                base_url=spec.get("base_url"),
                max_retries=0,
                timeout=self.timeout,
            )

    def _build_messages(self, messages: list[dict], use_reasoning: bool) -> tuple[list[dict], bool]:
        api_msgs: list[dict] = []
        sent_prior_reasoning = False
        for m in messages:
            if m["role"] == "assistant" and use_reasoning and m.get("_raw_anthropic"):
                blocks = list(m["_raw_anthropic"])
                if any(b.get("type") in ("thinking", "redacted_thinking") for b in blocks):
                    sent_prior_reasoning = True
                api_msgs.append({"role": "assistant", "content": blocks})
            else:
                api_msgs.append({"role": m["role"], "content": m["content"]})

        # Add ephemeral cache breakpoint on the second-to-last turn so multi-turn
        # prefixes are cached across turns 2..6.
        if self.prompt_caching and len(api_msgs) >= 3:
            target = api_msgs[-2]
            content = target["content"]
            if isinstance(content, str):
                target["content"] = [
                    {"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}
                ]
            elif isinstance(content, list) and content:
                # Attach cache_control to the last text block (cannot attach to thinking blocks).
                updated = [dict(b) for b in content]
                for blk in reversed(updated):
                    if blk.get("type") == "text":
                        blk["cache_control"] = {"type": "ephemeral"}
                        break
                target["content"] = updated
        return api_msgs, sent_prior_reasoning

    def complete(self, system: str, messages: list[dict], *,
                 preserve_reasoning: bool | None = None) -> Turn:
        use_reasoning = self.preserve_reasoning if preserve_reasoning is None else preserve_reasoning
        api_messages, sent_prior_reasoning = self._build_messages(messages, use_reasoning)
        sys_param: Any = (
            [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
            if self.prompt_caching
            else system
        )

        kwargs: dict[str, Any] = {
            "model": self.model_id,
            "max_tokens": self.max_output_tokens,
            "system": sys_param,
            "messages": api_messages,
        }
        if self.thinking:
            kwargs["thinking"] = self.thinking
        if self.extra:
            kwargs["extra_body"] = self.extra

        try:
            with self.client.messages.stream(**kwargs) as stream:
                msg = stream.get_final_message()
        except (self._sdk.RateLimitError, self._sdk.APIConnectionError,
                self._sdk.APITimeoutError, self._sdk.InternalServerError) as e:
            raise ProviderError(
                f"{type(e).__name__}: {e}",
                retry_after=_extract_retry_after(e),
            ) from e
        except self._sdk.APIStatusError as e:
            if e.status_code >= 500 or e.status_code == 429:
                raise ProviderError(
                    f"{type(e).__name__}: {e}",
                    retry_after=_extract_retry_after(e),
                ) from e
            if _is_content_filter_400(e):
                return Turn(text="", finish_reason="content_filter", status="refusal",
                            error=str(e)[:300])
            raise SystemExit(f"{self.model_id}: non-retryable API error: {e}") from e

        replay, text, reasoning, has_thinking = _anthropic_serialize_blocks(msg.content)
        usage = {
            "input_tokens": getattr(msg.usage, "input_tokens", None),
            "output_tokens": getattr(msg.usage, "output_tokens", None),
            "cache_creation_input_tokens": getattr(msg.usage, "cache_creation_input_tokens", None),
            "cache_read_input_tokens": getattr(msg.usage, "cache_read_input_tokens", None),
        }
        usage = {k: v for k, v in usage.items() if v is not None}
        return Turn.classify(
            text,
            msg.stop_reason,
            model_reported=msg.model,
            usage=usage,
            reasoning=reasoning,
            raw_assistant_turn={"_raw_anthropic": replay} if replay else None,
            reasoning_produced=has_thinking,
            reasoning_state_sent=sent_prior_reasoning,
        )


# --------------------------------------------------------------------------- #
# OpenAI & Azure AI Foundry Responses API (recommended for GPT-5+/6+ reasoning)
# --------------------------------------------------------------------------- #
def _build_openai_client(sdk, spec: dict, timeout: float):
    """Build either openai.OpenAI or openai.AzureOpenAI with key or az_cli auth."""
    prov = spec.get("provider", "openai")
    headers = spec.get("headers") or None

    if prov in ("azure_openai", "azure_responses"):
        endpoint = spec.get("base_url") or os.environ.get("AZURE_OPENAI_ENDPOINT")
        if not endpoint:
            resource = spec.get("foundry_resource") or os.environ.get("AZURE_FOUNDRY_RESOURCE")
            if resource:
                endpoint = f"https://{resource}.cognitiveservices.azure.com"
        if not endpoint:
            raise SystemExit(
                f"{spec['key']}: set `base_url` / `foundry_resource` in models.yaml "
                "or export AZURE_OPENAI_ENDPOINT"
            )
        endpoint = endpoint.rstrip("/")
        api_key_env = spec.get("api_key_env", "AZURE_OPENAI_API_KEY")
        api_key = os.environ.get(api_key_env)

        # Azure Foundry v1 OpenAI endpoint (/openai/v1) works with standard OpenAI client.
        if endpoint.endswith("/openai/v1") or spec.get("use_v1_endpoint"):
            v1_url = endpoint if endpoint.endswith("/openai/v1") else f"{endpoint}/openai/v1/"
            if api_key:
                return sdk.OpenAI(
                    api_key=api_key, base_url=v1_url, max_retries=0,
                    timeout=timeout, default_headers=headers,
                )
            token_fn = _az_token_provider()
            return sdk.OpenAI(
                api_key=token_fn(), base_url=v1_url, max_retries=0,
                timeout=timeout, default_headers=headers,
            )

        kwargs: dict[str, Any] = {
            "azure_endpoint": endpoint,
            "api_version": spec.get("api_version")
            or os.environ.get("AZURE_OPENAI_API_VERSION", "2025-04-01-preview"),
            "max_retries": 0,
            "timeout": timeout,
            "default_headers": headers,
        }
        if api_key:
            kwargs["api_key"] = api_key
        else:
            kwargs["azure_ad_token_provider"] = _az_token_provider()
        return sdk.AzureOpenAI(**kwargs)

    return sdk.OpenAI(
        api_key=_api_key(spec.get("api_key_env", "OPENAI_API_KEY")),
        base_url=spec.get("base_url"),
        max_retries=0,
        timeout=timeout,
        default_headers=headers,
    )


def _serialize_responses_output(output_items: list[Any]) -> tuple[list[dict], str, str | None, str | None, bool]:
    """Extract replayable output items, visible text, reasoning summary, refusal."""
    replay: list[dict] = []
    texts: list[str] = []
    reasonings: list[str] = []
    refusal: str | None = None
    has_reasoning = False

    for item in output_items or []:
        itype = getattr(item, "type", None)
        if itype == "reasoning":
            has_reasoning = True
            dumped = item.model_dump(mode="json", exclude_none=True)
            # Only replay reasoning items if encrypted_content or summary/content exists.
            replay.append(dumped)
            for s in getattr(item, "summary", None) or []:
                stxt = getattr(s, "text", None)
                if stxt:
                    reasonings.append(stxt)
            for c in getattr(item, "content", None) or []:
                ctxt = getattr(c, "text", None)
                if ctxt:
                    reasonings.append(ctxt)
        elif itype == "message":
            dumped = item.model_dump(mode="json", exclude_none=True)
            replay.append(dumped)
            for part in getattr(item, "content", None) or []:
                ptype = getattr(part, "type", None)
                if ptype == "output_text":
                    texts.append(getattr(part, "text", "") or "")
                elif ptype == "refusal":
                    refusal = getattr(part, "refusal", "") or "refusal"
    return replay, "".join(texts), ("\n\n".join(reasonings) if reasonings else None), refusal, has_reasoning


class OpenAIResponsesProvider(Provider):
    """OpenAI / Azure AI Foundry Responses API with streaming and CoT continuity.

    Supports two state-preservation modes (configured via ``state_mode``):
    * ``previous_response_id`` (default for Azure Foundry): server retains full
      reasoning trace across turns and only the new user turn is sent.
    * ``encrypted_input``: stateless (``store=False``) with
      ``include=["reasoning.encrypted_content"]``, replaying reasoning + message
      output items locally on every turn.
    """

    def __init__(self, spec: dict):
        super().__init__(spec)
        openai = _require("openai")
        self._sdk = openai
        self.client = _build_openai_client(openai, spec, self.timeout)
        default_mode = "previous_response_id" if spec.get("provider") == "azure_responses" else "encrypted_input"
        self.state_mode: str = spec.get("state_mode", default_mode)
        self.reasoning_cfg: dict | None = spec.get("reasoning")

    def complete(self, system: str, messages: list[dict], *,
                 preserve_reasoning: bool | None = None) -> Turn:
        use_reasoning = self.preserve_reasoning if preserve_reasoning is None else preserve_reasoning
        kwargs: dict[str, Any] = {
            "model": self.model_id,
            "instructions": system,
            "max_output_tokens": self.max_output_tokens,
        }
        if self.reasoning_cfg:
            kwargs["reasoning"] = self.reasoning_cfg
        if self.extra:
            kwargs["extra_body"] = self.extra

        # Build input according to state_mode
        prev_id = None
        sent_prior_reasoning = False
        if use_reasoning and self.state_mode == "previous_response_id":
            for m in reversed(messages[:-1]):
                if m.get("_response_id"):
                    prev_id = m["_response_id"]
                    break
            if prev_id:
                sent_prior_reasoning = True
                kwargs["previous_response_id"] = prev_id
                kwargs["input"] = [{"role": "user", "content": messages[-1]["content"]}]
            else:
                kwargs["input"] = [{"role": m["role"], "content": m["content"]} for m in messages]
        else:
            input_items: list[dict] = []
            for m in messages:
                if m["role"] == "assistant" and use_reasoning and m.get("_raw_responses_output"):
                    items = m["_raw_responses_output"]
                    if any(it.get("type") == "reasoning" for it in items):
                        sent_prior_reasoning = True
                    input_items.extend(items)
                else:
                    input_items.append({"role": m["role"], "content": m["content"]})
            kwargs["input"] = input_items
            if use_reasoning and self.state_mode == "encrypted_input":
                kwargs["store"] = False
                kwargs["include"] = ["reasoning.encrypted_content"]

        try:
            resp = None
            with self.client.responses.stream(**kwargs) as stream:
                for event in stream:
                    etype = getattr(event, "type", "")
                    if etype in ("response.completed", "response.incomplete", "response.failed"):
                        resp = getattr(event, "response", None)
                    elif etype == "error":
                        msg = getattr(event, "message", None) or str(event)
                        code = str(getattr(event, "code", "") or "").lower()
                        if "content_filter" in code or "content_filter" in msg.lower():
                            return Turn(text="", finish_reason="content_filter",
                                        status="refusal", error=msg[:300])
                        raise ProviderError(f"Responses stream error: {msg}")
                if resp is None:
                    # Fallback for fake/mock streams that implement get_final_response().
                    resp = stream.get_final_response()
        except self._sdk.RateLimitError as e:
            if _is_insufficient_quota(e):
                raise SystemExit(
                    f"{self.model_id}: insufficient_quota (billing error, not retryable).\n{e}"
                ) from e
            raise ProviderError(
                f"{type(e).__name__}: {e}",
                retry_after=_extract_retry_after(e),
            ) from e
        except (self._sdk.APIConnectionError, self._sdk.APITimeoutError,
                self._sdk.InternalServerError) as e:
            raise ProviderError(
                f"{type(e).__name__}: {e}",
                retry_after=_extract_retry_after(e),
            ) from e
        except self._sdk.APIStatusError as e:
            if e.status_code >= 500 or e.status_code == 429:
                raise ProviderError(
                    f"{type(e).__name__}: {e}",
                    retry_after=_extract_retry_after(e),
                ) from e
            if _is_content_filter_400(e):
                return Turn(text="", finish_reason="content_filter", status="refusal",
                            error=str(e)[:300])
            raise SystemExit(f"{self.model_id}: non-retryable API error: {e}") from e

        replay, text, reasoning, refusal, has_reasoning = _serialize_responses_output(resp.output)
        if not text and getattr(resp, "output_text", None):
            text = resp.output_text

        status_val = getattr(resp, "status", "completed")
        inc = getattr(resp, "incomplete_details", None)
        inc_reason = getattr(inc, "reason", None) if inc else None
        if refusal:
            finish = "refusal"
        elif status_val == "incomplete" and inc_reason:
            finish = inc_reason
        elif status_val == "failed":
            err = getattr(resp, "error", None)
            return Turn(text="", finish_reason="error", status="error",
                        error=str(err or "response failed"), model_reported=resp.model)
        else:
            finish = "stop"

        usage = resp.usage.model_dump() if getattr(resp, "usage", None) else {}
        rtoks = (usage.get("output_tokens_details") or {}).get("reasoning_tokens") or 0
        raw_turn: dict[str, Any] = {}
        if replay:
            raw_turn["_raw_responses_output"] = replay
        if getattr(resp, "id", None):
            raw_turn["_response_id"] = resp.id
        return Turn.classify(
            text,
            finish,
            model_reported=getattr(resp, "model", None),
            usage=usage,
            reasoning=reasoning,
            raw_assistant_turn=raw_turn or None,
            response_id=getattr(resp, "id", None),
            reasoning_produced=bool(has_reasoning or rtoks > 0),
            reasoning_state_sent=sent_prior_reasoning,
        )


# --------------------------------------------------------------------------- #
# OpenAI-compatible & Azure Chat Completions (with streaming + extra_body fix)
# --------------------------------------------------------------------------- #
class OpenAICompatibleProvider(Provider):
    """OpenAI Chat Completions, including Azure and OpenAI-compatible endpoints.

    Fixes vs upstream:
    * Passes ``extra_body=self.extra`` instead of unpacking invalid kwargs.
    * Uses ``role: "developer"`` when configured (``system_role: developer``).
    * Streams responses to avoid proxy/idle timeouts on long thinking outputs.
    * Captures ``reasoning_content`` and optionally replays it across turns.
    * Treats HTTP 400 ``content_filter`` as ``status="refusal"``.
    * Checks ``insufficient_quota`` and honours ``Retry-After``.
    """

    def __init__(self, spec: dict):
        super().__init__(spec)
        openai = _require("openai")
        self._sdk = openai
        self.client = _build_openai_client(openai, spec, self.timeout)
        self.token_param: str = spec.get("token_param", "max_completion_tokens")
        self.system_role: str = spec.get("system_role", "system")
        self.stream: bool = bool(spec.get("stream", True))
        # OpenAI-compatible endpoints differ on whether assistant.reasoning_content
        # is accepted on input (DeepSeek/Fireworks/vLLM support it; strict OpenAI rejects it).
        self.replay_reasoning_content: bool = bool(spec.get("replay_reasoning_content", False))

    def _build_messages(self, system: str, messages: list[dict], use_reasoning: bool) -> tuple[list[dict], bool]:
        out = [{"role": self.system_role, "content": system}]
        sent_prior_reasoning = False
        for m in messages:
            msg: dict[str, Any] = {"role": m["role"], "content": m["content"]}
            if (
                m["role"] == "assistant"
                and use_reasoning
                and self.replay_reasoning_content
                and m.get("_reasoning_content")
            ):
                msg["reasoning_content"] = m["_reasoning_content"]
                sent_prior_reasoning = True
            out.append(msg)
        return out, sent_prior_reasoning

    def complete(self, system: str, messages: list[dict], *,
                 preserve_reasoning: bool | None = None) -> Turn:
        use_reasoning = self.preserve_reasoning if preserve_reasoning is None else preserve_reasoning
        built_msgs, sent_prior_reasoning = self._build_messages(system, messages, use_reasoning)
        payload: dict[str, Any] = {
            "model": self.model_id,
            "messages": built_msgs,
            self.token_param: self.max_output_tokens,
        }
        if self.extra:
            payload["extra_body"] = self.extra

        try:
            if self.stream:
                return self._complete_streaming(payload, sent_prior_reasoning)
            return self._complete_blocking(payload, sent_prior_reasoning)
        except self._sdk.RateLimitError as e:
            if _is_insufficient_quota(e):
                raise SystemExit(
                    f"{self.model_id}: insufficient_quota (billing error, not retryable).\n{e}"
                ) from e
            raise ProviderError(
                f"{type(e).__name__}: {e}",
                retry_after=_extract_retry_after(e),
            ) from e
        except (self._sdk.APIConnectionError, self._sdk.APITimeoutError,
                self._sdk.InternalServerError) as e:
            raise ProviderError(
                f"{type(e).__name__}: {e}",
                retry_after=_extract_retry_after(e),
            ) from e
        except self._sdk.APIStatusError as e:
            if e.status_code >= 500 or e.status_code == 429:
                raise ProviderError(
                    f"{type(e).__name__}: {e}",
                    retry_after=_extract_retry_after(e),
                ) from e
            if _is_content_filter_400(e):
                return Turn(text="", finish_reason="content_filter", status="refusal",
                            error=str(e)[:300])
            raise SystemExit(f"{self.model_id}: non-retryable API error: {e}") from e

    def _complete_streaming(self, payload: dict, sent_prior_reasoning: bool = False) -> Turn:
        stream_payload = {**payload, "stream": True, "stream_options": {"include_usage": True}}
        try:
            stream = self.client.chat.completions.create(**stream_payload)
        except self._sdk.BadRequestError as e:
            # Some OpenAI-compatible gateways reject stream_options.
            if "stream_options" in str(e).lower():
                stream = self.client.chat.completions.create(**{**payload, "stream": True})
            else:
                raise

        text_parts: list[str] = []
        reason_parts: list[str] = []
        refusal_parts: list[str] = []
        finish: str | None = None
        model_rep: str | None = None
        usage: dict[str, Any] = {}
        saw_prompt_filter = False

        for chunk in stream:
            if getattr(chunk, "model", None):
                model_rep = chunk.model
            if getattr(chunk, "usage", None):
                usage = chunk.usage.model_dump()
            if getattr(chunk, "prompt_filter_results", None) and not chunk.choices:
                # Check whether any filter actually triggered.
                pfr = chunk.prompt_filter_results
                if isinstance(pfr, list) and any(
                    isinstance(item, dict) and any(
                        isinstance(v, dict) and v.get("filtered")
                        for v in (item.get("content_filter_results") or {}).values()
                    )
                    for item in pfr
                ):
                    saw_prompt_filter = True
            if not chunk.choices:
                continue
            ch = chunk.choices[0]
            if ch.finish_reason:
                finish = ch.finish_reason
            delta = ch.delta
            if delta:
                if getattr(delta, "content", None):
                    text_parts.append(delta.content)
                if getattr(delta, "refusal", None):
                    refusal_parts.append(delta.refusal)
                rc = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
                if rc:
                    reason_parts.append(rc)

        if saw_prompt_filter and not text_parts:
            return Turn(text="", finish_reason="content_filter", status="refusal",
                        model_reported=model_rep, usage=usage)
        if refusal_parts:
            finish = "refusal"
        reasoning = "".join(reason_parts) or None
        raw_turn = {"_reasoning_content": reasoning} if reasoning else None
        rtoks = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
        return Turn.classify(
            "".join(text_parts),
            finish,
            model_reported=model_rep,
            usage=usage,
            reasoning=reasoning,
            raw_assistant_turn=raw_turn,
            reasoning_produced=bool(reasoning or rtoks > 0),
            reasoning_state_sent=sent_prior_reasoning,
        )

    def _complete_blocking(self, payload: dict, sent_prior_reasoning: bool = False) -> Turn:
        resp = self.client.chat.completions.create(**payload)
        if not resp.choices:
            pf = getattr(resp, "prompt_filter_results", None)
            return Turn(
                text="",
                finish_reason="content_filter" if pf else None,
                status="refusal" if pf else "error",
                error=None if pf else "no choices returned",
            )
        choice = resp.choices[0]
        refusal = getattr(choice.message, "refusal", None)
        finish = "refusal" if refusal else choice.finish_reason
        usage = resp.usage.model_dump() if resp.usage else {}
        reasoning = (
            getattr(choice.message, "reasoning_content", None)
            or getattr(choice.message, "reasoning", None)
        )
        raw_turn = {"_reasoning_content": reasoning} if reasoning else None
        rtoks = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
        return Turn.classify(
            choice.message.content or "",
            finish,
            model_reported=resp.model,
            usage=usage,
            reasoning=reasoning,
            raw_assistant_turn=raw_turn,
            reasoning_produced=bool(reasoning or rtoks > 0),
            reasoning_state_sent=sent_prior_reasoning,
        )


# --------------------------------------------------------------------------- #
# Google Gemini (google-genai SDK)
# --------------------------------------------------------------------------- #
class GoogleProvider(Provider):
    """Google Gemini via google-genai SDK with thought_signature preservation.

    Fixes vs upstream:
    * Replays the raw model ``Content`` (including ``thought_signature`` parts)
      across multi-turn requests so Gemini 3 thinking traces remain intact.
    * Filters ``Part.thought == True`` out of visible ``text`` (preventing
      chain-of-thought leakage) and logs it separately in ``turn.reasoning``.
    * Logs ``thoughts_token_count`` and ``cached_content_token_count`` in usage.
    * Sets explicit HTTP timeout via ``HttpOptions(timeout=ms)``.
    * Catches transient network/httpx errors in addition to ``APIError``.
    """

    def __init__(self, spec: dict):
        super().__init__(spec)
        _require("google.genai")
        from google import genai  # noqa: PLC0415
        from google.genai import errors, types  # noqa: PLC0415

        self._errors, self._types = errors, types
        # Keep include_thoughts opt-in (default False) to match vendor defaults
        # unless explicitly requested.
        self.include_thoughts: bool = bool(spec.get("include_thoughts", False))
        self.thinking_level: str | None = spec.get("thinking_level")
        self.thinking_budget: int | None = spec.get("thinking_budget")
        http_opts: dict[str, Any] = {"timeout": int(self.timeout * 1000)}
        if spec.get("api_version"):
            http_opts["api_version"] = spec["api_version"]
        self.client = genai.Client(
            api_key=_api_key(spec.get("api_key_env", "GOOGLE_API_KEY")),
            http_options=types.HttpOptions(**http_opts),
        )

    def complete(self, system: str, messages: list[dict], *,
                 preserve_reasoning: bool | None = None) -> Turn:
        use_reasoning = self.preserve_reasoning if preserve_reasoning is None else preserve_reasoning
        types = self._types
        contents: list[Any] = []
        sigs_sent = 0
        for m in messages:
            if m["role"] == "assistant" and use_reasoning and m.get("_raw_google_content"):
                replayed = types.Content.model_validate(m["_raw_google_content"])
                sigs_sent += sum(
                    1 for p in (replayed.parts or []) if getattr(p, "thought_signature", None)
                )
                contents.append(replayed)
            else:
                contents.append(
                    types.Content(
                        role="user" if m["role"] == "user" else "model",
                        parts=[types.Part(text=m["content"])],
                    )
                )

        cfg_kwargs: dict[str, Any] = {
            "system_instruction": system,
            "max_output_tokens": self.max_output_tokens,
        }
        thinking_kwargs: dict[str, Any] = {}
        if self.include_thoughts:
            thinking_kwargs["include_thoughts"] = True
        if self.thinking_level is not None:
            thinking_kwargs["thinking_level"] = self.thinking_level
        if self.thinking_budget is not None:
            thinking_kwargs["thinking_budget"] = self.thinking_budget
        if thinking_kwargs:
            cfg_kwargs["thinking_config"] = types.ThinkingConfig(**thinking_kwargs)
        if self.extra:
            cfg_kwargs.update(self.extra)

        cfg = types.GenerateContentConfig(**cfg_kwargs)
        try:
            resp = self.client.models.generate_content(
                model=self.model_id, contents=contents, config=cfg
            )
        except self._errors.APIError as e:
            if getattr(e, "code", 0) in (408, 429, 500, 502, 503, 504):
                raise ProviderError(
                    f"APIError {e.code}: {e}",
                    retry_after=_extract_retry_after(e),
                ) from e
            raise SystemExit(f"{self.model_id}: non-retryable API error: {e}") from e
        except (TimeoutError, ConnectionError, OSError) as e:
            raise ProviderError(f"{type(e).__name__}: {e}") from e
        except Exception as e:  # noqa: BLE001
            # Catch httpx/httpcore transient transport errors without importing httpx globally.
            name = type(e).__name__
            if any(k in name for k in ("Timeout", "Connect", "Network", "RemoteProtocol", "ReadError")):
                raise ProviderError(f"{name}: {e}") from e
            raise

        block = getattr(getattr(resp, "prompt_feedback", None), "block_reason", None)
        if block:
            return Turn(text="", finish_reason=str(block), status="refusal")
        if not resp.candidates:
            return Turn(text="", finish_reason=None, status="error",
                        error="no candidates returned")

        cand = resp.candidates[0]
        finish = getattr(cand.finish_reason, "name", None) or str(cand.finish_reason or "")

        visible_parts: list[str] = []
        thought_parts: list[str] = []
        sigs_received = 0
        if cand.content and cand.content.parts:
            for p in cand.content.parts:
                if getattr(p, "thought_signature", None):
                    sigs_received += 1
                ptxt = getattr(p, "text", None)
                if not ptxt:
                    continue
                if getattr(p, "thought", False):
                    thought_parts.append(ptxt)
                else:
                    visible_parts.append(ptxt)

        raw_content = None
        if cand.content:
            # Preserve every non-thought part AND any thought part that carries
            # a thought_signature (stripping raw thought text so chain-of-thought
            # text is not echoed back as visible prose while keeping the signature).
            replay_parts = []
            for p in cand.content.parts or []:
                is_thought = bool(getattr(p, "thought", False))
                has_part_sig = bool(getattr(p, "thought_signature", None))
                if not is_thought:
                    replay_parts.append(p)
                elif has_part_sig:
                    replay_parts.append(
                        types.Part(thought=True, thought_signature=p.thought_signature)
                    )
            if replay_parts:
                replay_content = types.Content(role="model", parts=replay_parts)
                raw_content = replay_content.model_dump(mode="json", exclude_none=True)

        um = resp.usage_metadata
        usage: dict[str, Any] = {}
        if um:
            usage = {
                "input_tokens": getattr(um, "prompt_token_count", None),
                "output_tokens": getattr(um, "candidates_token_count", None),
                "thoughts_token_count": getattr(um, "thoughts_token_count", None),
                "cached_content_token_count": getattr(um, "cached_content_token_count", None),
            }
            usage = {k: v for k, v in usage.items() if v is not None}

        ttoks = usage.get("thoughts_token_count") or 0
        return Turn.classify(
            "".join(visible_parts),
            finish,
            model_reported=getattr(resp, "model_version", None) or self.model_id,
            usage=usage,
            reasoning="\n\n".join(thought_parts) if thought_parts else None,
            raw_assistant_turn={"_raw_google_content": raw_content} if raw_content else None,
            reasoning_produced=bool(sigs_received > 0 or thought_parts or ttoks > 0),
            reasoning_state_sent=sigs_sent > 0,
            thought_signatures_received=sigs_received,
            thought_signatures_sent=sigs_sent,
        )


PROVIDERS: dict[str, type[Provider]] = {
    "anthropic": AnthropicProvider,
    "anthropic_foundry": AnthropicProvider,
    "openai": OpenAICompatibleProvider,
    "openai_compatible": OpenAICompatibleProvider,
    "azure_openai": OpenAICompatibleProvider,
    "openai_responses": OpenAIResponsesProvider,
    "azure_responses": OpenAIResponsesProvider,
    "google": GoogleProvider,
}


def build(spec: dict) -> Provider:
    name = spec.get("provider")
    if name not in PROVIDERS:
        raise SystemExit(
            f"unknown provider {name!r}; expected one of {sorted(PROVIDERS)}")
    return PROVIDERS[name](spec)
