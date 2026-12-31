---
name: runtime-evals
description: Run and analyze Phoenix runtime evaluations, audit trace completeness and interpret Grafana eval dashboards and harness baselines. Use for evals, dashboard comparisons, trace quality, agent latency/token errors, or before/after harness comparisons.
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
The separate trace dashboard is `http://127.0.0.1:3002/d/popot-trace-evals`.
Its `popot_eval_trace_workflow`, `popot_eval_trace_cohort` and
`popot_eval_trace_info` gauges are published by the host's runtime command with
--publish-metrics or by run-all.sh; writing Phoenix annotations alone does not
publish Prometheus gauges. Keep these receipts separate.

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

## Grafana experiment comparisons

The user dashboard is `http://127.0.0.1:3002/d/popot-evals`. Analyze its data
through `project_inspect(kind=metrics, parameters={query:...})`; the tool reaches
Prometheus inside the cluster. The browser's loopback URL is for the user,
not the worker. Dashboard analysis uses these metric reads rather than starting
a new evaluation or Holmes job.
The collapsible sections are Обзор запуска, Качество результата, Оценки judge и
агента, Токены, Время выполнения, Действия harness, Ошибки и повторы, Параметры и
ссылки. Each metric's raw value and normalized improvement are side by side.

1. Identify the requested `series`, `experiment` and `baseline` from the URL or
   question. If absent, discover recent series with
   `last_over_time(popot_eval_progress{metric="completed_runs"}[7d])`, then scope
   subsequent queries to one exact series. Query `popot_eval_info` for the
   experiment names, model, parameters, revision and Phoenix links.
   Its `display_name` matches Phoenix and includes the model, reasoning, run ID
   and Phoenix experiment number. Standard runs use `-evals-` and regraded
   copies use `-judge-v2-`. Use the corresponding `experiment` key in PromQL selectors
   and baseline filters. Historical keys retain the old name. Use the latest
   `display_name_updated_at_seconds` when multiple display names exist for a key.
   Before Phoenix import, a running capture has a provisional execution ID.
2. Read `last_over_time(popot_eval_progress{series="<id>"}[7d])` and
   `last_over_time(popot_eval_comparison{series="<id>",baseline="<name>"}[7d])`.
   Require complete planned/completed counts and comparable=1 before ranking.
   `verdict`: -1 worse, 0 same, 1 better, 2 tradeoff, 3 insufficient data.
   Use a lookback covering both experiment timestamps within retention, adjusted
   to the user's requested time range. The 7d queries are examples. Historical gauges require
   `last_over_time`; an empty instant sample does not establish a missing run.
   Missing Prometheus history does not establish loss of Phoenix experiments and saved reports.
   Check the requested time window first, then native Phoenix experiments/runs,
   their annotations and any supplied frozen config/report files. These sources
   have separate retention. If needed files are on the deployment host, name
   that access boundary. Declare comparison impossible only when the required
   evidence is unavailable from all accessible sources, not from an empty panel.
   Pairs from different matrix runs are not published automatically. If the
   requested pair has no comparison series, report that missing calculation;
   raw metrics can still be inspected. The deployment host can calculate and
   publish it with `python3 -m evals.compare <baseline-dir> <candidate-dir> --publish`.
   This host command is outside your worker's tools; preserve the requested
   baseline rather than substituting an available comparison.
3. Read matching `popot_eval_value` and `popot_eval_improvement` with exact
   series/experiment/baseline selectors and the same lookback. Raw quality,
   functional success and judge scores improve upward; tokens, elapsed time,
   steps, requests, tools, retries and errors improve downward. Improvement Δ
   already normalizes direction: `experiment − baseline` for quality and
   `baseline − experiment` for costs/errors. Positive Δ is better; do not invert
   it again. These are absolute differences; percentage scores use percentage
   points. `self_score` is a separate self-report, with no improvement verdict.
4. Report quality and efficiency separately; fewer tool calls or tokens can
   accompany a failed task. Missing values remain unknown. In Phoenix verify
   case/repetition coverage, model pin, worker image, suite hash and
   `judge_fingerprint` before comparing judge scores. Judge v1 omitted the
   follow-up phase of session_resume: use its judge-v2 regraded copy; preserved
   historical self-assessments retain their original rubric. A changed judge
   makes judge_score and judge_tokens noncomparable; other independently measured metrics
   remain comparable when their own evidence and matching-case checks pass.
   Different tasks do not establish a model ranking. Inspect experiment metadata,
   including telemetry_verification notes, for historical import limitations.
   Corroborate a child's failure with saved execution-state/failure receipts;
   successful root recovery does not turn the failed child attempt into success.

Finish with the dashboard/Phoenix links, selected scope and time window,
metric queries and values, improvements, regressions, and missing evidence.

Use native Phoenix schema/query tools for further bounded trace/annotation
queries. Corroborate current execution with `project_inspect(kind=sessions)`,
provider usage with `kind=models`, and service health with current metrics.
Run Holmes for Kubernetes investigations. These tools supply different evidence;
an eval summary does not establish cluster health or model benchmark quality.
