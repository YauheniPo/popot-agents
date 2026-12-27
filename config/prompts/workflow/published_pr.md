Post-push PR observation: {{observation}}
If either observation is missing, use a permitted read-only tool or delegate the read. Read the PR head, then get_check_runs. If the check runs omit head_sha, read the head again to bind the checks to the same commit.
For pending CI, use pr_readiness with background=true while doing independent work or wait_for_ci=true when ready to wait. Avoid duplicate watches. Inspect failures and continue authorized corrections. After changes, check the new SHA.
