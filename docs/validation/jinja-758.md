# pallets/jinja #758 — deepcopy(Template) raises an exception

**Status: reproduced on upstream main; a candidate fix was verified locally.** The issue is still
open and has no merged upstream fix. All five recent linked PRs were closed unmerged (some were
labelled as AI-generated), and the Pallets project has an explicit LLM/AI contribution policy, so
this run produced no upstream PR or comment.

| | |
|---|---|
| Issue | [pallets/jinja#758](https://github.com/pallets/jinja/issues/758) (open, label bug, opened 2017-08-21) |
| Repo HEAD | `5ef70112a1ff19c05324ff889dd30405b1002044` (2025-06-14, `main`; rechecked 2026-12-16) |
| Date | 2026-12-16 (Asia/Shanghai) |
| Agent time | 10m 26s wall clock; core repro + fix about 2–3 minutes |
| Verdict | PASS (reproduction + candidate fix); PR-fix verification not applicable (no merged fix) |

## What the issue says

```python
from copy import deepcopy
from jinja2 import Template

deepcopy(Template(''))
```

Expected a deep copy; actual `TypeError: Template.__new__() missing 1 required positional
argument: 'source'` via `copy._reconstruct` / `copyreg.__newobj__`.

## Test written (red on HEAD)

`tests/test_pickle.py::test_template_deepcopy` ([test.patch](jinja-758/test.patch)). On clean HEAD:
1 failed, 1 passed — the exact TypeError from the issue. The issue's MCVE fails identically
([mcve.py](jinja-758/mcve.py)).

## Candidate fixes (green)

- [fix-return-self.patch](jinja-758/fix-return-self.patch): implement `__copy__`/`__deepcopy__` to return
  `self`. This matches the shape of 4 of 5 upstream attempts. New test: 2 passed; **full suite: 912 passed**.
- [fix-clone.patch](jinja-758/fix-clone.patch): a distinct-clone variant was also verified.
- A clean-room replay from the combined patch passed; the repo was restored to clean HEAD.

Caveat from the issue discussion: returning `self` means copies share `environment`/`globals`;
a fully independent copy would need more work (rebinding generated render functions). The test
deliberately avoids identity assertions.

## Pitfalls found

- No merged fix exists; only candidate-fix verification. The tool/agent must not open PRs on this
  repository because of its AI contribution policy.
- Discovery: unauthenticated GitHub API timeline requests hit the 403 rate limit; some linked PRs
  were only discoverable from the issue HTML and via `git fetch pull/N/head`.
- Windows PowerShell 5.1 `Tee-Object`/`Out-File` defaults to UTF-16LE, which makes patches fail
  `git apply`; use `git diff --output=...` or Python with UTF-8.
- `tests/conftest.py` imports `trio`, so even synchronous tests need `trio` installed.
- Copy semantics remain an upstream design question.

