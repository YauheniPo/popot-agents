# Browser checks

Use the supplied reachable application or run it locally from the assigned revision. Obtain sources in your own workspace. Other workers' paths are private. Check the project's startup instructions and installed dependencies first.

Use Python Playwright with headless Chromium. Exercise the requested behavior and verify the resulting UI. Pick relevant viewport sizes and failure cases. Keep credentials and sensitive data out of commands, screenshots and reports.

Save screenshots and reports under `/workspace/artifacts` and return their paths with the actual commands and results. Distinguish application failures from missing dependencies or unavailable access. Report unexecuted checks and any remaining blockers.
