# Sentra 2.0 decision log

> Coordinator-owned. Record every choice that affects comparability (metric rules, scenario selection, prompt freeze). Each entry says what was decided, why, and what it changes.

## D-1: Human review is authoritative for the baseline

- **Status:** accepted by the coordinator on 22 December 2026.
- **Decision:** For the Mode A baseline, every final hypothesis gets a whole-hypothesis blind human review, and every run's citations get a human audit. The rule-based scorer is a provisional annotator: its readings are kept next to the rulings, labelled provisional, and never feed headline accuracy, the false-cause rate or citation integrity on their own. A run that failed or produced no final hypothesis stays `incorrect` and needs no ruling to establish that, but any hypothesis text such a run did produce still gets the cause review and the citation audit.
- **Why:** The scorer's wording and citation rules went through sixteen review rounds, and each round found new phrasings that changed a result without reaching review (a negation scoped to one word, a causal verb outside the marker list, metric values read as times or versions). Rules over free text cannot be made safe against every phrasing. A missed pattern should cost a review, never silently change a grade, and for a 30-run baseline reviewing everything is affordable.
- **Changes:** `docs/benchmark-method.md` status line and sections 2, 3, 4, 10, 11 and 12 (amended). A complete ruling, including a judgment on the named service or area, and an input binding (attempt, scenario, key content hash and versions) are required, stale or incomplete rulings are rejected, and review artifacts stay evaluator-only. The hypothesis-review implementation is TASKS.md item 11 (the scorer). The citation audit implementation (corrected inventories, audit-complete records, recomputed citation counts) is a separate, not yet numbered prerequisite for item 10, tracked alongside retries.
- **Not changed:** the approval gate, every investigator path, the answer-key isolation rule, the model-call ceiling and the held-back protection.
- **Left open:** the citation audit implementation (see Changes) and `retries`. `retries` is reported as unknown (`null`) because the harness records do not link a retry to the call it repeats (benchmark-method.md section 11). TASKS.md item 10 needs retries to be identifiable, so a separate harness change is a prerequisite for the baseline. It is not part of item 11.
- **Comparability:** no v2 baseline artifact was found in the repository (legacy v1 result files exist and are not regraded by this). The coordinator confirmed on 22 December 2026 that no external v2 baseline record exists. The final metrics are withheld until every required review is done, and every run stays in the denominators. The review protocol, the anonymization rule and the scorer version are frozen before collection. Any later change needs a new entry.

## D-2: Hypothesis review protocol and scorer version frozen

- **Status:** accepted by the coordinator on 22 December 2026.
- **Decision:** The hypothesis-review implementation (TASKS.md item 11) is recorded as scorer version 2 with review protocol version 1. For a completed run with an answer, the grade of record comes only from a complete, current human ruling. The automatic readings stay on each run, labelled provisional, and are not totalled into any figure.
- **Why:** D-1 made the human ruling authoritative. Scorer version 1 still let a per-item decision file and the wording rules produce a grade, which D-1 no longer allows. Moving to version 2 keeps old and new outputs from being mistaken for each other.
- **Changes:** Rulings live in their own append-only file and the latest ruling per attempt wins. `decide` handles citations only, and a per-item cause decision is refused. A ruling is bound to the attempt, the scenario, the final-text hash, the key-content hash, and the key, keys, rubric, anonymization and protocol versions. A stale or incomplete ruling is rejected, with no fallback to an earlier ruling or to the automatic reading. Dependent figures stay `null` until every required review is in, and every run stays in the denominators.
- **Choices made in the implementation:** (1) The "other causal claim" field has no `cannot_decide`. The reviewer must say explicitly what a claim amounts to (nothing, the true cause, or a listed forbidden cause), and a reviewer who is unsure records `cannot_decide` on the specific listed causes. (2) Review packets show attention sentences as plain text with no scorer verdict, so the reviewer is not anchored. (3) Reviewer identity is a free-text name.
- **Not changed:** the approval gate, every investigator path, the answer-key isolation rule, the 25-call and 2-revision limits, held-back scenarios, `retries` (still `null`) and the citation audit (still a separate prerequisite for item 10).
- **Comparability:** nothing scored under scorer version 1 is comparable as a grade. A change to the review protocol, the anonymization rule or the scorer needs a new entry.

## D-3: Citation audit protocol

- **Status:** accepted by the coordinator on 23 December 2026.
- **Decision:** Items 12 to 14 implement D-1's mandatory citation audit. Complete, current human-audited inventories establish citation results; automatic extraction and legacy per-reference decisions remain provisional.
- **Why:** Extraction can omit references, misread fields and split or merge claims incorrectly. Reviewing only flagged references cannot establish complete coverage.
- **Changes:** Introduce citation-audit protocol version 1 and versioned correction/sign-off records. Bind attempt, scenario, exact original and anonymized text hashes, key-content hash, key/keys/rubric/anonymization/protocol versions, delivered-context hash, corrected-inventory hash and ledger revision. Key data remains evaluator-only; packets contain no answer key. Use Unicode code-point spans into the exact hashed anonymized review text. Group identical kind and canonical corrected fields as one distinct reference while retaining every occurrence. Require explicit sign-off for unchanged and empty inventories. Later corrections invalidate earlier sign-off. Reject stale or incomplete current audits without fallback and withhold dependent metrics until coverage is complete.
- **Not changed:** Hypothesis grading, approval behavior, investigator paths, diagnostic tools, retry behavior, limits and held-back protection. Unavailable delivery context still requires recovery or a separate coordinator-frozen counting decision under section 4.
- **Comparability:** Freeze schema, canonicalization, grouping, spans, anonymization and scorer version before collection. Freeze inputs, corrected inventories, ledger and aggregation inputs before reporting. Subsequent changes create new versions and require affected results to be recomputed.

## D-4: Retry provenance

- **Status:** accepted by the coordinator on 24 December 2026.
- **Decision:** Item 15 uses retry-provenance version 1. Per-call evidence for SDK retries being disabled is the provider, SDK version and effective `max_retries` read from the client that sent that call. This evidence is supported only for `anthropic` SDK version `2.23.0`. A configuration assertion by itself is not evidence. Retry links may target only an earlier sent call whose outcome was `api_error` or `unusable`. Invalid provenance leaves that run's retry count `null` and records a finding.
- **Why:** Existing call order and request content do not establish retry identity. Missing or unsupported metadata must not become zero.
- **Changes:** Records carry attempt-scoped invocation identities, retry relationships and provenance coverage. The current Mode A fail-stop implementation can report zero only when every sent call has supported client evidence and every invocation is covered. Old records remain readable with retries `null`.
- **Not changed:** No new retries, SDK-policy changes, investigator behavior, approval behavior, call/revision limits or token/cost rules. Whole-investigation reruns remain separate.
- **Comparability:** Freeze supported provenance sources and validation rules before collection. Unsupported or incomplete capture remains unknown. Do not retrospectively populate zero or infer links in historical records.

## D-5: Multi-mode architecture and equal evaluation

- **Status:** proposed.
- **Decision:** Implement B as the bounded LangGraph design and C as B with application, database and deploy investigators. Use the runtime Critic to compare conclusions; Coordinator routing is code and makes no model calls. Apply the same mandatory human hypothesis review and citation audit to all three modes.
- **Why:** The comparison must isolate architecture differences while preserving shared safety and measurement conditions.
- **Changes:** One mode switch selects A/B/C; all roles use the same pinned provider/model and shared tool implementations. Planner, Critic and specialists receive read-only tools. All model invocations share an investigation-wide 25-call budget, with at most two Critic-requested revision rounds. Framework calls, synthesis and retries receive no separate allowance. Record mode/agent attribution and complete request/usage provenance.
- **Not changed:** Approval stays a separate authorized-human endpoint. Agents and graph nodes cannot invoke approval or execute_approved_call(). Answer keys and offline graders remain unreachable from runtime code. Mode A has no revision loop.
- **Comparability:** Keep overlapping prompts and model settings identical. Record role-specific prompts and architecture differences. Changes after a baseline create a distinct version; final comparison results use a fresh, common freeze rather than silently reusing the earlier A baseline.

## D-6: Build roles and schedule cuts

- **Status:** proposed.
- **Decision:** Preserve AGENTS.md's Codex planning/review and Claude Code implementation roles. If Codex capacity is unavailable, the coordinator assigns planning/review coverage; Claude Code remains Executor and is not its own sole reviewer. Apply the original plan's cut order: UI, repeats, then Mode C.
- **Why:** The original PDF and current repository differ on build roles. The current rules avoid a role change while retaining a practical fallback.
- **Changes:** Record the fallback and cut procedure in TASKS.md. Every actual sample or mode reduction needs a separate dated coordinator decision before affected collection, stating the revised manifest and reporting label.
- **Not changed:** Approval tests, held-back scenarios, answer-key isolation, mandatory human reviews/audits, limits and the prohibition on pasting secrets into assistants. AGENTS.md remains unchanged.
- **Comparability:** Report actual modes, sample sizes, failures and deviations. Never label a reduced comparison as the original 135-run design. Record who implemented and reviewed each task.

## D-7: Final prompt freeze and collection authorization

- **Status:** proposed.
- **Decision:** Freeze the final A/B/C comparison before any held-back investigation. The intended schedule is 15 scenarios x 3 modes x 3 repeats, with development and held-back results reported separately. This proposed entry is not a freeze or authorization; acceptance requires a complete concrete manifest.
- **Why:** Prompts, conditions, selection and stopping rules must not change after observing held-back outcomes.
- **Changes:** Item 29 records exact prompt/tool hashes, model/settings, runtime/dependency revisions, fixtures/split, private key versions, scorer/review/audit versions, anonymization, pricing, run ordering, timeouts, cost thresholds and rerun/resumption rules. Item 30 uses scheduled development slots for the first cost check, including C. Item 31 requires separate coordinator launch authorization and retains every scheduled outcome.
- **Not changed:** Limits, approval boundary, held-back isolation before the final run, unknown-data handling and mandatory blind human review/audit.
- **Comparability:** Phase 1 A results remain separately labeled. Eligible cost-check runs count once in the frozen final schedule. Any post-freeze change stops collection and requires a new decision describing continuation or a distinct experiment; held-back results are never used for tuning.

## D-8: Public artifacts and private evaluator data

- **Status:** proposed.
- **Decision:** Publish measured results, a documented public raw-output derivative and a demo video, while retaining original records and evaluator artifacts privately.
- **Why:** Public reproducibility must not release credentials, answer keys or private review materials.
- **Changes:** Items 35 to 37 create a redaction policy, export manifest, tested public bundle and coordinator-approved publication. Include model outputs, delivered evidence, usage/timings and per-run results where permitted; document omissions and limits on independent reproduction.
- **Not changed:** Answer-key isolation, private review storage, approval behavior and the prohibition on publishing secrets. The public bundle is never mounted or ingested into an active benchmark runtime.
- **Comparability:** Preserve immutable private originals and hashes. Publish only after final collection and review. Public exposure means the published scenario set cannot later be represented as unseen held-back evaluation material.

## D-9: Mode A prerequisite version record

- **Status:** recorded by the coordinator on 24 December 2026 from the merged v2 history at `1170fe5`.
- **Decision:** The item 10 baseline uses scorer version 6, harness version 3 and retry-provenance version 1. The version transitions below are part of the baseline's comparability record.
- **Why:** Records scored under materially different citation, retry or provenance rules must not be presented as comparable.
- **Changes:**
  - Scorer version 3 introduced audited citation scoring (commit `0b8a415`).
  - Scorer version 4 added retry counting from established provenance (commit `f53f629`); harness version 2 recorded retry provenance and coverage (commit `462b145`).
  - Scorer version 5 added every repeated reference occurrence to audit packets (commit `e66bac9`) and hashed and parsed records from the same read (commit `0e01ae7`, using the byte parser from `d9d400c`).
  - Scorer version 6 verifies rubric provenance only from a well-formed launch value (commit `4ada27b`). Harness version 3 records the declared rubric version (commit `17124a7`); generated setups report simulator generator version `g1` (commit `e7e5932`, carried through setup by `bae3d4f`).
- **Not changed:** These entries do not authorize collection, change the approval gate or expose held-back material.
- **Comparability:** Freeze the versions above before the first baseline run. Any later scoring, audit or collection change needs its own version and a new decision-log entry before results are compared.

## D-10: Benchmark model, free tier limits and Mode A version record

- **Status:** accepted by the coordinator on 27 December 2026.
- **Decision:** The benchmark uses Gemini `gemini-3.5-flash-lite` on the free tier, run locally, for every mode. The Mode A baseline uses harness version 7, scorer version 10 and retry-provenance version 1. Requests are limited to 15 a minute, 250,000 input tokens a minute and 500 a day. Supersedes the versions in D-9, and extends D-4's supported client to `google-genai` 2.29.0.
- **Why:** The benchmark needs a model with no API cost. Records made under different models, limits or scoring rules must not be presented as comparable.
- **Changes:** One attempt per request with redirects off. Generation settings are left at API defaults. Rate limit waits are excluded from latency and timeouts. A quota failure is not a run: it is listed, excluded from every denominator, and its slot is run again. Scorer version 7 to 9 and harness versions 4 to 6 cover the changes between D-9 and this entry. Cost is zero, so no price table is used.
- **Not changed:** Approval gate, investigator tools, 25-call ceiling, held-back protection and human review.
- **Comparability:** Any change to the model, settings, limits, prompts or versions needs a new entry before results are compared. Google may use and review prompts sent on the free tier. The evaluator keys were written by Claude and have had no human check; results must say so. This entry does not authorize collection.

## D-11: Pace Gemini below the per-minute limit

- **Status:** accepted by the coordinator on 27 December 2026, amended on 28 December 2026.
- **Decision:** Pacing allows 12 requests a minute for every mode, replacing the 15 in D-10. The token and daily limits are unchanged.
- **Why:** A sweep paced at 15 drew a 429 on its seventh attempt. The quota that triggered it was not recorded, so the cause is unverified. 12 a minute is a precaution.
- **Changes:** One constant in the pacing module and the runbook. Harness version 8 records which quota a 429 names. Scorer version 11 refuses to score records files whose configurations differ, and resume refuses a sweep recorded under a different configuration. These supersede the harness and scorer versions in D-10. Retry-provenance version is unchanged; each record states the limits it ran under.
- **Not changed:** Model, settings, prompts, tools, ceiling, approval gate and held-back protection.
- **Comparability:** Runs collected at 15 are kept as a separately labeled sweep and excluded from the baseline. The baseline is 30 runs collected under one configuration.
