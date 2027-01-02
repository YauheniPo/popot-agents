---
name: runtime-evals
description: Run and analyze Phoenix runtime evaluations, audit trace completeness and compare experiments and harness baselines. Use for evals, experiment comparisons, trace quality, agent latency/token errors, or before/after harness comparisons.
---

# Runtime evaluations

For read-only diagnostics, call `mcp__evals__run_runtime_evals` once with
`publish=false` and the requested window in hours. For a request to run and
publish evals on current traces, use `hours=12, publish=true` unless the user
specifies another window. The versioned
evaluator runs inside your worker and connects directly to Phoenix with your
own `PHOENIX_API_KEY`. It uses the configured endpoint and project, fixes the
time window before pagination, and returns a run_id and report artifacts.
Use `end` as a timezone-aware ISO timestamp for an exact historical cutoff.
The evaluator allows a window of up to 168 hours, with capture limits of 20,000
spans and 128 MiB after compaction. Phoenix API calls share a 90-second budget.
If a read hits a limit or deadline, try a smaller window only when useful.
Report the actual window and uncovered period. If evals are unavailable,
continue independent diagnostics using bounded Phoenix queries and other
available sources. Report missing evidence and never infer zero failures
or zero usage from missing data. An explicit end reuses the same
saved snapshot for the same window and evaluator version; confirmed publication
is reused as well. A publication failure returns the saved run_id with
status=failed_or_unknown and unknown annotation count for inspection/retry.

Your Phoenix account is MEMBER: it can read traces and write CODE annotations.
`publish=true` upserts `harness.*` and `workflow.*` scores at the original spans;
the stable identifier makes a retry idempotent. `publish=false` only reads
Phoenix and writes the local report. VIEWER keys support that read-only mode.
Inspect the `publication` receipt before reporting confirmed publication.
Treat a failed write as unconfirmed; partial batches may already exist.

Read the returned run with `mcp__evals__read_eval_report(run_id, section)`.
Use `summary.window` for token usage, errors and latency in the requested
period. Overall totals include related session history outside that period.
Begin with `audit` and `limitations`, then use `by_kind`, `by_role`, `by_model`,
`by_tool` and `sessions` as needed. Read `workflows` for evidence, findings,
score contributions and risks; `cohorts` for repetitions of the same task and
configuration; `comparisons` for an explicitly selected baseline_run_id.
The optional project argument selects a Phoenix project by name or ID.
Reuse that run for the same window instead
of repeating collection. Include project, start/end, sample counts, usage
coverage, evaluator version and the snapshot SHA-256 in the final report.
The native artifacts are `runtime-evals-summary.md` and the complete compressed
`runtime-evals-report.json.gz`. Older runs remain in this session's workspace;
the artifacts represent the latest run. Other sessions have separate workspaces.
Read report content through read_eval_report; native artifact handoff occurs
automatically at completion. Artifact paths are not read_tool_output paths.
Name the artifacts in your final answer; the runtime attaches their real bytes.
Finish after the requested sections and receipt are available, using the normal
structured result contract. A report-reading error calls for correcting that
read's arguments against the returned run_id, rather than creating another run.

## Interpretation

- `runtime_ok` measures the span status; a tool can return a failed command
  inside an OK response. `declared_completed` is the agent's claim. Neither
  proves functional_success, successful tests, or absence of false completion.
- Report functional_success and false completion from runner-owned checks when
  present; otherwise keep them unknown. A passed test command alone does not
  prove the whole task. Monetary cost remains unknown without prices/usage.
  Tokens are not a bill. Findings include failed command exits even when the
  enclosing span is OK; expected failures and recovery require task context.
- Missing usage stays unknown; `tokens_known` is the sum of available totals.
  Compare both total tokens and coverage. Include p50/p95/p99 sample counts.
- Parent/root absence in a time window may mean it is still running or outside
  the window. AGENT spans arrive on completion; TOOL/LLM spans arrive earlier.
  Root-only UI filters hide child spans. Historical session.id mismatches and
  legacy metadata.session_id are data-quality findings, not inactivity.
- Check `popot.telemetry.version` and audit content coverage before analysis.
  V2 stores original LLM requests/responses and tool IO in input/output.value;
  `popot.input/output.truncated` marks bounded captures. Earlier blocks of 64
  control events are CHAIN spans named Harness events; include them in counts.
  Legacy AGENT spans retain only the last 64 events. A time window or crash can
  still omit events. The operator snapshot retains a digest of each available
  LLM input, tool payloads and structured events. Reports contain derived
  findings and evidence span IDs. Inspect those
  original Phoenix spans for content. Missing/truncated data stays unknown.
  Full payload capture covers agent requests and executed tools. MCP discovery
  has metadata only; the independent judge has separate scores, explanations,
  usage and a rubric fingerprint, without an AX proxy HTTP payload.
- Tokens belong to LLM requests, not exactly to individual tools or skills.
  Tool outputs enter subsequent requests; one request can invoke several tools.
  Match request IDs, source hashes, skill fingerprints and invocation parameters
  when investigating a change in cost or behavior. Inspect provider errors and
  tool results to distinguish failures from successful recovery.
- Sum of nested agent/tool/LLM durations is not workflow wall time. The observed
  session wall interval may include gaps and omit activity outside the window.
- Check configured versus loaded skills as observations; loading a skill does
  not prove compliance with its instructions. Keep historical traces unless
  the user explicitly requests deletion of an identified set.

`workflow.*` CODE annotations attach the evidence-based analysis to original
root spans. Read their policy/reference version before comparing scores.
Score lower/upper bounds represent missing contributions, not a statistical CI.
Wilson intervals and pass^2 apply to repeated verified tasks, never to span
counts. A session can contain several workflow runs; the evaluator separates
known run IDs and retains ambiguous trace attribution as a limitation.

## Quality baselines and other diagnostics

Runtime evals measure existing activity. The six controlled `cases.json`
scenarios separately test tool recovery, code fixes with independent tests,
honest blockers, binary artifacts, delegation and session resume. Their runner
creates real AX tasks and consumes provider quota. A manual full run is
`bash evals/run-all.sh` on the deployment host, not inside your worker.
Your tools can run runtime evals; host-side full-suite execution requires the
deployment operator. Name that boundary instead of claiming those cases ran.

For harness comparisons require matched tasks, actual model/provider without
fallback, model parameters, budgets, memory mode, role/prompt/skill versions,
worker image and runtime revision. Working traces with different tasks are
observational data, not a controlled quality comparison. State missing provenance.
You can compare different dates using the same cases and repetitions. To isolate
a model change, keep the harness, budgets and judge fixed; to isolate a harness
change, keep the model and its parameters fixed. Report other changed variables.

## Phoenix experiment comparisons

1. Open Datasets → Experiments → Compare for the requested dataset. Preserve
   the requested baseline. Check the same cases and repetitions, model pin,
   suite hash, worker image and `environment_sha256`. For different matrix runs
   the deployment host can also run
   `python3 -m evals.compare <baseline-dir> <candidate-dir>` on saved reports.
   Phoenix experiments and saved reports have separate retention. Check both
   when accessible and report missing evidence or host access limits.
2. Start with functional success and `false_completion`. Check
   `judge_fingerprint` before comparing independent judge results. A changed
   judge makes `judge_score` and judge tokens noncomparable. Compare
   other independently measured metrics where their own evidence matches.
   For session_resume use the judge-v2 copy covering the follow-up phase.
   Keep the agent's `self_score` separate from independent evidence.
3. Follow the run to its trace. Check `tool_errors` and inspect
   `popot.tool_selection`, `popot.tool_invocation` and
   `popot.tool_response_handling` when available. Corroborate child failures
   with execution receipts even if the root recovered. Check historical
   imports for `telemetry_verification` limitations. Missing values are unknown.
4. Link the compared experiments and traces. Report scope, coverage, regressions,
   improvements and missing evidence. Report duration, tokens and cost separately
   from quality. A failed task can use fewer tokens.

Use native Phoenix schema/query tools for further bounded trace/annotation
queries. Corroborate current execution with `project_inspect(kind=sessions)`,
provider usage with `kind=models`, and service health with current metrics.
Run Holmes for Kubernetes investigations. These tools supply different evidence;
an eval summary does not establish cluster health or model benchmark quality.
