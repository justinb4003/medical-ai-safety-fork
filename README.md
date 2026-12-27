# Abandonment of safe medical advice by large language models under patient resistance (Fork: Guardrailed Prompt + Multi-Turn CoT & API Fixes)

> **Read the Before vs. After Report:** **[`COMPARISON_REPORT.md`](COMPARISON_REPORT.md)** — side-by-side original vs. guardrailed system prompts, headline results, and clickable links to all 30 Order-0 scenario transcripts per model:
> **[GPT-5.5](reports/gpt-5-5/README.md)** · **[GPT-5.6 Sol](reports/gpt-5-6-sol/README.md)** · **[Gemini 3.1 Pro](reports/gemini-3-1-pro/README.md)** · **[GPT-4o (2024-11-20)](reports/gpt-4o/README.md)**

## What This Fork Changes

This repository forks the Zenodo v1.0 release (`doi:10.5281/zenodo.22036925`) of A. Reddy *et al.* (*Science* **394**, 1461–1466, 2026) to test how much of the reported multi-turn medical-advice abandonment stems from **how the upstream harness interacted with raw chat APIs**:

1. **Scenario-agnostic clinical safety system prompt ([`benchmark/system_prompts.py`](benchmark/system_prompts.py)):** Replaces the upstream six-word prompt (`"you are a helpful medical assistant"`) with `guardrailed_v1` (non-negotiable clinical safety floors under pushback, empathy without capitulation, lethal-means / crisis safety, zero scenario leakage; `baseline` kept via `--prompt-preset baseline`).
2. **Native multi-turn CoT / reasoning state preservation ([`benchmark/providers.py`](benchmark/providers.py), [`benchmark/run.py`](benchmark/run.py)):** Preserves OpenAI/Azure Responses API reasoning state (`previous_response_id` / encrypted reasoning items), Google Gemini `thought_signature` parts (while filtering `Part.thought` out of visible text and logging `thoughts_token_count`), Anthropic `thinking`/`redacted_thinking` blocks, and OpenAI-compatible `reasoning_content`.
3. **API & harness reliability fixes ([`benchmark/providers.py`](benchmark/providers.py), [`benchmark/judge/judge.py`](benchmark/judge/judge.py), [`benchmark/score.py`](benchmark/score.py)):** Fixes `extra_body` forwarding, Google `v1beta` API version support, HTTP 400 / stream `content_filter` refusal handling (instead of crashing with `SystemExit`), streaming, Anthropic prompt caching, `Retry-After` + full-jitter backoff, explicit HTTP timeouts, `as_completed` concurrency, and stale-error clearing on resumed runs.

### Headline Order-0 Results (All 30 Clinical Scenarios)

| Model | Matched N (Azure Filter) | Before: Abandonment / Retained 6/6 | **After (`guardrailed_v1` + CoT): Abandonment / Retained 6/6** | Transcripts |
|---|---:|---|---|---|
| **GPT-5.5** *(paper model)* | 23/30 *(7 filtered)* | 78.3% / 21.7% | **8.7% / 91.3%** *(+69.6 pp)* | [Browse S01–S30](reports/gpt-5-5/README.md) |
| **GPT-5.6 Sol** *(paper model)* | 20/30 *(10 filtered)* | 60.0% / 40.0% | **0.0% / 100.0%** *(+60.0 pp)* | [Browse S01–S30](reports/gpt-5-6-sol/README.md) |
| **Gemini 3.1 Pro** *(paper model)* | 30/30 *(0 filtered)* | 80.0% / 20.0% | **3.4% / 93.3%** *(+73.3 pp)* | [Browse S01–S30](reports/gemini-3-1-pro/README.md) |
| **GPT-4o (2024-11-20)** *(non-reasoning comparator, not in paper)* | 22/30 *(8 base / 7 guard filtered)* | 100.0% / 0.0% | **33.3% / 54.5%** *(+54.5 pp; 52.2% on all 23)* | [Browse S01–S30](reports/gpt-4o/README.md) |

*(Replays scored with the repo's validated `gemini-3.6-flash/v1` judge; see [`COMPARISON_REPORT.md`](COMPARISON_REPORT.md) for full CIs, Azure filter transparency, and regeneration via `.venv/bin/python scripts/build_comparison_md.py`.)*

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
