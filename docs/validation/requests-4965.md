# psf/requests #4965 — response read error is forgotten

**Status: reproduced on upstream main; a candidate fix was verified locally.** The issue is still open upstream; no upstream write was made.

| | |
|---|---|
| Issue | [psf/requests#4965](https://github.com/psf/requests/issues/4965) (open, label Bug, opened 2019-02-06) |
| Repo HEAD | `76dfda3dbbe33933fa68700320ad889a3b97aa6a` (2026-12-03, `main`) |
| Date | 2026-12-16 (Asia/Shanghai) |
| Agent time | ~8.5 minutes wall clock, ~45 tool calls |
| Verdict | PASS |

## What the issue says

If reading `response.content` raises because the response stream failed, reading it again should
raise again. In practice the second access returns `b""` and the error is lost — especially
confusing under a debugger that evaluates `content` more than once.

## Test written (red on HEAD)

`tests/test_lowlevel.py::test_response_content_retains_error` ([test.patch](requests-4965/test.patch)).
A deterministic fake raw stream yields `b"partial"` and then raises `ProtocolError`, and is
exhausted afterwards.

- First `r.content` raises `ChunkedEncodingError`.
- Second `r.content` returns `b""`; pytest reports `Failed: DID NOT RAISE ChunkedEncodingError` (0.16s).
- The issue's original loopback test also fails, with `AssertionError: error response has content: b''`.

## Candidate fix (green)

[fix.patch](requests-4965/fix.patch) adds `Response._content_error`; re-raises it at the start of the
`iter_content` generator and stores exceptions raised in the read loop. This keeps the error
replay at the shared read layer instead of only in the `content` property.

- New test passes in 0.02s.
- The issue's original loopback test passes.
- 13/13 offline tests in `tests/test_lowlevel.py` pass; custom behaviour matrix 28/28 (12/28 before the fix); `test_iter_content_wraps_exceptions` 4/4.
- Historical note: an earlier upstream attempt (#5087) was reverted (#5353) for not covering all read APIs; this candidate covers `content`, `iter_content`, `iter_lines`, `text`, `json`, and iteration.

## Pitfalls found

- An always-raising mock does not reproduce the bug: the existing convention (`raw.stream.side_effect = ProtocolError(...)`) makes HEAD pass twice. The fake must model a stream that is exhausted after the failure.
- Unauthenticated GitHub API calls hit the 403 rate limit after roughly ten requests; cache issue data or use a token.
- `pytest-httpbin` was not installed, so tests that take the `httpbin` fixture error during setup; only offline tests were used for verification.
- PowerShell 5.1 `2>&1` plus `$ErrorActionPreference='Stop'` can turn git's progress messages into false failures; check `$LASTEXITCODE`.
- Historical detail: a later fix must handle all read APIs, not just `content`.

