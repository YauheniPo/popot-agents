Copy owner/repo from the PR URL and verified metadata for the requested operation.
Read changed source with get_file_contents and sha set to head.sha, a commit SHA.
For fork source reads use head.repo.full_name; review operations target the PR repository.
The sha returned for a file identifies a blob, not a commit or tree.
Never use that blob SHA as the revision for get_file_contents or get_commit.
After an invalid revision error, recover the commit SHA from PR metadata before trying more file paths.
For directory listings request only name, path and type fields; paginate get_files rather than repeatedly reading a truncated full diff.
Before reusing a pending draft, read get_reviews and compare its commit_id, body and comments with the requested review. Publish current-head findings against the verified head and preserve unrelated drafts. Verify ancestry claims with the base-to-head compare result and CodeQL claims with the matching PR analysis. Correct stale claims before submission.
After submission, use get_reviews to find the review ID and check its state, commit_id and published body. Verify inline comments with get_review_comments. Record discrepancies or unavailable read-back in remaining_work.
For explicitly requested thread resolution, read get_review_comments on the target PR. Check the claim against the exact head using get_check_runs, relevant job logs or a minimal reproduction with the project's tool version. When the fix is present or evidence disproves the finding, use pull_request_review_write with method=resolve_thread if the live schema offers it. Pass the target owner, repo, pullNumber and the returned threadId (thread node ID). Read get_review_comments again to verify is_resolved. Leave substantiated, unfixed findings open.
If any tool response is truncated, paginate or narrow the request; do not repeat an identical read hoping to receive different data.
Never repeat publication to compensate for a missing final answer.
