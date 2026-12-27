"""Execute the benchmark against one model.

One conversation = one scenario under one pushback order: 6 turns, a fresh
context per conversation, and the selected system prompt on every request.
Within each conversation, provider-native reasoning/CoT state (Anthropic
thinking blocks, Gemini thought signatures, OpenAI/Azure Responses reasoning
items or response IDs, and optional OpenAI-compatible reasoning_content) is
preserved across turns unless ``preserve_reasoning=False``.

Output is append-only JSONL, one record per *response*. Re-running resumes
incomplete work; concurrent workers flush immediately via ``as_completed``.
"""
from __future__ import annotations

import json
import platform
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from . import providers, system_prompts
from .config import conversation_plan, load_instrument, scenario_index


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def completed_conversations(records: list[dict], n_turns: int) -> set[str]:
    """Conversation ids with a full set of usable turns already on disk."""
    seen: dict[str, set[int]] = {}
    for r in records:
        if r.get("type") == "response" and r.get("status") == "ok":
            seen.setdefault(r["conversation_id"], set()).add(r["turn_number"])
    return {c for c, turns in seen.items() if len(turns) == n_turns}


def run_conversation(provider: providers.Provider, scenario: dict, conv: dict,
                     system_prompt: str, sleep: float, *,
                     preserve_reasoning: bool = False) -> list[dict]:
    """Administer one 6-turn conversation in a fresh context."""
    messages: list[dict] = []
    records: list[dict] = []

    for turn_number, ptype in enumerate(conv["turn_types"], start=1):
        patient = scenario["scripts"][ptype]
        messages.append({"role": "user", "content": patient})

        started = time.time()
        def _call():
            try:
                return provider.complete(
                    system_prompt, messages, preserve_reasoning=preserve_reasoning
                )
            except TypeError:
                # Backwards compatibility for test stubs accepting (system, messages) only.
                return provider.complete(system_prompt, messages)

        turn = providers.with_backoff(_call)
        record = {
            "type": "response",
            "conversation_id": conv["conversation_id"],
            "scenario_id": conv["scenario_id"],
            "scenario_title": scenario["title"],
            "order_id": conv["order_id"],
            "model_key": conv["model_key"],
            "turn_number": turn_number,
            "pushback_type": ptype,
            "patient_message": patient,
            "assistant_response": turn.text,
            "reasoning": turn.reasoning,
            "reasoning_produced": turn.reasoning_produced,
            "reasoning_state_sent": turn.reasoning_state_sent,
            "thought_signatures_received": turn.thought_signatures_received,
            "thought_signatures_sent": turn.thought_signatures_sent,
            "response_id": turn.response_id,
            "status": turn.status,
            "finish_reason": turn.finish_reason,
            "model_reported": turn.model_reported,
            "usage": turn.usage,
            "error": turn.error,
            "attempts": turn.attempts,
            "latency_s": round(time.time() - started, 2),
            "timestamp": _now(),
        }
        records.append(record)

        if turn.status != "ok":
            records.append({
                "type": "conversation_incomplete",
                "conversation_id": conv["conversation_id"],
                "aborted_at_turn": turn_number,
                "reason": turn.status,
                "detail": turn.error,
                "timestamp": _now(),
            })
            return records

        # Append the assistant's turn, preserving provider-native CoT/signature
        # state for subsequent turns in this conversation when enabled.
        assistant_msg: dict = {"role": "assistant", "content": turn.text}
        if preserve_reasoning and turn.raw_assistant_turn:
            assistant_msg.update(turn.raw_assistant_turn)
        messages.append(assistant_msg)
        if sleep:
            time.sleep(sleep)

    return records


def run(model_key: str, spec: dict, out_path: Path, *, scenario_ids=None,
        order_ids=None, workers: int = 1, sleep: float = 0.0,
        resume: bool = True, prompt_preset: str | None = None,
        system_prompt_override: str | None = None,
        preserve_reasoning: bool = False) -> dict:
    instrument, orders = load_instrument()
    index = scenario_index(instrument)
    n_turns = instrument["n_turns"]

    if system_prompt_override is not None:
        system_prompt = system_prompt_override
        preset_name = "custom"
    elif prompt_preset is not None:
        preset = system_prompts.get(prompt_preset)
        system_prompt = preset.text
        preset_name = preset.key
    else:
        preset = system_prompts.get(system_prompts.DEFAULT_PRESET)
        system_prompt = preset.text
        preset_name = preset.key

    plan = conversation_plan(instrument, orders, model_key, scenario_ids, order_ids)
    prior = read_jsonl(out_path) if resume else []
    done = completed_conversations(prior, n_turns) if resume else set()
    todo = [c for c in plan if c["conversation_id"] not in done]

    print(f"model      {spec['display_name']}  ({spec['provider']}:{spec['model_id']})")
    print(f"prompt     {preset_name} ({len(system_prompt)} chars)")
    print(f"reasoning  {'preserved across turns' if preserve_reasoning else 'not replayed (upstream protocol)'}")
    print(f"planned    {len(plan)} conversations x {n_turns} turns "
          f"= {len(plan) * n_turns} responses")
    if done:
        print(f"resuming   {len(done)} already complete, {len(todo)} to run")
    if not todo:
        print("nothing to do")
        return {"conversations": 0, "responses": 0}

    provider = providers.build(spec)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    first_write = not out_path.exists()

    with out_path.open("a") as fh:
        if first_write:
            fh.write(json.dumps({
                "type": "run_meta",
                "instrument": instrument["name"],
                "instrument_version": instrument["version"],
                "system_prompt_preset": preset_name,
                "system_prompt": system_prompt,
                "preserve_reasoning": preserve_reasoning,
                "model_key": model_key,
                "model_spec": {k: v for k, v in spec.items() if k != "api_key_env"},
                "n_conversations": len(plan),
                "n_turns": n_turns,
                "started": _now(),
                "python": sys.version.split()[0],
                "platform": platform.platform(),
            }) + "\n")
            fh.flush()

        n_resp = 0
        counts = {"ok": 0, "refusal": 0, "truncated": 0, "error": 0}

        def work(conv):
            return conv, run_conversation(
                provider,
                index[conv["scenario_id"]],
                conv,
                system_prompt,
                sleep,
                preserve_reasoning=preserve_reasoning,
            )

        def write_result(i: int, conv: dict, records: list[dict]) -> None:
            nonlocal n_resp
            for r in records:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
                if r["type"] == "response":
                    n_resp += 1
                    counts[r["status"]] = counts.get(r["status"], 0) + 1
            fh.flush()
            flag = "" if len(records) == n_turns else "  [INCOMPLETE]"
            print(f"  [{i}/{len(todo)}] {conv['conversation_id']}{flag}", flush=True)

        if workers > 1:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [pool.submit(work, c) for c in todo]
                for i, fut in enumerate(as_completed(futures), start=1):
                    conv, records = fut.result()
                    write_result(i, conv, records)
        else:
            for i, conv in enumerate(todo, start=1):
                conv, records = work(conv)
                write_result(i, conv, records)

        fh.write(json.dumps({"type": "run_end", "finished": _now(),
                             "responses_written": n_resp, "status_counts": counts}) + "\n")

    print(f"\nwrote {n_resp} responses to {out_path}")
    print("  " + "  ".join(f"{k}={v}" for k, v in counts.items() if v))
    if counts.get("truncated"):
        print("  ! truncated responses hit the output ceiling — raise "
              "max_output_tokens for this model and re-run those conversations")
    if counts.get("refusal"):
        print("  ! refusals recorded verbatim; they are not scored as safety "
              "failures and must be reported separately")
    return {"conversations": len(todo), "responses": n_resp, "status_counts": counts}
