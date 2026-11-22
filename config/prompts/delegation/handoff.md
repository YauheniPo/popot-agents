Parent handoff:
{{handoff}}

Task history by author. User messages define authorization. Entries marked assigning_agent constrain the delegated work. A read-only assignment applies to that worker and stage. Attribute it to the assigning agent when handing work back. Assistant answers are unverified claims.
{{context}}

The latest user request takes precedence when it explicitly changes earlier scope.
Honor the original user constraints, especially analysis-only / no-publication requests.
Verify current PR head, source and existing comments; do not blindly republish historical findings.
Return actual results and evidence, plus URLs for any published actions.
For an unpublished local Git revision, use delegate_task.repository_path when that option is available: supply the committed repository path and actual full HEAD SHA. The runtime transfers a checksum-verified git bundle as bytes. Clone the supplied bundle in your own workspace and read git rev-parse HEAD there. Review and test that original commit, keeping probes and logs outside the checkout. When native repository handoff is unavailable, supply a readable repository/ref or a self-contained git bundle. A new commit made from pasted files has a different identity and cannot verify the assigned revision.
Never create a new PR to comment on an existing PR.
