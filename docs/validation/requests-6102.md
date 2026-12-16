# psf/requests #6102 — HTTPDigestAuth fails on non-latin credentials

**Status: reproduced on upstream main; a candidate fix was verified locally, with RFC 7616/5987
as the behavioural oracle.** The issue is still open upstream; no upstream write was made.

| | |
|---|---|
| Issue | [psf/requests#6102](https://github.com/psf/requests/issues/6102) (open, label Bug, opened 2022-04-04) |
| Repo HEAD | `76dfda3dbbe33933fa68700320ad889a3b97aa6a` (2026-12-03, `main`) |
| Date | 2026-12-16 (Asia/Shanghai) |
| Agent time | ~15.5 minutes wall clock, ~45 tool runs, 11 pytest runs |
| Verdict | PASS |

## What the issue says

Digest authentication with non-Latin usernames/passwords fails. The reporter showed that
`HTTPDigestAuth('Ondřej'.encode('utf-8'), 'heslíčko')` sends a header containing the bytes repr
`b'Ond\xc5\x99ej'`, and that plain `str` credentials also produce a broken header. The issue
thread contains conflicting advice (including passing UTF-8 bytes); the run chose an explicit
wire-format oracle rather than copying one of the suggestions.

## Test written (red on HEAD)

[test_digest_auth_non_latin.py](requests-6102/test_digest_auth_non_latin.py) — nine offline tests:

- unit tests against `build_digest_header` with no-qop/RFC 2617 and qop=auth challenges;
- an end-to-end round trip through the loopback `tests.testserver` (no external network).

On clean HEAD: **8 failed, 1 passed** (the ASCII guard passes). Observed failures include:

- the header is not ASCII for `str` credentials, and sending it raises `UnicodeEncodeError: 'latin-1'`;
- UTF-8 `bytes` credentials emit `username="b'Ond\xc5\x99ej'"` and hash the bytes repr (observed
  `4b0879...` instead of the RFC vector `3d8d3a...`).

## Candidate fix (green)

[fix.patch](requests-6102/fix.patch) (+47/-3, `src/requests/auth.py`):

- compute A1 over the real credential octets;
- encode non-Latin usernames with RFC 7616 / RFC 5987 `username*=UTF-8''...`;
- keep ASCII / Latin-1 cases unchanged.

Verification: `git apply --check` on clean HEAD; the nine new tests pass; the full
`tests/test_lowlevel.py` plus the new test = **29 passed**; `httpbin` tests matching `-k DIGEST` = **9 passed**.
The repository was reverted to clean HEAD afterwards.

## Notes and pitfalls

- An open PR referenced from the issue (#6772) only fixes the bytes-repr/A1-hash part; the header
  is still raw Unicode and fails 8/9 of these RFC/E2E tests, and it breaks some Latin-1 cases.
  Distinguish an 'issue-intent oracle' from a 'PR-claim oracle' and surface the mismatch.
- The `qop=auth` challenge carries a random `cnonce`; never compare whole headers — use no-qop
  vectors or recompute from the transmitted `nc`/`cnonce`.
- Windows PowerShell 5.1 pitfalls: `$ErrorActionPreference=Stop` and git's stderr can make a
  successful clone return 1; redirects/`Tee-Object` default to UTF-16LE; `Out-File -Encoding utf8`
  adds a BOM that breaks `git apply`; Python stdout is GBK unless UTF-8 is forced.
- Full `test_lowlevel.py` needs `pytest-httpbin`, `httpbin`, `trustme`, `pytest-mock`, `PySocks`
  (~99s install); this new test needs only pytest and requests.
- An editable install can shadow PR worktrees; use `PYTHONPATH` or a separate venv.
- Confidence: high on reproduction and the PR #6772 assessment; medium-high on the RFC oracle;
  medium on the candidate fix (unreviewed; Latin-1 bytes/str ambiguity documented).

