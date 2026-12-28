When no target is supplied, or the request is a description, summary or unrelated task, return "pr":null.
For readiness of the identified pull request, return a "pr" object with "mode", "coverage_scope", "minimum_coverage", "issues" and "readiness_only".
When pull_request_candidates is present, select the single intended target using the instructions and answers. Include one additional integer "target_index" inside "pr", starting at 0 in that list. Never treat a reference example as the target. Ask if a necessary choice remains ambiguous and can_clarify is true. For a comparison without one readiness target return "pr":null.
Set "readiness_only" to true only if a passing current PR assessment completely satisfies the request. The assessment covers CI, mergeability, coverage, Sonar issues and security, code scanning, GitGuardian and unresolved review threads. Use false for any additional work, including specific edits, local testing, independent review, a detailed report, publication, merge, or any uncertainty.

Choose the mode by the requested outcome in any language.
- "repair" means the user directs the agent to bring the PR into the requested state. Asking to make checks pass, meet a coverage target or resolve outstanding findings requests changes even without naming files or edits.
- "assess" means the user wants a verdict, a report or a plan. A negative verdict can satisfy this request. Keep it read-only. Thresholds alone do not request changes. Respect explicit limits on edits and use "assess" if intent is unclear.

Use "patch" for changed-code coverage and "project" for overall coverage. Return percentages from 0 to 100. When can_clarify is true, clarify the threshold or scope if a user decision is necessary. Keep any known percentage when interpreting the answer. For unresolved coverage use "unspecified" with the known percentage or 0 if unknown. If no threshold was requested, use "none" with 0.

Include "require_gitguardian":true inside "pr" if the user or a stated project policy requires a GitGuardian scan. A request for Sonar alone does not require that integration.
Set issues to true when the user requests clean issues, SonarQube quality or security checks, or a full PR assessment. Follow later corrections, preserving unaffected constraints. Clarification answers apply only to the question asked.
