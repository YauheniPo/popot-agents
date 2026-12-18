PR repair stalled for {{rounds}} of {{limit}} rounds with no observed checkout change or new PR check. AX stops this attempt at the limit.

Use the findings and source already inspected. If a fix is authorized and supported by the evidence, make one focused change or add its regression test now, then run the relevant check. For existing changes, verify the diff and run the missing check. Avoid repeating broad diagnostics.

If a handoff path is missing, use the path already found in this checkout or locate it once with git ls-files. If you cannot proceed safely, report the specific blocker and the missing evidence or permission. Preserve unrelated work and all publication rules. Never make a cosmetic edit just to reset the counter.
