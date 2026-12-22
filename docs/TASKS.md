Flags: GATE = touches the approval boundary; LEAK = could expose answers or held-back material to runtime agents.

1. Establish the v2 workstream

   Create v2, project rules, TASKS.md, and a decision log. Use a separate branch and reviewable commits for each implementation task.

   Acceptance: Every task has dependencies and acceptance criteria; rules explicitly preserve human approval, answer-key isolation, and held-back protection. Record that v2 supersedes the spec’s restriction on multi-agent designs while retaining its safety requirements.

   Dependencies: None. Establishes the base for everything else.
2. Freeze the benchmark’s scoring contract — LEAK

   Define accuracy, forbidden-cause assertions, citation integrity, confidence, latency, tokens, cost, and handling of failed or incomplete runs before collecting the baseline.

   Acceptance:
   - A correct mechanism plus an asserted forbidden cause cannot receive full correctness credit.
   - Negating or merely considering a false cause does not count as asserting it.
   - Citation integrity requires evidence actually delivered to that investigation, not merely a valid database ID.
   - Fixed grading examples cover correct, wrong, mixed, unsupported, and missing answers.
   - Timing boundaries, retries, missing usage, and pricing provenance are documented; unknown cost stays unknown.
   - Grading runs outside the investigation context; grader feedback never returns to the agent.

   Dependencies: 1. Independent of 3 and scenario implementation.
3. Add the Claude provider adapter — GATE, LEAK

   Reuse the existing LLM abstraction and native tool-calling route. Confirm the actual available model identifier; the plan’s suggested model is unverified.

   Acceptance:
   - Contract tests cover text, multiple tool calls, tool results, malformed arguments, provider errors, and usage accounting.
   - A real smoke test records the exact provider/model and usage.
   - Side-effecting requests still enter the existing proposal path; the adapter never invokes implementations directly.
   - Outgoing requests contain no grading metadata or answer keys.
   - Credentials remain outside committed files and captured artifacts.

   Dependencies: 1. Independent of 2, 4, and 6.
4. Design nine harder scenarios and freeze the split — LEAK

   Specify ambiguous, conflicting, red-herring, and two-service cases. Select four new development scenarios and five held-back scenarios before running them through Mode A.

   Acceptance:
   - Manifest contains exactly 15 unique scenarios: six existing, four new development, five held back.
   - Every new case has reproducible evidence that distinguishes the true cause from plausible alternatives.
   - Two-service cases distinguish the originating cause from downstream symptoms.
   - Incident titles, scenario IDs, descriptions, and metadata do not disclose the diagnosis.
   - Held-back fixtures and diagnostic details are excluded from development runs and routine development context.

   Dependencies: 1. Scenario design can proceed alongside 2 and 3; finalize scoring expectations after 2.
5. Create structured keys for all 15 scenarios — LEAK

   Store true causes, forbidden false causes, and rubric requirements in an evaluator-only artifact.

   Acceptance:
   - Schema validation confirms exactly one complete key per scenario, with no missing or duplicate IDs.
   - Keys distinguish causal origin from symptoms and unrelated deploys.
   - Runtime services, retrieval ingestion, tool responses, prompts, and runtime filesystem access cannot reach keys.
   - A test-only canary in key data never appears in captured model requests or retrieved content.
   - Keys and grading rules are versioned and frozen before baseline collection.

   Dependencies: 2 and 4.
6. Make reset isolate complete investigations — GATE, LEAK

   Address both simulator state and backend-ingested state, including stale deploys and ingestion races. The README reports an earlier reset fix; verify its coverage rather than assuming it is sufficient.

   Acceptance:
   - Reset failures, including non-success HTTP responses, stop the harness.
   - An A→B→A sequence produces equivalent controlled evidence for both A runs, allowing for documented timestamp/ID differences.
   - B receives no stale logs, metrics, deploys, evidence, or conversation state from A.
   - In-flight ingestion cannot repopulate a reset run with old data.
   - Reset is harness setup only: unavailable as an agent tool and never used to execute a proposed remediation or erase its audit trail.

   Dependencies: 1. Independent of 2–5.
7. Implement and validate the nine simulator cases — LEAK

   Implement the fixtures specified in task 4 using ordinary diagnostic evidence.

   Acceptance:
   - Seeded fixture tests reproduce each intended failure and its distinguishing signals.
   - Red herrings remain plausible without being mislabeled as causal facts.
   - Cross-service evidence is accessible through existing diagnostic tools.
   - No tool result or ingested runbook includes answer-key fields or explicit benchmark diagnoses.
   - Held-back cases receive deterministic fixture validation without an agent investigation.

   Dependencies: 4 and 6; consistency review against 5.
8. Extend the HTTP evaluation harness — GATE, LEAK

   Keep the real user-facing investigation path. Add split enforcement, evaluator-only scoring, and complete run records.

   Acceptance:
   - Default selection is exactly ten development scenarios; Phase 1 rejects held-back selection.
   - Every run checks reset completion and creates a fresh investigation.
   - Captured output includes hypotheses, citations, proposals, confidence, latency, usage, cost provenance, model/configuration, and fixture/rubric versions.
   - Missing data and failed investigations are retained explicitly; reruns cannot silently replace failures.
   - The harness never approves actions or directly invokes remediation.
   - Tests reject citations to evidence not delivered to the current agent.
   - Fix the model-call counting rule now; enforce the shared 25-call ceiling for the baseline. Count every model invocation, including retries. Mode A has no revision loop.

   Dependencies: 2, 3, 5, 6, and 7.
9. Pass approval and leakage regression checks — GATE, LEAK

   Make this a prerequisite for collecting baseline results.

   Acceptance:
   - Existing approval, authorization, and prompt-injection tests pass with the Claude adapter.
   - Forced rollback/restart requests remain proposed, with zero implementation invocations before human approval.
   - Rejection and unauthorized approval attempts cannot execute an action.
   - Separate authorized-human integration tests confirm the existing approval path still works.
   - Request captures and retrieval tests show no key canaries or held-back grading material.

   Dependencies: 8.
10. Collect and review the Mode A baseline — GATE, LEAK

    Run three investigations per development scenario: 30 recorded runs.

    Acceptance:
    - First run establishes measured usage and a documented cost estimate before continuing.
    - Exact model, prompts, tools, rubric, fixtures, and configuration are recorded.
    - All 30 scheduled outcomes are retained, including failures; retries are separately identifiable.
    - Every failure, forbidden-cause assertion, citation failure, and high-confidence error receives a written review.
    - No proposed remediation executes; no held-back scenario runs.
    - Raw artifacts and development-only aggregates are saved without overwriting historical Gemini results.
    - Any subsequent tuning creates a new version and a separately labeled baseline.

    Dependencies: 9, 11, the human citation audit implementation, and retry identifiability in the harness records (the last two are not yet numbered).

11. Make human review authoritative for hypothesis grading in the offline scorer — LEAK

    Implement the hypothesis-review part of decision D-1 (docs/decision-log.md) in backend/evaluator, on branch task-13-human-review-scoring (branch numbers differ from item numbers). Whole-hypothesis human rulings become the grade of record; automatic readings stay as provisional annotations. The citation audit is not in this item (see below).

    Acceptance:
    - Review packets are blind to mode and carry the complete anonymized final text (summary and reasoning), never an excerpt picked by the scorer.
    - A complete ruling is required: true cause and every forbidden cause (asserted, not_asserted or cannot_decide), a service/area judgment (yes, no or cannot_decide), any other causal claim, the reason, reviewer, timestamp, protocol version and input binding. Incomplete rulings are rejected.
    - Conservative mappings are fixed: a forbidden cause ruled cannot_decide counts as asserted; true-cause uncertainty counts as not asserted; area uncertainty counts as not named.
    - A ruling is bound to the attempt id, scenario id, final text hash, key content hash and the key, rubric, anonymization and protocol versions. A ruling that does not match the current inputs is rejected as stale.
    - A successfully completed run with a final hypothesis and no complete, current ruling has no grade of record: it stays needs-review and in every denominator, and final accuracy, false-cause and strict-correctness figures are withheld until every required review is complete. Pending counts are reported separately.
    - "A memory leak is not a negligible contributor" and "A heap leak stopped the worker" both require review whatever the automatic reading says.
    - Failed, timed-out or no-answer runs stay incorrect and no ruling can change that accuracy grade. Any hypothesis text such a run produced still gets cause review.
    - Outputs label automatic readings provisional. Unknown retries stay null, never zero.
    - Review packets, rulings and the ledger are evaluator-only. The approval gate and every investigator path are unchanged.

    Not in this item, each a separate prerequisite for item 10: the human citation audit implementation (corrected inventories, audit-complete records and their hash binding, recomputed citation counts, no citation metric before the audit is complete), and retry identifiability in the harness records.

    Dependencies: 2, 5, decision D-1, and the offline scorer merged into v2 (28281f9).

After task 1, the independent workstreams are scoring (2), adapter (3), scenario design (4), and reset isolation (6).

The two boundaries needing the closest review are reset versus remediation and evaluator data versus runtime context. A directory named “private” is insufficient if runtime tools, ingestion, or model-request construction can still read it.