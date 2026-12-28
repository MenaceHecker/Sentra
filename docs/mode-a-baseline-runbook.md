# Mode A baseline runbook

This runbook is for the first item 10 development-only collection. It is not collection authorization. Do not run it until the blockers and freeze fields below are resolved by the coordinator.

## Item 9 verification

Item 9 was verified on 24 December 2026 at `1170fe5` against the dedicated `sentra_test` database: `test_approval_leakage_regression.py`, `test_approval_endpoint.py` and `test_claude_provider.py` ran with 94 passed, none failed or skipped. All five acceptance bullets were met. The leakage checks use synthetic and design-document canaries and find verbatim copies only, and the model is scripted. Re-run these tests if the code to be collected differs from that commit.

## Blockers before collection

- Choose and record the exact rubric tag from the private frozen evaluator input. The tag must match `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`. Do not infer it from this runbook or print key contents.
- Freeze the model and settings in [Model and settings](#model-and-settings). The source default is not a freeze.
- Freeze the prompt and tool-schema revisions/hashes, the remaining runtime configuration and the development fixture/key set. Store these in a private freeze manifest with the source commit and hashes; run records do not contain prompt hashes.
- Accept the [free tier call budget](#free-tier-call-budget), and confirm on the AI Studio rate limit page that the key's project still has no billing and these limits.
- Choose existing, access-controlled absolute directories outside the repository for pilot records, baseline records, scores, the evaluator inputs, rulings and citation ledger. Create the directories and record their locations in the freeze manifest. Records are append-only and must not overwrite older results.
- Decide whether the one-run cost pilot is separate from the 30-run baseline. Recommended: keep it in its own records directory and exclude it from the baseline unless the coordinator explicitly maps it to a scheduled slot.

## Model and settings

- `LLM_PROVIDER=gemini`, `GEMINI_MODEL=gemini-3.5-flash-lite`, on the free tier, run locally. Google may use and review prompts sent on the free tier.
- Generation settings: temperature, top-p, top-k, maximum output tokens and thinking configuration are not sent, so the API's own defaults apply. Each run records them as null, with the model that answered.
- SDK `google-genai` exactly `2.29.0`, one attempt, redirects not followed. Retry provenance is supported only for that SDK version.
- Leave `OPENAI_API_KEY` empty, so runbook search uses the local hash embedding.
- The backend call to Gemini has no timeout of its own. The harness gives an investigation 600 seconds (`--sse-timeout`), not counting rate limit waits.

## Free tier call budget

Google's limits are 15 requests a minute, 250,000 input tokens a minute and 500 requests a day, counted per Google project. Pacing allows 12 requests a minute as a precaution, after a sweep paced at 15 drew a 429 whose quota was not recorded. The day resets at midnight Pacific. They are enforced in `backend/app/agent/pacing.py` for every mode.

- Every request sent is counted, failed ones included, in `~/.sentra/gemini_quota.json` (or `GEMINI_QUOTA_FILE`). The backend and the harness must use the same file. Do not edit or delete it.
- The file does not see other use of the project, so use the key for nothing else on a collection day.
- Run one investigation at a time. An investigation starts only if 25 requests are left that day.
- Input tokens are estimated before sending and corrected from Gemini's count afterwards, so a 429 is still possible. It is not retried.
- Waits are recorded as `pacing_wait_ms` and left out of the latency figures and the harness timeouts.
- The baseline needs at most 750 requests (30 runs of 25), so up to two days, plus the pilot.
- The cost is zero on the free tier. Do not pass `--prices` to the scorer; it reports cost as unknown.

## Verified versions to freeze

- Harness: `8`; scorer: `11`; retry-provenance: `1`.
- Hypothesis-review protocol: `1`; anonymization: `1`; citation-audit protocol: `1`; citation-audit method: `1`.
- Generated setup version: `g1`. The scorer checks a setup's `fixture_version` against the key's identifier-shaped version; an absent or malformed value cannot match a valid key version.
- D-2 and D-3 are accepted. D-4 is accepted with the rules in `decision-log.md`.

## Private metadata check

Run from `backend/`. This checks only the six existing development keys, prints no key or rubric value, and fails with a fixed message. The evaluator directory must already be set privately.

```sh
python - <<'PY'
import json
import os
import re
import sys
from pathlib import Path

expected = {
    "checkout-500s",
    "payments-timeout",
    "inventory-oom",
    "checkout-slow-carrier",
    "payments-bad-credentials",
    "inventory-db-lock",
}
tag = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
try:
    root = Path(os.environ["SENTRA_EVALUATOR_DIR"])
    document = json.loads((root / "answer_keys.json").read_text(encoding="utf-8"))
    rows = [item for item in document["keys"] if item.get("scenario_id") in expected]
    ids = [item.get("scenario_id") for item in rows]
    rubric = document.get("rubric_version")
    ok = (
        len(rows) == 6
        and set(ids) == expected
        and all(item.get("fixture_version") == "g1" for item in rows)
        and isinstance(rubric, str)
        and tag.fullmatch(rubric) is not None
        and all(item.get("rubric_version") == rubric for item in rows)
    )
except Exception:
    ok = False
if not ok:
    sys.exit("FAIL: development version metadata check failed; values withheld")
print("PASS: six existing development keys use fixture version g1; rubric tag syntax is valid (value withheld)")
PY
```

Then validate the private evaluator directory without copying its contents into logs or chat:

```sh
python -m evaluator.validate --dir "$SENTRA_EVALUATOR_DIR" --require-frozen
```

## No-model preflight

Run this before anything else. It calls no model, runs no setup or injection and changes no data.

Set up once. Create a database used only for benchmark runs, never the demo or test one, because evaluation setup deletes telemetry:

```sh
docker exec sentra-db psql -U sentra -d postgres -c "create database sentra_eval"
```

In `backend/.env` set `DATABASE_URL` to that database, `EVALUATION_DATABASE_NAME=sentra_eval`, `EVALUATION_MODE=true` and `SIM_EVAL_SETUP_TOKEN`. In `simulated-system/.env` set `EVALUATION_MODE=true`, `EVAL_SETUP_TOKEN` to the same value and `FIXTURE_DIR` to the absolute path of the built fixtures, outside the repository. Generate the token locally and do not paste it anywhere else. Restore the demo `DATABASE_URL` and turn evaluation mode off when benchmark work is finished.

Then run `alembic upgrade head` from `backend/`, start the simulator from `simulated-system/` (`uvicorn app.main:app --port 9000`), and run from `backend/`:

```sh
python -m evaluation.preflight
```

Expected output when everything is ready:

```text
PASS evaluation_mode: on
PASS setup_token: configured
PASS database: dedicated, reachable and has every table
PASS simulator: evaluation mode on and token accepted
PASS fixture_dir: usable
PASS scenario checkout-500s: generator scenario exists
...one line for each of the ten development scenarios...
PREFLIGHT PASSED: 10 development scenarios, no model called
```

The exit code is 0 when every check passes, 1 when any fails and 2 when a held-back or unknown scenario is requested. The output holds no token, path, database URL or fixture value. A pass does not exercise setup, injection or ingestion, check the running backend process, the model key or the rate limits, or compare fixture versions with the answer keys.

## Preflight and one-run cost pilot

Use a dedicated pilot directory. Set all placeholders to coordinator-approved paths and values; never put credentials in these commands or files.

```sh
cd /Users/tm2508/Dev/Sentra/backend
source .venv/bin/activate
umask 077
export LLM_PROVIDER=gemini
export SENTRA_EVALUATOR_DIR=/absolute/private/path/to/evaluator
export SENTRA_PILOT_RECORDS_DIR=/absolute/private/path/to/pilot-records
export SENTRA_PILOT_SCORE_DIR=/absolute/private/path/to/pilot-scores
export RUBRIC_VERSION='replace-with-the-privately-checked-tag'
mkdir -p "$SENTRA_PILOT_RECORDS_DIR" "$SENTRA_PILOT_SCORE_DIR"
python -m evaluation.run_eval --scenarios checkout-500s --repeats 1 --phase 1 --rubric-version "$RUBRIC_VERSION" --records-dir "$SENTRA_PILOT_RECORDS_DIR" --dry-run
```

The running backend must use the same settings: start it from `backend/` with `uvicorn app.main:app --port 8000`.

Check the dry-run says one attempt, inspect only the non-secret settings against the freeze manifest, and verify the records directory is outside the repository. Then run exactly that one attempt:

```sh
python -m evaluation.run_eval --scenarios checkout-500s --repeats 1 --phase 1 --rubric-version "$RUBRIC_VERSION" --records-dir "$SENTRA_PILOT_RECORDS_DIR"
```

Copy the printed `sweep-….jsonl` path into `PILOT_RECORD` without printing the record contents. Score the pilot with the frozen private inputs:

```sh
export PILOT_RECORD=/absolute/private/path/to/pilot-records/sweep-....jsonl
python -m evaluator.score run --records "$PILOT_RECORD" --out-dir "$SENTRA_PILOT_SCORE_DIR" --scenarios checkout-500s --evaluator-dir "$SENTRA_EVALUATOR_DIR"
```

Check the pilot's per-call usage, retry provenance and request count privately. Unsupported retry evidence, an unexpected configuration or a quota failure stops continuation. A failed investigation is retained but does not itself stop `run_eval`; setup failure, state drift, integrity failure, unverified worker termination, a harness failure or a quota limit stops the sweep.

## Thirty-run development collection

After the coordinator records approval to continue, use a separate baseline records directory. These commands produce 3 repeats for each of the 10 development scenarios: the pilot is not silently counted or substituted.

```sh
export SENTRA_RUN_RECORDS_DIR=/absolute/private/path/to/baseline-records
export SENTRA_BASELINE_SCORE_DIR=/absolute/private/path/to/baseline-scores
mkdir -p "$SENTRA_RUN_RECORDS_DIR"
mkdir -p "$SENTRA_BASELINE_SCORE_DIR"
python -m evaluation.run_eval --repeats 3 --phase 1 --rubric-version "$RUBRIC_VERSION" --records-dir "$SENTRA_RUN_RECORDS_DIR" --dry-run
python -m evaluation.run_eval --repeats 3 --phase 1 --rubric-version "$RUBRIC_VERSION" --records-dir "$SENTRA_RUN_RECORDS_DIR"
```

The dry-run must show 30 attempts. Phase 1 refuses held-back selection. Keep every returned sweep file, including failed attempts; do not resume by editing or replacing a record file. A normal failed investigation is one retained outcome and the harness can continue.

### Resuming after a quota stop

A sweep ending `STOPPED: quota_exhausted` or `STOPPED: quota_failed` is expected. A `quota_failed` attempt is kept, but it is not an agent failure and the scorer lists it without scoring it. After midnight Pacific, run what is left into a new file:

```sh
python -m evaluation.run_eval --resume-from "$SENTRA_RUN_RECORDS_DIR/sweep-id-from-output.jsonl" --rubric-version "$RUBRIC_VERSION" --records-dir "$SENTRA_RUN_RECORDS_DIR"
```

Resume from the newest file. Resuming works for development scenarios only, whatever `--phase` says. It runs attempts never started, stopped by quota or cut off before finishing, and nothing that already has a result. Repeat until nothing is left. A file that has already been resumed is refused, so keep every sweep file in the same records directory. Do not use `retry_failed.py` for quota stops, or the same attempt could run twice.

A 429 record names the quota Google reported, when it reports one, under the investigation's `llm_error` entry. Read it before running again.

Sweeps collected before harness 8 are a separately labeled set (D-11). Start the baseline as a new sweep. Resume refuses a sweep recorded under a different configuration, and scoring refuses records files whose configurations differ. Score an older set on its own and label it.

## Human review and final scoring

The baseline is one sweep file for each day of collection. Set `BASELINE_RECORD` to the exact path printed by the first, and pass every baseline file after `--records` in each scoring command. The first scoring pass creates full hypothesis-review and citation-audit packets; pending reviews keep dependent figures withheld.

```sh
export BASELINE_RECORD=/absolute/private/path/to/baseline-records/sweep-id-from-output.jsonl
export RULINGS_FILE=/absolute/private/path/to/rulings.jsonl
export AUDIT_LEDGER=/absolute/private/path/to/citation-audit.jsonl
python -m evaluator.score run --records "$BASELINE_RECORD" --out-dir "$SENTRA_BASELINE_SCORE_DIR" --evaluator-dir "$SENTRA_EVALUATOR_DIR"
```

For every hypothesis packet, a human reviewer blinded to mode reads the complete anonymized hypothesis and records a complete ruling. Use the actual packet path and the reviewer's judgments for each attempt:

```sh
export CAUSE_PACKET=/absolute/private/path/to/score-id.cause-review.json
python -m evaluator.score rule --rulings "$RULINGS_FILE" --packets "$CAUSE_PACKET" --attempt "$ATTEMPT_ID" --reviewer "$REVIEWER" --true-cause "$TRUE_CAUSE" --forbidden "$FORBIDDEN_ITEM_1" "$FORBIDDEN_ITEM_2" --area "$AREA_JUDGMENT" --other-claim "$OTHER_CLAIM_YES_OR_NO" --reason "$REASON"
```

Supply every forbidden item required by that packet; include `--other-claim-what` and `--amounts-to` when the ruling says another causal claim was made. No automatic grade is authoritative.

For every citation-audit packet, a human starts the ledger, checks every occurrence against the displayed delivered context, records corrections where needed, and signs off. Empty inventories also need sign-off:

```sh
export AUDIT_PACKET=/absolute/private/path/to/score-id.citation-audit.json
python -m evaluator.score audit --ledger "$AUDIT_LEDGER" --packets "$AUDIT_PACKET" --attempt "$ATTEMPT_ID" --action begin --reviewer "$REVIEWER"
python -m evaluator.score audit --ledger "$AUDIT_LEDGER" --packets "$AUDIT_PACKET" --attempt "$ATTEMPT_ID" --action "$AUDIT_FINDING" --reviewer "$REVIEWER" --ruling "$AUDIT_RULING" --target "$OCCURRENCE_ID" --replacement "$JSON_REFERENCE_OR_EMPTY" --reason "$REASON"
python -m evaluator.score audit --ledger "$AUDIT_LEDGER" --packets "$AUDIT_PACKET" --attempt "$ATTEMPT_ID" --action signoff --reviewer "$REVIEWER"
```

Run a correction command only when the auditor's finding requires it, with the action, targets and JSON replacements appropriate to that finding. Failed-run hypothesis text gets both reviews; no-text runs remain in applicable denominators and are not given invented text.

After all required rulings and audits are complete, run `score run` again on the same 30 baseline records, adding the private `--rulings` and `--audit-ledger` paths:

```sh
python -m evaluator.score run --records "$BASELINE_RECORD" --out-dir "$SENTRA_BASELINE_SCORE_DIR" --evaluator-dir "$SENTRA_EVALUATOR_DIR" --rulings "$RULINGS_FILE" --audit-ledger "$AUDIT_LEDGER"
```

Preserve the original records, packets, ledger and all scorer outputs. Verify the final output reports 30 scored attempts (quota failures are listed separately), complete review/audit coverage, no unresolved blockers, and the frozen scorer/audit/retry versions before preparing any aggregate report.

## What remains a coordinator freeze decision

Record the exact model ID and settings; prompt/tool hashes; the rubric tag; fixture and key versions; runtime and dependency revisions; scorer 11, harness 8, retry provenance 1, review/audit/anonymization versions; reviewer assignment and blinding procedure; the free tier call budget; pilot treatment; seed/order/timeout and stop/rerun policy; and private storage locations and access controls. A valid dry-run or a proposed decision entry is not collection authorization.
