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

    Dependencies: 9, 11, 14, 15 and 16, with D-2, D-3 and D-4 accepted and the applicable procedure frozen before collection.

    First-run procedure: [`mode-a-baseline-runbook.md`](mode-a-baseline-runbook.md). It is a checklist, not collection authorization.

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

    Not in this item: the human citation audit implementation, covered by items 12 to 14, and retry identifiability, covered by item 15. Both remain prerequisites for item 10.

    Dependencies: 2, 5, decision D-1, and the offline scorer merged into v2 (28281f9).

## Common acceptance requirements for items 12 to 37

The base is v2 at e4febcd, with item 11 and D-2 merged. Each executor starts from the latest merged v2 containing the item's prerequisites, rather than from an unmerged implementation branch.

All items preserve AGENTS.md hard rules 1 to 8. Rule references below identify the boundaries requiring particular attention, not exemptions from other rules. No runtime module imports evaluator code or reads evaluator artifacts. Development uses synthetic or development-only inputs; no held-back investigation occurs before the authorized final comparison.

Implementation branches start from merged v2. Suggested branch numbers below continue after task-13-human-review-scoring; branch numbers differ from task numbers. Executors do not commit or push without separate authorization.

Backend changes run `ruff check .`, `ruff format --check .` and `pytest -q` from backend/ with the virtualenv active. Frontend changes run CI's lint and build checks. Approval, authorization, audit and prompt-injection regressions remain mandatory. Record exact commands, results and inherited failures.

Every item reports what changed, tests and checks performed, results, risks and unfinished work. Documentation and collection tasks verify their artifacts rather than claiming unperformed software tests passed.

Each item is a focused branch and review scope. Findings may require another review; a single review round is a target, not a guaranteed outcome.

The coordinator owns TASKS.md, AGENTS.md and the decision log. Executors implement accepted items without changing coordinator-owned policy. Proposed decisions do not authorize collection, spending, publication or changes to the protected boundaries.

## Missing implementation and delivery tasks

12. Define and validate the citation audit ledger: LEAK

    Goal: Implement the evaluator-only correction and audit-complete record contract from D-3.

    Scope: New backend/evaluator/score_audit.py, synthetic test support and focused citation-audit tests.

    Out of scope: CLI commands, aggregate scoring, runtime paths, hypothesis grading and wording-rule changes.

    Acceptance:
    - Preserve the original extraction unchanged.
    - Append corrections for additions, deletions, field or kind changes, splits and merges. Each correction records occurrence spans, corrected reference fields, matching delivered block IDs, ruling, reason, reviewer, timestamp and method version.
    - An explicit audit-complete sign-off binds attempt ID, scenario ID, original final-text hash, anonymized review-text hash, key-content hash, key/keys/rubric/anonymization/protocol versions, delivered-context hash, corrected-inventory hash and ledger revision.
    - Unchanged and empty inventories require explicit sign-off. Missing corrections never imply that an audit occurred.
    - Reject stale, incomplete, malformed or superseded current records without falling back to an earlier sign-off, per-reference decision or automatic reading.
    - A correction after sign-off invalidates that sign-off.
    - Tests cover every binding mutation, correction-after-sign-off, invalid reference fields and spans, duplicate identities, replay across attempts and rejection without fallback.

    Dependencies: 11 and accepted D-3. May run in parallel with 15 and 16, coordinating shared files.

    Suggested branch: task-14-citation-ledger.

    Hard rules: All; particularly answer-key isolation and held-back protection, rules 2 and 7.

    Risks: Ambiguous reference identity, unstable canonicalization or mixed span coordinates could silently change counts.

13. Add complete citation audit packets and commands: LEAK

    Goal: Let a human audit every hypothesis's complete reference inventory.

    Scope: backend/evaluator/score.py, score_audit.py, narrowly scoped reference serialization in score_citations.py and CLI/audit tests.

    Out of scope: Final aggregate scoring, hypothesis grading, runtime paths and citation heuristic tuning.

    Acceptance:
    - Every final hypothesis gets a packet containing the complete anonymized summary and reasoning, every evidence block actually delivered to that attempt and the provisional reference inventory.
    - Include automatic passes, failures, weak matches and unclassified candidates. The packet must support discovering references the extractor omitted.
    - Packets contain no answer key, mode metadata or hypothesis verdict. Key binding metadata remains evaluator-only and does not expose key content.
    - Corrections and explicit sign-off use item 12 validation.
    - Legacy `decide --kind citation` records remain provisional inputs and never establish audit completeness.
    - Hypothesis text from failed runs receives a packet. Empty inventories can be explicitly signed. Unknown delivery context remains explicit.
    - Tests cover external-only paths, private regular files, safe append handling, sanitized output, complete packet coverage, failed-run text and empty-inventory sign-off.

    Dependencies: 12. Independent work outside the shared files may continue.

    Suggested branch: task-15-citation-audit-cli.

    Hard rules: All; particularly answer-key isolation and held-back protection, rules 2 and 7.

    Risks: Incomplete packets could hide extraction misses or anchor reviewers to the automatic inventory.

14. Make audited citations authoritative in scoring: LEAK

    Goal: Recompute citation results exclusively from complete, current audited inventories.

    Scope: backend/evaluator/score_records.py, score.py and audit/citation/record/CLI tests.

    Out of scope: Runtime paths, hypothesis grades, approval behavior and heuristic tuning.

    Acceptance:
    - Corrected audited inventories alone drive refs_total, resolved, unresolved, weak and unresolved-ambiguous counts and the pass/fail/none result.
    - Zero references is none, never pass. Ambiguity unresolved by the auditor counts unresolved.
    - Pending or rejected audits publish no final per-run citation result or citation counts.
    - Dependent aggregate citation metrics remain null until every required audit is complete and current. Coverage, pending counts and rejection states remain explicit.
    - Failed-run hypotheses remain in audit coverage and citation denominators. Runs with no hypothesis text are explicitly not applicable and remain in the other applicable run denominators.
    - Unavailable delivery context blocks final citation metrics under benchmark-method.md section 4. An informal acceptance or reviewer note cannot waive that block.
    - Tests prove that extraction omissions, false positives, corrections, empty inventories and stale or latest-invalid audits affect recomputed counts correctly, with no automatic or historical fallback.
    - Tests cover failed runs, foreign evidence, denominators and every secondary summary that could expose provisional counts as final.

    Dependencies: 13. Completes item 10's citation-audit prerequisite.

    Suggested branch: task-16-audited-citation-scoring.

    Hard rules: All; particularly answer-key isolation and held-back protection, rules 2 and 7.

    Risks: Provisional results could escape through secondary summaries, flags or per-scenario tables.

15. Record explicit retry provenance: LEAK

    Goal: Make supported retry accounting identifiable without adding retry behavior.

    Scope: backend/evaluation/collection.py, backend/evaluator/score_records.py and collection/scoring tests. Change evaluation/records.py only if required for record validation.

    Out of scope: New retry behavior; approval gate or router changes; provider, investigator or prompt behavior changes; changes to the 25-call or 2-revision limits.

    Acceptance:
    - Versioned records identify each invocation and its explicit retry relationship and record whether provenance coverage is complete.
    - Distinguish missing retry metadata from an explicit non-retry classification.
    - Current Mode A may report zero only where the pinned fail-stop runtime and disabled SDK retries are established for that execution. A configuration assertion alone is insufficient.
    - Unsupported, incomplete or legacy provenance stays null, never zero.
    - Genuine retry links identify earlier failed or unusable calls in the same investigation. Whole-investigation reruns, ordinary tool-loop calls and revisions are not inferred as retries.
    - Every sent retry still counts toward model calls and usage. Missing usage remains unknown.
    - Tests cover supported no-retry execution, API errors, unusable responses, preflight failures, partial capture, legacy records, synthetic retry chains and invalid, self, forward or cross-attempt links.
    - Bump harness and retry-provenance versions and the scorer version as applicable, preserve old record readability and do not rewrite historical records.

    Dependencies: 8, 11 and accepted D-4. Independent of items 12 to 14, but coordinate shared scorer edits and version changes.

    Suggested branch: task-17-retry-provenance.

    Hard rules: All; particularly rules 1, 2, 3 and 4.

    Risks: Reporting zero from configuration alone or inferring relationships the source records do not establish. General retry-capable modes require scheduler-origin provenance.

16. Clear inherited scorer lint and formatting failures

    Goal: Restore the required backend static checks without changing scoring behavior.

    Scope: Existing failures in backend/evaluator/score_citations.py, score_text.py and backend/tests/unit/test_score_citations.py. Verify the failures still exist before changing anything.

    Out of scope: Heuristic, protocol, metric, test-expectation or approval changes.

    Acceptance:
    - Ruff check and formatting pass for the affected files and the full backend.
    - Loop-variable fixes preserve the intended per-sentence values.
    - No grading examples, assertions or wording-rule coverage are weakened.
    - Full scorer tests and required backend checks pass.
    - Review the diff for semantic changes. If the inherited failures have already been resolved, report the item satisfied without manufacturing a diff.

    Dependencies: The merged offline scorer. May run in parallel with 12 and 15, coordinating shared files.

    Suggested branch: task-18-scorer-lint.

    Hard rules: All; particularly answer-key isolation and held-back protection, rules 2 and 7.

    Risks: A supposedly mechanical closure fix could change reference extraction behavior.

17. Add one validated mode switch: GATE, LEAK

    Goal: Select A, B or C through one authoritative setting shared by product and collection paths.

    Scope: Backend configuration, investigation dispatch, collection configuration and tests.

    Out of scope: Approval handlers, model changes and agent implementations.

    Acceptance:
    - A remains the default.
    - Unavailable modes fail explicitly rather than silently falling back.
    - Selected mode is fixed for an investigation and recorded.
    - All modes share the same model, incident inputs, tool implementations and overlapping prompt wording.
    - Ownership, authentication and Mode A behavior remain unchanged.
    - Tests cover valid and invalid selection, unavailable modes, immutable per-investigation selection and Mode A regression behavior.

    Dependencies: 10 and accepted D-5.

    Suggested branch: task-19-mode-switch.

    Hard rules: All; particularly rules 1, 2 and 3.

    Risks: Hidden mode-specific defaults or changing a running investigation's mode.

18. Provide shared invocation and revision accounting for B and C: GATE, LEAK

    Goal: Enforce one investigation-wide budget across every role and framework.

    Scope: backend/app/agent/budget.py, a shared invocation adapter, audit metadata and tests.

    Out of scope: New retry behavior, approval execution and mode-specific budget exceptions.

    Acceptance:
    - Planner, Critic, Tool-User, specialists, synthesis and framework model calls share the 25-call ceiling.
    - At most two Critic-requested revision rounds are allowed.
    - Coordinator routing makes no model calls.
    - Call reservation is concurrency-safe and refusal occurs before sending.
    - Sent failures count; failures before sending do not count as model calls.
    - Request context, usage, role and retry provenance remain recorded.
    - Tests cover exactly-at-limit and over-limit behavior, concurrent reservations, every role, retries, unusable responses and third-revision rejection.

    Dependencies: 10, 15 and accepted D-5. May run in parallel with 17.

    Suggested branch: task-20-shared-agent-budget.

    Hard rules: All; particularly rules 1, 3 and 4.

    Risks: Framework-internal calls or concurrency could bypass investigation-wide accounting.

19. Port the existing investigation loop to LangGraph: GATE, LEAK

    Goal: Create the Mode B graph using existing tools, persistence and streaming behavior.

    Scope: New backend graph modules, a narrow shared orchestration seam, investigation dispatch, pinned LangGraph dependencies and tests.

    Out of scope: Planner and Critic behavior, new tools and approval-handler changes.

    Acceptance:
    - Plain-code Coordinator routing reuses existing read-only execution and proposal creation.
    - Graph nodes cannot call approval endpoints or execute_approved_call().
    - Hypotheses, evidence, proposals, errors and terminal events preserve current contracts.
    - Cancellation and failures remain explicit.
    - B stays unavailable publicly until item 21's exit checks pass.
    - Tests cover a scripted tool loop, proposal-only side effects, persistence, SSE ordering, cancellation and Mode A parity.
    - Pin dependency versions and record compatibility checks.

    Dependencies: 17 and 18.

    Suggested branch: task-21-langgraph-loop.

    Hard rules: All; particularly rules 1 to 6.

    Risks: Duplicated routing logic, altered evidence-delivery provenance or framework defaults.

20. Add the read-only Planner node: GATE, LEAK

    Goal: Produce an investigation checklist within Mode B's shared budget.

    Scope: Graph Planner node, prompts, state and tests.

    Out of scope: Critic behavior, remediation, offline grading and scenario-specific tuning.

    Acceptance:
    - Planner receives only permitted incident and investigation context.
    - Planner tools are read-only and permissions are enforced in code.
    - Its model call and output are attributed and recorded.
    - The checklist reaches the investigation path.
    - Injected instructions remain data.
    - No key, private rubric or grader feedback enters model requests.
    - Tests cover checklist propagation, permissions, injection handling, failure accounting and shared-budget enforcement.

    Dependencies: 19.

    Suggested branch: task-22-graph-planner.

    Hard rules: All; particularly rules 2, 3, 4, 5 and 7.

    Risks: Leaking grading expectations into planning prompts or introducing uncounted planning calls.

21. Add bounded Critic revision and pass the Mode B exit check: GATE, LEAK

    Goal: Reject unsupported diagnoses through a conditional graph edge.

    Scope: Critic node, routing/state and Mode B regression tests.

    Out of scope: Offline grading, answer-key access, new tools and approval changes.

    Acceptance:
    - Runtime Critic uses only permitted incident context, conclusions and delivered evidence.
    - Runtime Critic never imports evaluator code or reads answer keys.
    - Coordinator interprets the Critic's structured decision without a model call.
    - Revisions use item 18's shared budget and limits.
    - Rejected or unusable conclusions do not become successful results merely because a limit was reached.
    - Tests cover accept, revise and invalid decisions, two revisions versus a third, and 25-call exhaustion.
    - Existing approval, authorization, audit and prompt-injection tests pass in Mode B before B is enabled.

    Dependencies: 20.

    Suggested branch: task-23-graph-critic.

    Hard rules: All; particularly rules 1 to 5 and 7.

    Risks: Confusing the runtime Critic with the private benchmark grader or finalizing unsupported output at exhaustion.

22. Persist mode and agent attribution for timeline events: LEAK

    Goal: Retain attribution independently of UI presentation.

    Scope: Backend event types, SSE serialization, audit persistence, collection capture and tests.

    Out of scope: Approval semantics and frontend rendering.

    Acceptance:
    - Each investigation step identifies its mode and producing role, including Coordinator routing.
    - Historical events have an explicit legacy or unknown attribution state rather than invented metadata.
    - Attribution survives streaming, persistence and reload and cannot change mid-run.
    - Blind review copies remove mode and agent identifiers.
    - No private review data enters product events.
    - Tests cover streaming, reload, legacy data and review-copy anonymization.

    Dependencies: 17. May run alongside graph development.

    Suggested branch: task-24-event-attribution.

    Hard rules: All; particularly rules 2 and 3.

    Risks: Mode attribution could leak into human review packets.

23. Show mode and agent in the UI timeline: LEAK

    Goal: Display item 22's attribution.

    Scope: frontend/components/Timeline.tsx, the incident page, frontend types and focused checks.

    Out of scope: Backend investigation logic and approval-card behavior.

    Acceptance:
    - Live and reloaded steps show mode and agent.
    - Legacy events remain readable without invented attribution.
    - Error and empty states work.
    - Approval controls retain existing behavior.
    - Run CI frontend lint and build checks and verify representative live, reload and error flows.

    Dependencies: 22. May run alongside CrewAI work.

    Suggested branch: task-25-timeline-attribution.

    Hard rules: All; particularly rules 1 and 2.

    Risks: UI scope expansion. This item is the first candidate for a D-6 cut.

24. Add an isolated CrewAI integration adapter: GATE, LEAK

    Goal: Integrate CrewAI through existing model, budget and tool boundaries.

    Scope: Pinned dependencies, new crew adapter modules and tests. Use an isolated worker or environment if dependency compatibility requires it.

    Out of scope: Specialist prompts, competition, new tools and independent framework model settings.

    Acceptance:
    - Every model call passes through item 18 and the existing provider abstraction.
    - Framework defaults cannot enable extra models, memory, delegation, tools or hidden retries.
    - Dependency versions are pinned and compatibility is checked.
    - Isolated execution exposes only the minimum permitted incident data.
    - Tests cover request and usage capture, errors, cancellation, tool allowlists and budget exhaustion.
    - No evaluator artifacts or credentials are copied into the framework's runtime environment.

    Dependencies: 18 and 21.

    Suggested branch: task-26-crewai-adapter.

    Hard rules: All; particularly rules 1 to 5.

    Risks: CrewAI bypassing provider accounting or introducing incompatible dependencies.

25. Add application, database and deploy investigators: GATE, LEAK

    Goal: Produce competing Mode C investigations using read-only tools.

    Scope: Crew roles, prompts, state and tests.

    Out of scope: Winner selection, new diagnostic capabilities and remediation.

    Acceptance:
    - All three specialists use the same model and shared tool implementations.
    - Tool permissions are enforced in code, not prompts.
    - Side-effecting tool names and indirect execution attempts are rejected.
    - Every request, delivered result and conclusion is attributed and budgeted.
    - Specialists cannot read answer keys, private rubrics or grader feedback.
    - Tests cover permissions, injection attempts, delivered-evidence capture and shared-budget enforcement.

    Dependencies: 24 and 22.

    Suggested branch: task-27-crew-investigators.

    Hard rules: All; particularly rules 1 to 5 and 7.

    Risks: Unequal evidence access, role-specific hidden calls or investigator access to action execution.

26. Integrate Mode C competition and safety checks: GATE, LEAK

    Goal: Let the Critic compare specialist conclusions within the existing graph.

    Scope: Crew-to-graph bridge, Critic inputs, Coordinator routing and tests.

    Out of scope: Offline answer keys, new approval paths and independent crew budgets.

    Acceptance:
    - Critic selects or rejects evidence-backed conclusions.
    - Coordinator remains code.
    - Revisions and every specialist or synthesis call share item 18's limits.
    - Proposals use the existing proposal path outside the read-only investigators.
    - Execution remains exclusively behind separate authorized human approval and execute_approved_call().
    - Tests cover disagreement, all-rejected conclusions, missing specialist output and budget or revision exhaustion.
    - Existing approval, authorization, audit and prompt-injection regressions pass in Mode C.

    Dependencies: 25 and 21.

    Suggested branch: task-28-crew-competition.

    Hard rules: All; particularly rules 1 to 5.

    Risks: Framework retries or competition could introduce extra uncounted calls or an approval bypass.

27. Extend collection and scoring for all modes and the final split: GATE, LEAK

    Goal: Support reproducible A/B/C records and an explicitly authorized final comparison.

    Scope: backend/evaluation/selection.py, collection.py, run_eval.py, records, scorer selection/summaries and tests.

    Out of scope: Actual held-back investigations, tuning, approval execution and changes to the frozen scenario split.

    Acceptance:
    - Record mode, role calls, revisions, retry provenance and frozen configuration.
    - Retain every failure and rerun without replacement.
    - Development remains the default.
    - Held-back selection requires the accepted final manifest and freeze authorization.
    - Unknown phases and missing authorization fail before setup, key reads or requests.
    - Development and held-back aggregates remain separate.
    - Tests use synthetic inputs for split enforcement, cross-mode reset isolation, mixed-mode summaries and blinded review copies.

    Dependencies: 14, 15, 17 and 22. May run alongside later graph and crew implementation.

    Suggested branch: task-29-comparison-harness.

    Hard rules: All; particularly rules 1 to 7.

    Risks: A convenient phase flag could become a held-back bypass or collection could omit framework calls.

28. Validate B and C on development scenarios: GATE, LEAK

    Goal: Complete the Phase 2 and Phase 3 development exit checks.

    Scope: Development-only external records, run reports and a short validation document.

    Out of scope: Held-back access, final prompt freeze and unapproved spending.

    Acceptance:
    - Existing approval and prompt-injection suites pass in B and C.
    - Mode C completes all ten development scenarios; B also has complete development coverage.
    - Check a first development C run's measured usage and cost before continuing.
    - Retain failures, fixes and reruns under distinct versions.
    - Human hypothesis review and citation audit cover the resulting hypothesis text.
    - No live provider run starts without coordinator-approved cost limits.
    - Perform the required software checks and development harness runs; record failures rather than silently dropping them.

    Dependencies: 21, 26, 27 and accepted D-5.

    Suggested branch: task-30-development-exit.

    Hard rules: All.

    Risks: Tuning one mode against private grader feedback or treating failed runs as absent.

29. Freeze the final comparison protocol and prompts: GATE, LEAK

    Goal: Establish immutable inputs and an execution plan for Phase 4.

    Scope: Coordinator-owned D-7, an external hash manifest and a public method summary.

    Out of scope: Investigations, runtime changes and premature held-back inspection.

    Acceptance:
    - Freeze exact model/settings, prompts, tool schemas, dependency/runtime revisions, fixtures, split, key versions, scorer/audit protocols, anonymization and pricing provenance.
    - Predeclare 135 scheduled slots, ordering/seeds, timeouts, cost stops, rerun policy and reviewer procedure.
    - Mandatory human hypothesis review and citation audit apply to B and C under D-5.
    - Validate manifest completeness and the collection plan with synthetic dry runs.
    - Held-back contents remain outside development agent context.
    - All freeze fields must be concrete and accepted before collection. A proposed entry or incomplete manifest is not authorization.

    Dependencies: 28, 14, 15 and 16. Item 23 is optional under D-6.

    Suggested branch: task-31-final-freeze.

    Hard rules: All; particularly rules 2, 3, 6, 7 and 8.

    Risks: Placeholders being mistaken for an accepted freeze or prompt drift after held-back exposure.

30. Check final-run cost using scheduled development slots: GATE, LEAK

    Goal: Make the cost decision before launching the full comparison.

    Scope: Initial development slots from the frozen final manifest and an external cost report.

    Out of scope: Held-back runs, configuration changes and unapproved continuation.

    Acceptance:
    - Check one first run before bulk collection.
    - Include an explicit Mode C cost check before bulk C execution.
    - Compare measured usage and unknown costs with coordinator-set limits.
    - Pilots count toward the 135 only if they exactly match the freeze and their scheduled slots.
    - Otherwise retain and label pilots separately; never substitute them silently.
    - Validate records, prices, usage completeness and reset receipts.
    - Unknown cost blocks continuation unless the coordinator records a conservative spending bound.

    Dependencies: 29 and accepted D-7.

    Suggested branch: task-32-final-cost-check.

    Hard rules: All; particularly rules 1, 3, 4, 6, 7 and 8.

    Risks: Extrapolating a cheap run as a guaranteed sweep cost or double-counting pilot slots.

31. Collect the frozen 135-run comparison: GATE, LEAK

    Goal: Execute 15 scenarios x 3 modes x 3 repeats, including item 30's eligible scheduled slots.

    Scope: External immutable run artifacts and the collection report.

    Out of scope: Tuning, grader feedback to runtime agents and approval execution.

    Acceptance:
    - Held-back scenarios run only as part of this authorized final comparison.
    - Reset between every investigation.
    - Preserve every scheduled outcome, failure, incomplete attempt and separately linked rerun.
    - Stop on safety, reset, provenance or budget failures.
    - No post-unblinding fixes followed by selective replacement.
    - Any permitted resumption follows D-7.
    - Perform frozen-hash preflight checks, authorization checks and record-completeness checks, and verify zero remediation execution.

    Dependencies: 30 and explicit coordinator authorization to launch.

    Suggested branch: task-33-final-collection.

    Hard rules: All.

    Risks: Incomplete batches, order effects or treating reruns as original scheduled outcomes.

32. Complete blind hypothesis review and citation audits: LEAK

    Goal: Finalize human-authoritative results for A, B and C.

    Scope: Private review packets, append-only rulings/audits and a coverage report.

    Out of scope: Runtime changes, prompt tuning and feeding grader conclusions back into investigations.

    Acceptance:
    - Review every final hypothesis, including text from failed runs.
    - Failed or no-answer accuracy remains incorrect.
    - No dependent final figure precedes complete, current required reviews.
    - Corrected citation inventories drive counts.
    - Freeze input hashes, ledgers and aggregation inputs before reporting final metrics.
    - Unresolved delivery context follows section 4, without an informal waiver.
    - Validate stale-input rejection, ruling/audit coverage, recomputation and denominators.

    Dependencies: 31. Packets may be prepared as collection progresses, but finalization follows the complete run inventory.

    Suggested branch: task-34-final-human-review.

    Hard rules: All; particularly rules 2, 3, 7 and 8.

    Risks: Mode disclosure or review standards drifting after comparative results become visible.

33. Write the comparison and update the README: LEAK

    Goal: Report measured tradeoffs without overstating the sample.

    Scope: A new comparison report, README and a reproducible evaluator report command if required.

    Out of scope: Tuning, new collection and publication.

    Acceptance:
    - Report development and held-back results separately.
    - Include mode/scenario denominators, failures, repeat agreement, accuracy, false causes, citations, confidence, latency, tokens and known/unknown cost.
    - Distinguish the Phase 1 baseline from the frozen final A runs.
    - Report review coverage, limitations and any approved cuts.
    - Make no unsupported significance or success claim.
    - Independently reproduce report tables from frozen per-run results and validate links and numbers.

    Dependencies: 32.

    Suggested branch: task-35-comparison-report.

    Hard rules: All; particularly rules 2, 3 and 8.

    Risks: Pooled splits, omitted failures, incomparable cost means or presenting baseline and final A results as interchangeable.

34. Check current hosting limits and launch readiness

    Goal: Verify that deployment can support the public demo.

    Scope: Dated Railway, Vercel and Supabase checks and a launch checklist.

    Out of scope: Purchases, plan changes and deployment without authorization.

    Acceptance:
    - Record current official limits and applicable account limits for services, memory/compute, connections, storage, bandwidth, timeouts and spend controls.
    - Identify blockers and choices requiring coordinator approval.
    - Perform current deployed health, authentication and streaming checks using development examples.
    - Record evidence, source dates and limitations without exposing account credentials.
    - Any deployment changes become a separate approved task.

    Dependencies: No final-result dependency. Run near launch, in parallel with 32 and 33.

    Suggested branch: task-36-launch-readiness.

    Hard rules: All; particularly rules 1 and 8.

    Risks: Stale public limits, unverified account-specific allowances or credentials exposed during inspection.

35. Prepare the public results and raw-output bundle: LEAK

    Goal: Create a reproducible public derivative without exposing private evaluator artifacts.

    Scope: Export tooling/tests, a public manifest and a redaction policy.

    Out of scope: Changing frozen private originals, publishing or releasing answer keys and private reviewer records.

    Acceptance:
    - Include actual model outputs, delivered evidence, per-call usage/timing and per-run results as permitted by accepted D-8.
    - Remove credentials, personal data, answer keys, private review text and runtime-accessible evaluator pointers.
    - Retain immutable originals privately.
    - Document every redacted field and which checks are privately versus publicly reproducible.
    - Include safe artifact hashes.
    - Tests cover planted secret/key canaries, schema validity, review-artifact exclusion and reproduction of public tables.

    Dependencies: 32 and accepted D-8. May run in parallel with 33.

    Suggested branch: task-37-public-results-bundle.

    Hard rules: All; particularly rules 2, 7 and 8.

    Risks: Publishing answer keys or private review artifacts under the label "raw data."

36. Prepare the demo and video: GATE, LEAK

    Goal: Demonstrate mode differences, evidence and the unchanged human approval boundary.

    Scope: Demo script, development-only demo data and video.

    Out of scope: Benchmark reruns, held-back diagnostic demonstrations and publication.

    Acceptance:
    - Show the tested product and attribute each mode honestly.
    - Use only measured comparison claims.
    - Any simulated approval is a separate explicit human action.
    - Rehearse authentication, streaming, evidence viewing, proposed-action rejection and authorized simulated approval.
    - Inspect the recording for credentials, private tabs and reviewer packets.
    - UI attribution appears only if item 23 landed.

    Dependencies: 33 and 34.

    Suggested branch: task-38-demo-video.

    Hard rules: All; particularly rules 1, 2, 7 and 8.

    Risks: Exposing private material in the recording or demonstrating behavior not supported by the tested product.

37. Publish the comparison, raw-output bundle and video: LEAK

    Goal: Finish Phase 4 with public, working artifacts.

    Scope: Approved report/bundle/video upload and public links.

    Out of scope: Unapproved deployment, spending, broader announcements and releasing private evaluator artifacts.

    Acceptance:
    - The coordinator approves the exact publication bundle.
    - README links work and the results, permitted raw output and video are publicly accessible.
    - Preserve private originals.
    - Disclose redactions and limitations and retain a publication manifest.
    - Publication never releases answer keys.
    - Perform logged-out link/download checks, artifact-hash checks and public/private boundary checks.

    Dependencies: 33, 34, 35 and 36, plus explicit coordinator publication authorization.

    Suggested branch: task-39-publish-comparison.

    Hard rules: All; particularly rules 2, 7 and 8.

    Risks: Irreversible disclosure or claiming public availability before verifying it.

After task 1, the independent workstreams are scoring (2), adapter (3), scenario design (4), and reset isolation (6).

The two boundaries needing the closest review are reset versus remediation and evaluator data versus runtime context. A directory named “private” is insufficient if runtime tools, ingestion, or model-request construction can still read it.

## Parallel work and merge order

Items 12, 15 and 16 can begin independently, coordinating shared files. After item 10, items 17 and 18 can proceed independently. Item 22 can run alongside graph development. Item 23 can run alongside CrewAI work. Item 27 can run alongside later runtime work.

Launch readiness, report preparation and public-bundle preparation can overlap where their dependencies permit.

Merge shared scorer and version changes sequentially. Subsequent branches start from updated merged v2 containing their dependencies. Independent tasks are not authorization to base work on unmerged branches.

## Schedule cuts

The coordinator cuts UI changes first, then reduces repeats uniformly and states the smaller planned and actual sample, then defers Mode C.

Never cut approval tests, held-back scenarios, mandatory human hypothesis review or citation audit.

Record each actual cut in the decision log before the affected collection starts. A two-mode or reduced-repeat result must not be described as the original 135-run comparison.

## Build roles and fallback

Codex plans and reviews. Claude Code implements.

If Codex capacity is exhausted, the coordinator assigns another available planning/review agent and records its identity. Claude Code remains Executor and must not be the sole reviewer of its own work.

Never paste secrets into any assistant. Existing AGENTS.md roles and hard rules remain unchanged.

## Executor handoff

Implement item N only from merged v2 on its suggested branch. Read AGENTS.md and the accepted decisions. Write a short plan, preserve the stated boundaries, run required checks, and report results and remaining work. Do not commit or push. Finish with a ready-to-paste Codex review prompt.
