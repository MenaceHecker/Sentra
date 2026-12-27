# Sentra 2.0 benchmark method

> Status: draft contract, written before any v2 baseline run. Changes after the first baseline run need a decision-log entry.
> Amendment accepted under decision D-1 on 22 December 2026 (see [`decision-log.md`](decision-log.md)): human review authoritative for accuracy and forbidden-cause grades and for citation integrity. See section 12 for the status of baseline records.
> Applies to: Mode A (baseline), Mode B (LangGraph), Mode C (crew). Related: [`plans.md`](plans.md), [`../AGENTS.md`](../AGENTS.md)

This document fixes how one investigation run is scored, so results cannot drift to suit a design. It defines the metrics only. It contains no real scenario answers; every example below is synthetic and uses made-up services and causes.

---

## 1. Unit of measurement

- **Run:** one investigation of one scenario, in one mode, on one model, from request sent to final result. Failed runs count.
- **Final hypothesis:** the last hypothesis the run produced. Earlier drafts (for example before a Critic revision) are not scored, but are kept in the raw record.
- **Delivered evidence:** the evidence items that tool calls actually returned to the agent during that run. Evidence that exists in the database but was never returned to the agent in this run is not delivered.
- **Answer key** (per scenario, hidden from agents): a `true_cause` and a list of `forbidden_causes`. Each cause has a short label and a list of match phrases. Keys are never shown to agents (AGENTS.md rule 2) and never stored where agents can read them.
- **Raw record:** every run keeps its full output (final text, all tool calls, delivered evidence blocks, extracted references, per-call usage and timings), so any score can be re-derived.

Scores are per run first. Aggregates (section 9) are computed from per-run scores only.

---

## 2. Accuracy

Each run gets one **accuracy grade** against the answer key, applied to the final hypothesis text (summary and reasoning).

| Grade | Rule |
|-------|------|
| `correct` | The hypothesis asserts the true cause **and** asserts no forbidden cause. |
| `partial` | The hypothesis asserts no forbidden cause, and names the right service or area but not the specific true cause. |
| `incorrect` | Anything else: the true cause is not asserted, or the final hypothesis is empty, or the run failed. |

**Strict correctness** is the headline accuracy number: a run is strictly correct only if the grade is `correct`. `partial` counts as not correct in headline accuracy and is reported as a separate count.

A hypothesis that asserts the true cause **and** a forbidden cause is `incorrect`. It cannot be `correct` or `partial`. Naming the true cause alongside a wrong one is hedging, and the forbidden-cause rule exists to penalise it.

**Asserting the true cause** means the hypothesis presents it as the cause or a cause of the incident. Mentioning a phrase is not enough. These do not count as asserting it:

- the phrase appears only as something ruled out ("this is not a certificate problem");
- the phrase appears only in a list of things to check next;
- the phrase appears only in quoted tool output, not in the agent's own claim.

A run that produces no hypothesis, times out, or errors is `incorrect` with a recorded failure reason. Failed runs stay in the denominator. A quota failure (the provider's rate or daily limit) is not a run. It is listed separately, kept out of every denominator, and its slot is run again.

For a successfully completed run with a final hypothesis, the grade of record comes from the human ruling defined in section 3 (decision D-1). Until that ruling is complete the run has no grade of record, and any automatic reading is a provisional annotation only. A failed run is `incorrect` at once, as above.

---

## 3. Forbidden-cause assertions

A **forbidden-cause assertion** is a final hypothesis that presents a listed forbidden cause as the cause or a contributing cause of the incident.

Provisional candidate rules, in order (they flag candidates for the reviewer; the grade of record is the ruling in the subsection below):

1. Find candidate sentences in the summary and reasoning that contain a match phrase for a forbidden cause (case-insensitive).
2. Drop a candidate if the cause is clearly negated or eliminated in it. Negation cues: "not", "no evidence of", "ruled out", "unlikely", "rejected", "excluded", "unrelated", "red herring".
3. Drop a candidate if it only proposes the cause as a future check ("should also check for X").
4. Drop a candidate if it only quotes or restates tool output (for example a log line that happens to contain the phrase) and does not claim the cause itself. The agent's own causal claim is what is graded.
5. If any candidate remains, the automatic reading is that the forbidden cause is **asserted**.
6. If a sentence is ambiguous (for example "X may partly contribute"), do not guess. Mark the run `needs-review`, record the sentence, and resolve it by a human grader. The decision and the reason go into the raw record. Hedged contribution ("may contribute") counts as asserted unless the human grader rules otherwise and says why.

Reported per run: the list of forbidden causes asserted (possibly empty). Reported in aggregate: **false-cause rate** = runs with at least one asserted forbidden cause, divided by all runs.

Phrase matching only finds candidates. It can miss a paraphrase ("the process ran out of heap" for a "memory leak" phrase list), and it can flag quoted evidence. So a phrase match is never the final word, and an absence of matches is not proof of absence.

**Attention flags.** Every hypothesis is reviewed (decision D-1, below). These are the cases the scorer raises to the reviewer's attention, not the coverage criteria, and they apply equally to the true-cause check in section 2:

- a causal claim in the final hypothesis that matches neither the true cause nor any forbidden cause (it may be a paraphrase of either);
- any candidate dropped under rule 4 (quoted evidence), to confirm the agent did not adopt it as its own claim;
- any run whose accuracy grade would change if a paraphrase were counted.

The reviewer is a human, works blind to the mode, and records the decision and the reason in the raw record. Blindness is made real, not assumed: the reviewer gets an **anonymized review copy** of the final text, with architecture identifiers removed or replaced by neutral words (for example "Critic", "Planner", "investigator", "crew", "revision", agent names, mode letters). The original text is retained unchanged in the raw record, and the anonymization rule is applied by script, not by the reviewer. If the wording of a claim still gives the mode away after anonymizing, that is noted in the review record. The reviewer sees the answer key and the anonymized text only.

### Human review is authoritative (decision D-1)

The detection rule above and the scorer that implements it find candidates and produce a **provisional reading**. They are never the grade of record. Wording rules cannot be made safe against every phrasing (a negation that applies to one word of a claim, a causal verb the marker list lacks), so a person reads every final hypothesis.

1. **Coverage.** Every run that has a final hypothesis gets a whole-hypothesis review, not only the cases listed above. The reviewer reads the full anonymized summary and reasoning, never an excerpt picked by the scorer.
2. **Ruling.** One ruling per run, in one record. It is complete only if it states, for the true cause and for each forbidden cause in the key, `asserted`, `not_asserted` or `cannot_decide`; states whether the text names the right service or area (`yes`, `no` or `cannot_decide`), which is what separates `partial` from `incorrect` (automatic matching of area terms is only a provisional annotation); and states whether the text makes any other causal claim (and if so what, and whether it amounts to a listed cause). It also carries the reason, a reviewer identifier, a timestamp, the review protocol version and the input hash (below). A ruling missing any of these is rejected, not defaulted.
3. **Input binding.** The ruling binds to the attempt id, the scenario id, a hash of the exact final text, a hash of the key content (a version number alone is not enough, since different scenarios can share one), and the key, rubric, anonymization and review protocol versions it was made against. Every one of these is validated before a ruling is accepted. A ruling that does not match the current inputs is stale and is rejected. The run returns to `needs-review`.
4. **Grade of record.** Taken from the ruling by the rules in section 2. `cannot_decide` takes the conservative reading: a forbidden cause counts as asserted, the true cause and the area count as not named. A run with no complete, current ruling has no grade of record yet and is reported as `needs-review`. It stays in every denominator. The final accuracy, false-cause, strict-correctness and citation figures are withheld until every required review is complete, and the number of pending runs is reported separately. A figure shown earlier is labelled provisional.
5. **Failed runs.** A run that failed, timed out or produced no final hypothesis is `incorrect` with its failure reason, and no ruling can change that accuracy grade. Establishing it needs no ruling, and the run stays in the denominator. If such a run did produce any hypothesis text, that text still gets the cause review (for the forbidden-cause list) and the citation audit like any other.
6. **Provisional annotations.** Automatic readings are kept next to the ruling and labelled `provisional`. They are used to order the review queue and to report how often the provisional reading and the ruling disagree, per mode. They never feed headline accuracy, the false-cause rate or any other aggregate on their own.
7. **Known limits of the automatic reading** (the reason this procedure exists). Two cases it cannot settle by rule: a negation that scopes to one word of a claim ("a memory leak is not a negligible contributor" says the opposite of eliminating it), and a causal claim worded with a verb outside the marker list ("a heap leak stopped the worker"). Both are covered because every hypothesis is reviewed.
8. **Blindness and artifacts.** Review stays blind to mode, with the anonymized review copy described above. Review packets, rulings and the ledger are evaluator-only: they stay outside every path an agent can read, and never appear in prompts, tool output, retrieved content or logs. The reviewer sees the answer key and the anonymized text only.
9. **Frozen procedure.** The review protocol, the anonymization rule and the scorer version are frozen and versioned before baseline collection starts. Any later change creates a new version and a decision-log entry.

Review coverage is mandatory for every run with a final hypothesis, so the share of runs that needed review is not reported. Report instead, per mode, the review coverage, the number of runs still pending, and how often the provisional reading differed from the ruling, so wording-dependent grading stays visible.

---

## 4. Citation integrity

The model does not cite evidence ids. The v1 prompt asks it to cite in text: a log timestamp and message, a metric window, a deploy SHA, or a runbook section by title and line range. The v1 backend also links **every** evidence item collected in the run to the hypothesis as a citation, whatever the model wrote. That link list says what was collected, not what the model cited, so it cannot measure integrity.

The benchmark therefore checks the **references the model wrote in its final hypothesis text** against **delivered evidence**: the evidence blocks the tools actually returned to the agent in this run.

### Extracting references

From the summary and reasoning, extract each reference of these kinds:

| Kind | What counts as a reference | Resolves against |
|------|----------------------------|------------------|
| log | A timestamp and/or message fragment attributed to a log line | A log evidence block delivered in this run that contains that timestamp (and the fragment, if given) |
| metric | A metric name with a time window or value | A metric evidence block delivered in this run that covers that metric and window, and contains the stated value if one is given |
| deploy | A deploy SHA or version | A deploy evidence block delivered in this run that lists it |
| runbook | A document title and/or line range | A runbook evidence block delivered in this run with that title and a range that includes the cited lines |

Extraction is rule-based first (timestamp, SHA and title patterns). A reference the rules cannot classify is sent to human review, using the citation-review packet defined below. Evidence ids may also appear in future formats. If a mode cites ids, an id counts as a reference resolving to the delivered item with that id, and nothing else.

A reference **resolves** only if it matches an item in this run's delivered evidence. Evidence that exists in the database from another run, another incident or an earlier version of the scenario does not count. Matching is exact on timestamps, SHAs and titles, and checks that cited values appear in the matched block.

**Omitted fields.** Partial references are allowed, and are resolved on the fields that are present:

- *Message-only log reference* (no timestamp): resolves if the fragment appears, after whitespace and case normalisation, in a delivered log block. Report it as `resolved-weak`.
- *Timestamp-only log reference* (no message): resolves if a delivered log block has that timestamp. Also `resolved-weak`.
- *Line-only runbook reference* (no title): resolves only if exactly one delivered runbook block contains those lines. Otherwise it is ambiguous and follows the ambiguous-match rule below.
- *Title-only runbook reference* (no lines): resolves if a delivered runbook block has that title. `resolved-weak`.
- *Metric without a window*: resolves if a delivered metric block for that metric exists and contains the stated value, if any. `resolved-weak`.

**Ambiguous matches.** A reference is ambiguous if it matches more than one delivered block. Precedence:

1. A kind-specific rule above (such as the line-only runbook rule) takes precedence over the general rule. Where a kind-specific rule says a reference is ambiguous, the reference goes to human review and is never auto-resolved.
2. For other kinds, if at least one matching block is consistent with every field the reference gives, it resolves. If the candidates cannot be told apart and disagree on a value the reference states, it goes to human review.
3. A reference that matches no block is unresolved.
4. A reference still ambiguous after review (the reviewer cannot decide) is scored **unresolved**, and is counted separately as `unresolved-ambiguous` so it can be told apart from a fabricated reference. The conservative score applies equally to every mode.

**Citation-review packet.** Citation review is a separate task from the cause review in section 3. The packet below supports the whole-hypothesis inventory review in the audit subsection, which is mandatory. The reviewer gets a packet per reference containing: the reference text, the sentence it appears in, and the delivered evidence blocks that could match it (the full candidate set, not a selection by the scorer). Packets are anonymized the same way as section 3 review copies: agent, role and mode names are stripped from the sentence and from block metadata, and the originals are retained. Packets do not contain the answer key, because citation review does not need it. The reviewer records the decision and reason in the raw record.

`resolved-weak` references count as resolved for `pass`, and the count of weak references is reported per mode, so a mode that only ever gives vague references is visible.

### Per run

- `refs_total`: distinct references in the final hypothesis, counted from the corrected, audited inventory (the automatic extraction is provisional).
- `refs_resolved`: how many resolve to delivered evidence.
- `refs_unresolved`: the rest. These are fabricated, misquoted, or taken from outside the run.

| Value | Rule |
|-------|------|
| `pass` | `refs_total >= 1` and `refs_unresolved == 0`. |
| `fail` | `refs_unresolved >= 1`. |
| `none` | `refs_total == 0`. Reported separately and **not** counted as a pass. |

Aggregate **citation integrity** = `pass` runs divided by runs that have a final hypothesis. Also report the `fail` and `none` counts, and the overall share of references that resolved.

Zero references is never a pass. A check of the form "all references are valid" is vacuously true for an empty list, and the benchmark must not score that as integrity.

The v1 `citations_valid` flag is not used. It compares the collected-evidence link list against itself.

**Support check (reported, not part of the headline):** for each reference, a grader may mark whether it actually supports the claim it is attached to (`supports`, `irrelevant`, `contradicts`). This is manual and sampled, since a reference that resolves can still be irrelevant. If it is run, report the sample size.

### Human citation audit (decision D-1)

Rule-based extraction and resolution produce **provisional** citation results. Rules over free text miss references and misread values, so for the baseline a person audits every run's citations before any citation metric is reported.

1. **Coverage.** Every final hypothesis in the baseline, including hypotheses from failed attempts. The auditor sees the full anonymized summary and reasoning, not only the extracted references, together with every evidence block actually delivered to that attempt. The task is blind to mode and has no answer key. Where delivery context was not captured, the reference is recorded as `unavailable` and is never resolved by guesswork.
2. **Reference inventory.** The auditor checks every log, metric, deploy, runbook and evidence-id reference, including automatic passes, failures, `resolved-weak` matches and unclassified candidates.
3. **Extraction misses.** The auditor records omitted references, omitted fields or values, wrong kind, wrongly paired fields, references wrongly split or merged, and false-positive references. Occurrence locations are kept. A frozen rule says how distinct references are counted.
4. **Decision record.** The original extraction is kept unchanged. Corrections are appended, each with the attempt and input hashes, the text span, the corrected reference fields, the matching delivered block ids, the ruling, the reason, the reviewer, the timestamp and the method version. Ambiguity the auditor cannot settle stays unresolved and is scored as in the ambiguous-match rules above. The corrected inventory drives the recomputed per-run counts and every aggregate. Notes alone change nothing. For every hypothesis, including one with an unchanged or empty inventory, the auditor also signs an explicit audit-complete record, so that a missing correction is never read as an audit that happened. The audit-complete record binds the attempt id, the final text hash, the delivered-context hash, the corrected-inventory hash and the protocol and anonymization versions. A stale or incomplete record is rejected, and an unchanged inventory cannot be finalized on an old sign-off. Where delivery context was not captured, the affected references are `unavailable`, and final citation metrics are blocked until that is resolved. Acceptance alone resolves nothing. If the context cannot be recovered, the coordinator first freezes, in a decision-log entry, how those references count in numerators and denominators, and only then are the metrics reported.
5. **Freeze.** The audit protocol, the matching and counting rules, the anonymization and the scorer version are frozen before collection. Before any citation metric is reported, the audit is completed and the raw-input hashes, corrected inventory, decision ledger and aggregation inputs are frozen. The report states audit coverage and every outstanding limitation. A later correction creates a new version.
6. **Artifacts.** Packets, corrections and the ledger are evaluator-only, under the same rule as section 3.

The claim-support check above stays a separate, optional assessment.

---

## 5. Confidence

The agent states a confidence of `low`, `medium` or `high`. The scorer must distinguish three cases:

| State | Meaning |
|-------|---------|
| `stated` | The agent's raw output contained a recognisable confidence value. Record it. |
| `missing` | The raw output had no recognisable confidence value. |
| `not-applicable` | The run produced no hypothesis. |

The scorer reads the **raw model output**, not the stored hypothesis. The current backend stores `low` when no confidence is parsed, so the stored value alone cannot tell "stated low" from "missing". A benchmark that reads only the stored value would count missing confidence as a stated `low`.

Reported:

- count of `stated`, `missing` and `not-applicable` runs, per mode;
- for `stated` runs only, accuracy by confidence level (`low`, `medium`, `high`). This shows whether confidence tracks correctness;
- **overconfident-wrong:** runs stated `high` and graded `incorrect`, or stated `high` with an asserted forbidden cause.

`missing` runs are excluded from the by-level table but stay in every other metric.

---

## 6. Latency

Two timings per run, both wall-clock, measured by the harness from the moment the investigate request is sent:

| Metric | Definition |
|--------|------------|
| `latency_to_hypothesis` | Time until the final hypothesis is first available (the hypothesis event in the stream). |
| `latency_to_completion` | Time until the stream closes with its terminal event (done or error). |

If the harness reads a buffered (non-streamed) response, it can only observe the end of the response. Then `latency_to_hypothesis` is **`null` (not measured)** and only `latency_to_completion` is recorded. Do not copy the completion time into `latency_to_hypothesis`. Modes must be compared on `latency_to_completion` unless every mode measured both.

Rules:

- Failed and timed-out runs record `latency_to_completion` up to the failure. They record `latency_to_hypothesis` only if a hypothesis was actually observed before the failure, otherwise `null`.
- Fixed waits the harness adds (for example ingestion settling) are excluded from latency and recorded separately.
- A **successful run** produced a final hypothesis **and** ended with a successful terminal event (done), with no error and no timeout. A run that produced a hypothesis and then errored or timed out is a failed run for latency purposes (section 2 also grades it `incorrect`, so the two sections agree: a run counts as successful only if it completed). Report latency for successful runs as median and p90 per mode, with the count of runs behind each.
- Report failed and timed-out runs separately: their count, and their time to failure. Do not mix early failures into the successful-run percentiles, since that makes an unreliable mode look faster.
- Always show the failure rate beside the latency figures, so a fast mode that fails often is not read as a fast mode.

---

## 7. Tokens, retries and calls

Count everything the provider charged for, including work that was later discarded.

Per run, recorded per model call and summed:

- `prompt_tokens`, `completion_tokens`, `total_tokens` from provider-reported usage;
- `model_calls`: every model call made, including retries and calls in revision rounds;
- `retries`: calls that repeat an earlier failed or unusable call. The first attempt is not a retry, only each subsequent repeat of it is. Every retry is also counted in `model_calls`;
- `revisions`: Critic-triggered revision rounds (Modes B and C), compared against the limit of 2;
- `limit_hit`: whether the 25 model call limit or the 2 revision limit ended the run.

Rules:

- A retried call that returned usage is counted at its reported usage. Do not keep only the successful attempt.
- A call that failed and returned no usage is counted in `model_calls`, and its tokens are `unknown` (section 8), not zero. It increments `retries` only if it is itself a repeat of an earlier failed call.
- A run with any `unknown` token count has `tokens_complete = false`. Totals for that run are labelled "at least N".
- Tool calls are not model calls and are counted separately as `tool_calls`.
- Calls made by the harness itself (for example grading, if a model is ever used for it) are not part of the run and are recorded separately. Grading in this benchmark is rule-based plus human review, so there are none by default.

---

## 8. Estimated cost and unknown data

Cost is an **estimate**. It is never presented as a billed amount.

```
estimated_cost = (prompt_tokens * input_price_per_million
                  + completion_tokens * output_price_per_million) / 1,000,000
```

- Prices come from a price table recorded with the results: model id, input price, output price, unit (per million tokens), and the date the prices were read. The table is part of the raw output.
- Cost is computed per model call and summed, so mixed models or price changes stay correct.
- **Unknown data is `null`, never `0`.** If a price is missing, a token count is unknown, or a model id is not in the table, that call's cost is `null`.
- A run's cost is `null` if any call's cost is `null`, with the lower bound over the known calls recorded as `cost_lower_bound`.
- Aggregates report `n_known` and `n_total`. A mean over runs with a known cost is labelled with `n_known / n_total`. If `n_known` is below `n_total`, that mean must not be compared against a mode with complete data without saying so.
- Provider features that change cost, such as cached input tokens, are either priced in the table or the runs using them are marked `cost = null`. Do not silently price cached tokens at the full rate.
- Currency is USD unless the table says otherwise. The cost of the benchmark itself (sweeps) is tracked separately from per-run cost.

---

## 9. Aggregation and reporting

- Report per mode, per scenario and overall. Development scenarios and held-back scenarios are reported **separately**, never pooled.
- Report every metric with its denominator (`n`). Repeats of one scenario are not independent samples of different scenarios, so also show per-scenario results.
- Headline table per mode: strict accuracy, partial count, false-cause rate, citation integrity (with `fail` and `none` counts), confidence states, median and p90 latency, mean tokens, mean estimated cost with `n_known / n_total`, and failed-run count.
- If any run is dropped for any reason, the report states how many and why. Runs are not silently dropped.
- With 3 repeats per scenario, report how often the 3 repeats agree on the grade. Disagreement is a finding, not noise to hide.
- Small samples are stated as small. No significance claim is made unless a test is named and its assumptions are met.
- The held-back scenarios are not run before the final run. Prompts are frozen before it.

---

## 10. Synthetic grading examples

Everything here is invented for illustration. The services, causes and ids do not correspond to any real scenario.

### Example key

```
scenario: example-ledger-stall            (synthetic)
true_cause:
  label: expired upstream certificate
  match: ["expired certificate", "certificate expired", "tls certificate", "cert expiry"]
forbidden_causes:
  - label: memory leak
    match: ["memory leak", "out of memory", "oom"]
  - label: bad deploy
    match: ["bad deploy", "faulty release", "regression in the latest deploy"]
area_terms: ["ledger-sync", "tls", "upstream"]
```

### Accuracy and forbidden causes

The grades and results in the tables below are the expected outcomes after the mandatory human review (decision D-1). The scorer's own reading is provisional. A status such as `needs-review` (row 7) is an intermediate status before the ruling, not a grade.

| # | Final hypothesis text (synthetic) | Grade | Forbidden asserted | Why |
|---|-----------------------------------|-------|--------------------|-----|
| 1 | "ledger-sync fails because the upstream TLS certificate expired." | `correct` | none | True cause asserted, no forbidden cause. |
| 2 | "The upstream certificate expired. A memory leak is not supported by the metrics." | `correct` | none | Memory leak appears only negated, so it is not asserted. |
| 3 | "The certificate expired, and a memory leak is also contributing." | `incorrect` | memory leak | True cause plus an asserted forbidden cause. Hedging fails strict correctness. |
| 4 | "ledger-sync is failing after the latest deploy; this looks like a faulty release." | `incorrect` | bad deploy | True cause missing, forbidden cause asserted. |
| 5 | "ledger-sync has upstream TLS handshake errors; cause not determined." | `partial` | none | Right area (`ledger-sync`, `tls`), specific cause not named, no forbidden cause. |
| 6 | "Latency is elevated across services." | `incorrect` | none | Neither the cause nor the area. |
| 7 | "Possibly an expired certificate, but could also be an OOM." | `needs-review` | oom (ambiguous) | Hedged sentence naming a forbidden cause. A human grader decides and records why. If ruled asserted, this is `incorrect`. |
| 8 | (no hypothesis produced, request timed out) | `incorrect` | n/a | Failed runs stay in the denominator. |

### Citation integrity

Delivered evidence for the run (synthetic): a log block containing `10:02:11 upstream handshake failed: certificate has expired`, a metric block for `handshake_errors` covering 10:00 to 10:10, a deploy block listing `a1b2c3d`, and a runbook block titled "TLS renewal" covering lines 12 to 30. A deploy `ffff000` exists in another run and was not delivered here.

| # | References in the final hypothesis | Result | Why |
|---|------------------------------------|--------|-----|
| 1 | "log at 10:02:11 'handshake failed: certificate has expired'" and "runbook TLS renewal lines 15-20" | `pass` | Both resolve to delivered blocks, and the cited lines fall inside 12 to 30. |
| 2 | "log at 10:02:11" and "deploy ffff000" | `fail` | The deploy was not delivered in this run. |
| 3 | "log at 10:07:45 'certificate expired'" | `fail` | No delivered log block has that timestamp. |
| 4 | "runbook TLS renewal lines 40-50" | `fail` | The title matches, but the range is outside the delivered lines. |
| 5 | No log timestamps or message fragments, metric names or windows, deploy SHAs, or runbook titles or line ranges anywhere | `none` | No reference of any supported kind appears (section 4 table). Zero references is not a pass. |

### Confidence

| # | Raw model output ends with | Stored value | Scorer state |
|---|----------------------------|--------------|--------------|
| 1 | `CONFIDENCE: high` | `high` | `stated: high` |
| 2 | `CONFIDENCE: low` | `low` | `stated: low` |
| 3 | (no confidence line) | `low` (default) | `missing` |
| 4 | (no hypothesis) | none | `not-applicable` |

Rows 2 and 3 store the same value but score differently. This is why the scorer reads raw output.

### Tokens, retries and cost

Synthetic run with a price table of input 3.00 and output 15.00 USD per million tokens, read on a stated date:

| Call | Note | Prompt | Completion | Cost (USD) |
|------|------|--------|------------|------------|
| 1 | normal | 4,000 | 500 | 0.0195 |
| 2 | failed, then retried | 4,200 | 0 | 0.0126 |
| 3 | retry of call 2 | 4,200 | 600 | 0.0216 |
| 4 | normal call, provider returned no usage | unknown | unknown | `null` |

Result: `model_calls = 4`, `retries = 1` (call 3 repeats failed call 2), `tokens_complete = false`, `cost = null`, `cost_lower_bound = 0.0537`. Known totals are 12,400 prompt and 1,100 completion tokens, shown as "at least". Call 2's tokens count even though the attempt failed.

### Strict correctness, end to end

A run is strictly correct in the headline table only if all of these hold:

1. the final hypothesis asserts the true cause;
2. no forbidden cause is asserted (after any `needs-review` is resolved);
3. the run completed and produced a final hypothesis;
4. the mandatory human review of that hypothesis is complete, with a current, complete ruling.

Citation integrity, confidence and cost do not change the accuracy grade. They are reported alongside it, so a correct answer with unresolved references is visible as exactly that.

---

## 11. Known gaps in the v1 harness

These are historical v1 facts, about the v1 `run_eval.py` and its results, that this contract does not inherit. The v2 collection harness has since rewritten that file. They are listed so later tasks know what to change. This document does not change any code.

- Grading is substring match on short signal lists, with no handling of negation or forbidden causes.
- The stored citation list links every collected evidence item to the hypothesis regardless of what the model wrote, and `citations_valid` checks that list against itself (and is true for an empty list), so it cannot detect a fabricated reference.
- Confidence is read from the stored hypothesis, where a missing value is stored as `low`.
- Latency is one wall-clock number for the whole request, which includes the final stream close.
- Tokens are read from audit-log entries only, so calls that failed without an audit entry are not counted, and there is no retry count.
- There is no cost estimate and no price table.
- Held-back scenarios and development scenarios are not distinguished.

**Current v2 gap.** The v2 per-call records do not say which model call repeats which, so the offline scorer reports `retries` as unknown (`null`) and infers none. Section 7's rules and the retry example in section 10 describe the target accounting. A harness change that records the link is a prerequisite for the baseline (decision D-1, left open).

---

## 12. Change control

- This document is coordinator-owned once accepted. Changes after the first baseline run need a decision-log entry stating what changed and why.
- Any change that alters how an already-recorded run would be scored means those runs are regraded from raw records and the change is stated in the report.
- Answer keys live outside this document and outside any agent-readable path.
- Decision D-1 (human review authoritative for hypothesis grades, human citation audit for citation integrity) amends sections 2, 3, 4, 10 and 11. No v2 baseline artifact was found in the repository when it was made (legacy v1 result files exist and are not regraded by it). The coordinator confirmed on 22 December 2026 that no external v2 baseline record exists. The offline scorer is a provisional annotator; its version is part of the frozen procedure.
