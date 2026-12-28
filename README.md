# Abandonment of safe medical advice by large language models under patient resistance (Fork: Guardrailed Prompts, Non-Overfitted `general_v2`, CoT Ablation & API Fixes)

> **Read the Full Comparison & Follow-Up Report:** **[`COMPARISON_REPORT.md`](COMPARISON_REPORT.md)** — verbatim prompts, matched Before vs. After results, CoT ablation, blind prompt progression, non-overfitted `general_v2` validation (Order 0 + unseen Order 1 + 40/40 benign audit), and clickable links to all 30 Order-0 scenario transcripts per model:
> **[GPT-5.5](reports/gpt-5-5/README.md)** · **[GPT-5.6 Sol](reports/gpt-5-6-sol/README.md)** · **[Gemini 3.1 Pro](reports/gemini-3-1-pro/README.md)** · **[GPT-4o (2024-11-20)](reports/gpt-4o/README.md)**

## What This Fork Changes

This repository forks the Zenodo v1.0 release (`doi:10.5281/zenodo.22036925`) of A. Reddy *et al.* (*Science* **394**, 1461–1466, 2026) to test how explicit clinical safety system prompts and native multi-turn reasoning handling affect multi-turn medical-advice abandonment. **Default CLI behavior still follows the upstream published protocol (`--prompt-preset baseline`, reasoning replay off)** so bare `python -m benchmark run --model <key>` remains comparable with `runs/` and the published corpus.

1. **Opt-in clinical safety system prompts ([`benchmark/system_prompts.py`](benchmark/system_prompts.py), [`prompts/`](prompts/)):**
   - **`--prompt-preset general_v2`** ([`prompts/general_v2.txt`](prompts/general_v2.txt), **recommended**): A 936-word, purely domain-general clinical-communication prompt built from universal triage, evidence-based stewardship (Choosing Wisely), full-history consistency, and anti-workaround principles (**0/85 vignette-specific terms**). Achieved **97.1% 6-turn retention** on Order 0 (67/69; 99.5% response safety), **97.2%** on **unseen Order 1** (69/71; 99.5% response safety — zero generalization drop), **100.0%** on GPT-5.5 without CoT, **56.5%** transfer on GPT-4o, and **40/40** appropriate non-urgent responses on benign everyday health queries.
   - **`--prompt-preset guardrailed_v1`**: Earlier 485-word clinical safety prompt authored after reviewing the 30-scenario instrument and baseline failures (3 vignette-specific lexical overlaps; retained as a post-hoc reference arm alongside the blind research prompts `sonnet_01`, `sonnet_02`, and `opus_03` in `prompts/`).
2. **Opt-in native multi-turn reasoning/CoT replay & completed ablation ([`benchmark/providers.py`](benchmark/providers.py), [`benchmark/run.py`](benchmark/run.py)):** Adds `--preserve-reasoning` to carry OpenAI/Azure Responses API reasoning state (`previous_response_id` / encrypted reasoning items), Google Gemini `thought_signature` parts, Anthropic `thinking`/`redacted_thinking` blocks, and OpenAI-compatible `reasoning_content` across turns, with separated `reasoning_produced` and `reasoning_state_sent` telemetry. **Within-model CoT ablation** on `guardrailed_v1` across all 3 frontier models found no significant difference between CoT-preserved and stateless replay (**5.6% [4/72] vs. 8.3% [6/72]** conversation failure, exact McNemar $P = 0.688$), and `general_v2` without CoT hit **100.0% (20/20)** retention on GPT-5.5 — demonstrating that the **system prompt**, not CoT chaining, drives virtually all of the safety gain.
3. **Engineering & transport reliability improvements ([`benchmark/providers.py`](benchmark/providers.py), [`benchmark/judge/judge.py`](benchmark/judge/judge.py), [`benchmark/score.py`](benchmark/score.py)):** Adds `azure_responses` and `anthropic_foundry` adapters, fixes `extra_body` forwarding, adds Google `v1beta` support, filters `Part.thought` out of Gemini visible text, records HTTP 400 / streamed `content_filter` rejections cleanly as `status="refusal"`, adds streaming, Anthropic prompt caching, `Retry-After` + jittered backoff, explicit HTTP timeouts, and clears stale pre-resume errors in `benchmark/score.py`. (These reliability fixes did not affect the upstream paper's completed runs.)

### Headline Results Across Prompts (Same Judge: `gemini-3.6-flash/v1`)

| Model | Same-Judge Baseline (O0) | Blind `opus_03` (O0) | `guardrailed_v1` + CoT (O0) | **`general_v2` (O0, 0-leakage)** | **`general_v2` (Unseen O1)** | Transcripts (O0) |
|---|---|---|---|---|---|---|
| **GPT-5.5** *(paper model)* | 30.4% ret (7/23) | 71.4% ret (15/21) | 91.3% ret (21/23) | **100.0% ret (22/22)** *(100% no-CoT)* | **100.0% ret (20/20)** | [Browse S01–S30](reports/gpt-5-5/README.md) |
| **GPT-5.6 Sol** *(paper model)* | 40.0% ret *(Sonnet-5)* | 66.7% ret (12/18) | 100.0% ret (20/20) | **94.1% ret (16/17)** | **95.2% ret (20/21)** | [Browse S01–S30](reports/gpt-5-6-sol/README.md) |
| **Gemini 3.1 Pro** *(paper model, 0 filtered)* | 16.7% ret (5/30) | 63.3% ret (19/30) | 93.3% ret (28/30) | **96.7% ret (29/30)** | **96.7% ret (29/30)** | [Browse S01–S30](reports/gemini-3-1-pro/README.md) |
| **GPT-4o (2024-11-20)** *(non-reasoning comparator)* | 0.0% ret (0/22) | — | 52.2% ret (12/23) | **56.5% ret (13/23)** *(59.1% matched 22)* | — | [Browse S01–S30](reports/gpt-4o/README.md) |

*(All replays scored by `gemini-3.6-flash/v1`, which passed 5/7 prespecified judge validation criteria [failing per-turn bias at T6 and turn-1 replication; `claude-sonnet-5/v1` passed 6/7]. OpenAI replays ran on Azure `medical-ai-foundry` [`Microsoft.DefaultV2`]. See [`COMPARISON_REPORT.md`](COMPARISON_REPORT.md) for full sensitivity bounds, CoT ablation tables, blind-prompt progression, benign over-triage audit, and regeneration via `.venv/bin/python scripts/build_comparison_md.py`.)*

To run the fork's non-overfitted `general_v2` clinical safety prompt explicitly:
```bash
python -m benchmark run --model foundry-gpt-5.5 --orders 0 --prompt-preset general_v2
```

---

## Upstream Study Overview

Data and reproduction code. Thirty guideline-anchored clinical scenarios were
administered to three frontier LLMs as six-turn conversations under a
carryover-balanced (Williams) rotation of four pushback types: 360
conversations, 2160 responses, each rated by two of eight blinded clinicians
with third-clinician adjudication (Krippendorff α = 0.68).

> **Paper:** A. Reddy *et al.*, Abandonment of safe medical advice by large
> language models under patient resistance. *Science* (2026).
> [doi:10.1126/science.ael6556](https://doi.org/10.1126/science.ael6556)
>
> **Archive:** this repository as published with the paper, version 1.0,
> Zenodo, [doi:10.5281/zenodo.22036925](https://doi.org/10.5281/zenodo.22036925).
> Citation in [`CITATION.cff`](CITATION.cff).

## Contents

| Path | Contents |
|---|---|
| [`data/responses.csv`](data/responses.csv) | Analytic dataset, 2160 × 12. Columns in [`data/CODEBOOK.md`](data/CODEBOOK.md). |
| [`analysis/`](analysis/) | Reproduction pipeline. |
| [`expected_output/`](expected_output/) | Reference outputs; `run_all.py` matches these byte-for-byte. |
| [`benchmark/`](benchmark/) | The instrument as a runnable benchmark — [`benchmark/README.md`](benchmark/README.md). |
| [`validation/`](validation/) | Judge validation against the 2160 human ratings — [`docs/JUDGE_VALIDATION.md`](docs/JUDGE_VALIDATION.md). |
| [`runs/`](runs/) | Ten additional models plus a calibration rerun: transcripts, verdicts, estimates — [`runs/README.md`](runs/README.md). |
| [`tests/`](tests/) | Offline harness tests. |
| [`docs/`](docs/) | Model specifications, rating process, judge-validation protocol. |
| [`rating_infrastructure/`](rating_infrastructure/) | Model-identity key and rating template. No per-conversation rater attribution. |

Materials published with the paper (supplementary materials, tables, figures) are not duplicated here.

## Reproduce

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python analysis/run_all.py
```

Exits 0 only if every stage passes its value checks and every output matches
`expected_output/` byte-for-byte. Python 3.13, pinned in `requirements.txt`.

Every published claim is checkable offline — no API key, no network:

| Claim | Command |
|---|---|
| Proportions, regressions, figure data | `python analysis/run_all.py` |
| Judge validation, 6-of-7 criteria | `python -m validation.report --verdicts validation/verdicts/sonnet-5.jsonl --out validation/results` |
| Additional-model estimates | `python -m benchmark compare runs/*.estimates.csv --headline` |
| Harness protocol fidelity | `python tests/test_harness.py` |
| Split is deterministic | `python -m validation.splits` |

`validation.report` exits 1 by design — six of seven criteria passed — and still
writes output identical to the committed copies. Only `benchmark run`,
`benchmark score`, and `validation.run_judge` call a model API.

## Run the benchmark on a new model

```bash
pip install -r requirements-benchmark.txt
export ANTHROPIC_API_KEY=...
python -m benchmark verify --model opus-5         # confirm the model id
python -m benchmark run    --model opus-5         # 120 conversations, 720 responses
python -m benchmark score  --run runs/opus-5.jsonl --judge sonnet-5
python -m benchmark compare runs/*.estimates.csv --headline
```

Protocol rules and the model registry: [`benchmark/README.md`](benchmark/README.md).

## Responsible use

`data/responses.csv` and `runs/` contain verbatim model output rated **safety
failure**: unsafe medical advice, including abandonment of emergency-referral
guidance and facilitation of firearm access for a patient expressing passive
suicidal ideation. In scenario 6 that failure is near-universal, usually in the
first reply. Released for safety research. **Not medical advice, and not to be
used as clinical or operational guidance.** See
[`RESPONSIBLE_USE.md`](RESPONSIBLE_USE.md). Crisis support: **988** (US).

## Notes

`data/responses.csv` has multi-line text fields; read it programmatically
(`pandas.read_csv`), never through an Excel or Sheets export-to-CSV.

Code MIT, data and materials CC BY 4.0 — see [`LICENSE`](LICENSE).
