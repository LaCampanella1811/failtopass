# failtopass

**No red, no green.**
**没红过，不算数。**

修 bug 的测试，得先在旧代码上挂一次。挂不了，就别急着说修好了。

failtopass 查的就是这件事：一个修 bug 的 PR，改动过的测试放到 base 上跑，应当红；放到 head 上跑，应当绿。跑完留下一份 Markdown + JSON 报告，红在哪、绿在哪、原始输出是什么，都在里面。

本地 CLI，加一个 GitHub Action。Python 3.10+，运行时不需要装第三方包，MIT 许可。verify 不用模型，工具本身也不联网；`repro` 才需要读 issue、跑你的 agent。

> 现在的状态：仓库已经公开，打了 tag `v0.1.0`（发布 commit `c6f17e3`）；PyPI 上的发行名是 `failtopass-cli`（`pip install failtopass-cli==0.1.0`；`failtopass` 和已有项目 `fail-to-pass` 太像，被 PyPI 拦了；命令和 import 名仍是 `failtopass`）。CI 在发布 commit 上全部通过（Ubuntu 3.10–3.13 和 Windows 3.12），Action 也在真实 tag 上做过冒烟；结果和记录见下面的“验证到哪一步”和 [docs/validation](https://github.com/LaCampanella1811/failtopass/tree/main/docs/validation)。中文文档对应 [English README](https://github.com/LaCampanella1811/failtopass/blob/main/README.md)。

## 为什么

“测试都过了”这句话，信息量没你想的大。

新加的测试可能在修复前的代码上也过，也可能压根没断言到东西。PR 描述是人和 AI 写的，看起来都挺齐整。能说明问题的只有一件事：把它挪回修复前，它得挂。

TDD 的规矩是先红后绿：没见它红过，就不算绿。failtopass 这个名字就是从 fail→pass 来的。

每次 review 都手动做一遍，麻烦，也容易跳过。`failtopass verify` 把这件事变成一条命令。

## 装和跑

仓库已经公开，打了 tag `v0.1.0`。PyPI 上的发行名是 `failtopass-cli`，可以直接装：

```bash
python -m pip install failtopass-cli==0.1.0
# 或者从带 tag 的源码装：
python -m pip install "git+https://github.com/LaCampanella1811/failtopass@v0.1.0"
# 或者克隆下来装本地副本：
git clone https://github.com/LaCampanella1811/failtopass
cd failtopass
python -m pip install -e .
```

PyPI 包名用 `failtopass-cli` 而不是 `failtopass`，是因为后者和已有的 [`fail-to-pass`](https://pypi.org/project/fail-to-pass/) 项目太像，被 PyPI 拦了；命令和 import 名仍然是 `failtopass`。

下面的 Action 示例用 `LaCampanella1811/failtopass@v0.1.0`；固定到某个 tag 或 commit SHA 就行（见 [GitHub Action](#github-action)）。

开始前需要：Git；Python 3.10+；被测项目的测试依赖已经装在你跑 failtopass 的环境里（verify 的临时 worktree 共用这个环境，工具不会建 venv）；`repro` 还需要一个能非交互接受 prompt 的 agent，以及 issue（URL，或者 `--issue-json` 文件）。如果项目是 editable 装的，先看下面“editable install 会骗过 base run”那一条。

要检查的仓库里放一份配置，写在 `.failtopass.toml`，或者写在 `pyproject.toml` 的 `[tool.failtopass]` 下面：

```toml
test-command = "pytest -q {tests}"
# 下面都可选
test-globs = ["tests/**", "**/test_*.py"]
# test-files = ["tests/test_calc.py"]   # 也可直接列文件；test-files 优先于 test-globs
timeout = 900
# summary（默认）| summary-allow-skipped | exit-code
pass-evidence = "summary"
```

配置要提交到 base 上。`verify --base origin/main` 读的是 `origin/main` 那个 commit 里的配置，不读你工作区的，也不读 PR 改过的。测试命令、测试选择、超时、pass-evidence 这些判卷规则，PR 改不了。想临时换命令，用 `--test-cmd`（Action 里是 `test-command`）；显式给的命令行参数盖过 base 配置。`.failtopass.toml` 和 `[tool.failtopass]` 都在时，前者优先。

在仓库里跑：

```bash
failtopass verify --base origin/main
```

`--base` 填目标分支的 ref（分支、tag 或 SHA）；`--head` 默认 `HEAD`。改动文件按 `git diff base...head` 算（从 merge-base 到 head，不是 `base..head`）；base 的 worktree 按 `--base` 检出，再把 merge-base 到 head 的测试/harness 补丁打上去。如果目标分支在 merge-base 之后也改过同一批测试或 harness，补丁可能冲突，这时报 `error` 并在备注里写原因，不会硬猜。命令里的 `{tests}` 会换成改动过的测试文件，按平台加好引号；不写 `{tests}` 就把文件列表接在命令后面。

常用参数：`--test-file PATH`、`--test-glob PATTERN`（都可重复给）、`--timeout 秒`（默认 900 或 base 配置的 `timeout`）、`--pass-evidence summary|summary-allow-skipped|exit-code`、`--fail-on-no-tests`、`--json report.json`、`--markdown report.md`、`--repo PATH`。测试选择按这个顺序生效：`--test-file` > `--test-glob` > 配置 `test-files` > 配置 `test-globs` > 内置命名规则。显式 `--test-file` 指定的路径如果没在 base 和 head 之间改动，会在备注里列出来。被 `--test-file`、`--test-glob` 或配置选中的路径，就算看着不像测试，也当测试对待：打到 base 并交给 runner 跑；harness 文件是例外，不会当测试用例跑。

Python 3.10 没有 `tomllib`，读不了 TOML 配置。这个版本上要显式给 `--test-cmd`，测试选择、超时、pass-evidence 也只能在命令行给；或者装个 `tomli`（`python -m pip install tomli`）。3.11 及以上没这个问题。`repro` 也一样：3.10 上读不了工作区配置，得显式给 `--test-cmd`（选择、超时、pass-evidence 这些参数也走命令行）。测试套件在 3.10 上也需要 `tomli`（CI 会在 3.10 那个 job 里装）；不装的话，13 个 CLI TOML 测试和 1 个 verify TOML 测试会跳过，其他依赖 TOML 的测试会失败（不读 TOML 的那条路本身由 `test_python310_toml_unavailable_note` 覆盖）。

报告默认打印到 stdout；`--json`、`--markdown` 另存成文件，而且文件会先以 UTF-8 写完再打印。长这样（节选）：

```text
# failtopass evidence report

**Verdict: PROVEN (test fails on base, passes on head)**

- base: e9dc71aec2300f38e667f4de9d13ec4b5ebe464f
- head: fb860bd51f05cc607371e3a22a19b328126ba650
- test files: `tests/test_calc.py`
- test harness files: `tests/conftest.py`
- non-test files (not applied to base): `src/calc.py`
- test command: `python -m pytest -q tests/test_calc.py`

## Red: test changes applied to base

### Run on base

- command: `python -m pytest -q tests/test_calc.py`
- exit code: 1
- status: failed
- failure kind: test_failure
- duration: 0.45s

（失败输出尾部）

## Green: full change at head

### Run on head

- command: `python -m pytest -q tests/test_calc.py`
- exit code: 0
- status: passed
- pass evidence: passed
- duration: 0.38s

（通过输出尾部）
```

`--json` 写出来的字段有 `tool`、`tool_version`、`verdict`、`proven`、`base_sha`、`head_sha`、`test_files`、`harness_files`、`non_test_files`、`test_command`、`red`、`green`、`notes`；`red`/`green` 里有 `command`、`exit_code`、`status`、`failure_kind`、`evidence`、`passed`、`skipped`、`failed`、`duration_s`、`output_tail` 等。verify 只在本地建临时 worktree，跑完就删；不建 commit、不开 PR 评论、不打标签、不推送，也不调 GitHub 接口。

### 它怎么判断红和绿

verify 建两个临时 worktree，一个在 base，一个在 head。它把 base 到 head 之间改动过的测试文件挑出来，连同改过的测试 harness 文件（`conftest.py`、`pytest.ini`、`.pytest.ini`、`pytest.toml`、`.pytest.toml`、`tox.ini`、`setup.cfg`、`pyproject.toml`、`.coveragerc`、Jest/Vitest/Vite 配置和 setup、`.mocharc.*`、`package.json`、`tsconfig.json`、Babel 配置、`Makefile`/`makefile`/`GNUmakefile`、`justfile`、`noxfile.py`；按文件名匹配，不区分大小写，完整规则在 `src/failtopass/gitops.py`）打到 base 的 worktree 上，然后用同一条命令分别跑 base 和 head。测试路径里文件名命中 harness 名单的，按 harness 算，不当作测试用例跑。

红的那次跑挂了，还要看是怎么挂的：

- 测试真的跑了、断言失败：`test_failure`，这才算红。
- 测试在收集/启动阶段就加载不起来（import 失败、插件或 conftest 崩了、Go/Cargo/Ruby/TS 构建失败、Node 测试文件找不到模块）：`load_error`，不算证明了 bug。
- 测试命令本身没跑起来（找不到 runner、缺依赖、命令写错）：`environment_error`；跑超时也归到 `error`。还有一类容易漏的：测试全过了，但进程非零退出（覆盖率没达标、`pytest && lint` 里的 lint 挂了，或者 unittest 打出了 `OK`（跑了一轮或多轮）但进程非零），也算环境错误，不给 `proven`。单独起一行、以 `FAILED ` 开头的（比如 wrapper 或测试打印的 `FAILED lint check`）不算 pytest 的失败条目：只有 pytest 真正的 short summary 里、长得像 pytest 条目（nodeid/文件路径）的 `FAILED`/`ERROR` 才算。

判断失败类型，看的是 pytest、unittest、jest 这些 runner 自己打出来的结构，不是拿关键词去整段日志里搜；所以断言里写 `ModuleNotFoundError` 不会被当成加载错误。捕获输出和 `-s` 里也可能出现假的 section 标题、假 block header、collection banner、终端摘要行或 `Interrupted` 行，这些都按结构判断：终端摘要只有在输出最后才算数；`-rN`/`--no-summary` 下没有真正的 short summary，就不拿它当锚点；collection error 必须由最后一个失败 section 之后 pytest 自己的摘要认账（有 `errors` 计数，或者真有一条 short-summary 的 `ERROR` 条目）。pytest 最后一行终端摘要之后打印的东西一律丢掉。还剩两个已知边界：`-rN` 或 `--no-summary` 把摘要压掉时，测试如果在捕获输出里打出一整段像模像样的假失败块，仍可能让一次真实的失败被保守地判成 `inconclusive`；另外，测试自己再打一行终端摘要、后面跟假文本，仍算摘要之后的输入。测试输出和 harness 都算可信代码。pytest 退出码 2/3/4/5 只有在输出里没有失败摘要时才算环境错误；被 make 之类的 wrapper 包了一层、因为测试失败退出 2 的，仍然算 `test_failure`。`node --test`、`vitest`、`jest`、`mocha`、`cargo`、`go` 的命令，不会因为输出里出现 pytest 风格的 section 或 block 就被当成 pytest 来判。

两边都得有“测试真的跑了、而且过了”的证据（下称通过证据）：**exit 0 不够**。有三个模式，由 base 配置里的 `pass-evidence`、`--pass-evidence` 或 Action 输入决定：

| 模式 | 什么情况下算通过 |
|---|---|
| `summary`（默认） | runner 的摘要里至少 1 个真 passed，而且没有 failed/error、skip、pending/todo/ignored/cancelled、xfail/xpass |
| `summary-allow-skipped` | 至少 1 个真 passed，没有 failed/error；skip、xfail/xpass 等允许，但会在报告里注明。全 skip 仍然不算 |
| `exit-code` | 没有可识别的摘要（自定义 runner）：只看 exit 0。摘要里报了 failure、skip、xfail 或没跑测试的，仍然不算 |

能解析的摘要：pytest、unittest、Jest、Mocha、`node --test`、`cargo test`、`go test -v`。Vitest 会被当成已知 runner，Ruby/TypeScript 有加载错误的识别，但它们的“通过摘要”不解析，得用 `exit-code` 或让 wrapper 输出可识别的摘要。Go 要加 `-v`：光看 `ok pkg` 分不出有没有 `t.Skip`，默认不算验证通过，除非用 `exit-code`。

pytest 9 的 subtest（`N subtests passed/failed/skipped`）也会解析：subtest 失败算失败，subtest 的 skip（包括 xfail/xpass）算 skip；subtest 通过不算“至少一个真 passed”。如果进度行之后又出现不止一行 pytest 摘要（比如 atexit 钩子打的，或者 wrapper 把 pytest 跑了两遍），就当成有歧义，不给通过证据；`-s` 下测试在进度行之前打出来的摘要样行会被忽略。unittest 则要求恰好一组 `Ran N tests`/`OK`。

`--no-summary`、`--tb=no -rN` 这类参数把失败细节藏掉了，失败会保守地判成 `inconclusive`，不硬说 `proven`；把输出整个藏掉的（比如 `-p no:terminal`），失败跑算环境错误，绿色跑算没验证。ANSI 颜色码会先剥掉再判断。

## 会给出哪些结论

| verdict | 退出码 | 什么意思 |
|---|---|---|
| `proven` | 0 | 改动过的测试在 base 上是 `test_failure`，在 head 上有正面通过证据 |
| `not_proven` | 1 | 这些测试在 base 上也过，抓不到 bug |
| `inconclusive` | 1 | 证据不够：base 加载失败但 head 通过；base 虽然 exit 0 但没拿到通过证据（且 head 通过）；head 虽然 exit 0 但没拿到通过证据；或者两边都加载失败 |
| `head_failed` | 1 | head 上测试失败；或者 head 加载失败而 base 没有加载失败（base 可能通过，也可能测试失败） |
| `no_tests` | 0（加 `--fail-on-no-tests` 则 1） | 没有新增或修改测试文件；只删测试、只改 harness 也是这个 |
| `error` | 1 | 检查没跑成：ref 不对、配置读不了、补丁打不上、测试命令环境错误、超时、改动的 harness 在 head 上是符号链接、路径不能安全加引号，或者测试全过但进程非零（覆盖率、lint、工具失败）等 |

参数写错、报告文件写不出去，退出码是 2。

`error` 和 `inconclusive` 不是一回事。`error` 是命令没跑成，或者根本没法开始；`inconclusive` 是跑完了，但红绿拿不出证据。`no_tests` 在解析测试命令之前就判了：base 上没有配置、PR 又没改测试时，给的是 `no_tests`，不是 `error`。它默认放行，是为了让只改文档/只改源码的 PR 不挂；要在 CI 里拦住，加 `--fail-on-no-tests`，Action 里配 `fail-on-no-tests: true`。

## GitHub Action

Action 只跑 `verify`；`repro` 是本地 CLI 的工作流，没有 Action 输入。它装 Python 3.12 和 failtopass，跑 `verify`，把报告写进 step summary，输出 `verdict` 和 `report`，退出码跟 verify 一致。

Action 打了 tag `v0.1.0`（commit `c6f17e3`），也在 GitHub 上用这个 tag 在同一个仓库的冒烟 PR 里跑过；结果见下面的“验证到哪一步”。`uses:` 里写 `LaCampanella1811/failtopass@v0.1.0`（或者某个 commit SHA）；`@v0` 不是移动 tag。示例 workflow 在 [examples/workflows/failtopass.yml](https://github.com/LaCampanella1811/failtopass/blob/main/examples/workflows/failtopass.yml)，可以当起点。

在 PR 上跑 verify：

```yaml
name: evidence
on: pull_request

permissions:
  contents: read

jobs:
  failtopass:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0
          persist-credentials: false

      # 被测项目的测试依赖要先装好。verify 会在临时 worktree 里跑测试命令，不会替你装依赖。
      - uses: actions/setup-python@v7
        with:
          python-version: '3.12'
      - run: python -m pip install -e . pytest

      - uses: LaCampanella1811/failtopass@v0.1.0
        with:
          base: ${{ github.event.pull_request.base.sha }}
          test-command: python -m pytest -q {tests}
```

`fetch-depth: 0` 是为了让 base commit 在本地；`persist-credentials: false` 是别让 PR 的测试代码从 `.git/config` 里读到 checkout token。项目自己的依赖用你平时那套装（`pip install -e . pytest`、uv、poetry、npm、go 都行），装完再跑 Action。

输入：`base`（必填，传 `github.event.pull_request.base.sha`）、`test-command`（可信的 workflow 覆盖，建议写死；不写就读 base 上的配置）、`test-file`、`test-glob`、`timeout`（留空读 base 配置，没有就 900 秒；填了得是正整数，否则退出 2）、`pass-evidence`（`summary`、`summary-allow-skipped` 或 `exit-code`；留空读 base 配置，默认 `summary`；填错退出 2）、`fail-on-no-tests`（默认 false）。输出：`verdict`、`report`。`verdict` 在还没写出报告就退出时是 `error`，包括输入校验没过、Action 直接拒绝的情况；`report` 是 Markdown 的绝对路径，没写出报告时为空；JSON 不是输出。`test-file`、`test-glob` 用空格或逗号分隔多个。

示例里的 checkout 默认拉的是 `pull_request` 的合并 ref，所以 `HEAD`（绿的那次）是 PR 合进 base 之后的结果；要判原始 PR head，在 checkout 上加 `ref: ${{ github.event.pull_request.head.sha }}`。

报告和 JSON 写在 `$RUNNER_TEMP/failtopass-verify/`（`failtopass.md` 和 `failtopass.json`），不落到 PR 能改的工作区。`RUNNER_TEMP` 在 job 结束时会清掉，想留报告就加一步 `actions/upload-artifact@v7`（示例见 [examples/workflows/failtopass.yml](https://github.com/LaCampanella1811/failtopass/blob/main/examples/workflows/failtopass.yml)）。

`verify` 进程和它拉起的测试子进程都拿不到 `GITHUB_STEP_SUMMARY`、`GITHUB_ENV`、`GITHUB_OUTPUT`、`GITHUB_PATH`、`GITHUB_TOKEN`、`GH_TOKEN`，以及 `ACTIONS_RUNTIME_TOKEN`、`ACTIONS_RUNTIME_URL`、`ACTIONS_CACHE_URL`、`ACTIONS_RESULTS_URL`、`ACTIONS_ID_TOKEN_REQUEST_URL`、`ACTIONS_ID_TOKEN_REQUEST_TOKEN` 这 12 个变量（Action 用 `env -u` 跑 verify，`verify.py` 起测试前再清一遍），常规的 step summary / env 注入路径被堵住。不过 runner 的命令文件还在 `$RUNNER_TEMP` 下，测试代码和 runner 在同一个文件系统上；这是纵深防御，不是沙箱。`::stop-commands::` 只保护日志流。Action 不评论、不打标签、不推送。

Action 的安全边界跟 verify 一样：用 `pull_request`，别用 `pull_request_target`；权限只留 `contents: read`，别给这个 job 配 secrets。base 配置和 workflow 里写死的 `test-command` 是可信输入；PR 自己的测试、harness 和依赖都不可信，它们会在 runner 上执行，能读到环境里剩下的东西，也能写 runner 的文件系统。hosted runner 比自建机器干净。

## 让 agent 写一个会挂的测试（repro）

verify 管的是 PR 里已经写好的测试。要是 issue 还没人写测试，`repro` 可以先让 agent 试着写一个。它不带模型，Codex CLI、Claude Code、DSH、Aider 都行，只要你的 agent 能非交互地接受一个 prompt。

```bash
failtopass repro https://github.com/psf/requests/issues/6102 \
  --repo . --workdir ../failtopass-issue-6102 \
  --agent-cmd 'YOUR_AGENT_NONINTERACTIVE_COMMAND "{prompt_file}"' \
  --test-cmd 'pytest -q {tests}'
```

它做的事：

- 拿 issue：给 URL 就走 GitHub API（有 `GITHUB_TOKEN`/`GH_TOKEN` 就用，没有也能读公开 issue，注意限流）；网络、HTTP 或 JSON 读取出错会给干净报错并退出 2。也可以 `--issue-json FILE` 用本地 JSON。JSON 必须是对象，字段类型会校验；带 BOM 也能读。
- 基于 `--ref`（默认 `HEAD`）建一个独立 worktree，把 issue 的标题、正文、标签、作者、URL 和规则写成 `prompt.md`。规则是：写一个最小、确定性的失败测试，不修 bug，只改被选中的测试路径，不 commit。issue 的评论和关联 PR 不读。
- 有 `--agent-cmd` 就跑 agent，工作目录是那个 worktree。`{prompt_file}` 和 `{worktree}` 会换成实际路径；环境里会多出 `FAILTOPASS_PROMPT_FILE`、`FAILTOPASS_WORKTREE`、`FAILTOPASS_ISSUE_URL`。模型 API key 留着，`GITHUB_TOKEN`/`GH_TOKEN` 会清掉。agent 的 stdout/stderr 不实时打屏，跑完写进 `agent.log`。
- agent 跑完，看净改动：相对 prepared commit 算，commit 过的、没 commit 的、untracked 的都算；`__pycache__`、`.pytest_cache` 之类的缓存和生成物不算；commit 了又改回去的不算。动了非测试文件就直接拒绝，判 `non_test_changes`。原因很直白：改源码就能把失败做出来。测试要用的 helper 和 fixture 也得放在被选中的测试路径里，放在根目录之类的路径会算非测试改动。
- 只跑改动过的测试文件。测试真失败了（不是加载错误）→ `reproduced`；测试过了、并且按解析出的 pass-evidence 模式拿到通过证据 → `not_reproduced`；加载失败、或者 exit 0 但没通过证据 → `inconclusive`；命令跑不起来或超时 → `error`；什么都没改 → `no_changes`；agent 超时 → `agent_timeout`。

非测试改动要是已经被 agent commit 了，备注里会给恢复办法：把非测试文件在 worktree 里改回 prepared 的版本（`git checkout <prepared> -- <非测试路径>`）就行，因为改动是相对 prepared commit 算的；想顺手把 agent 的 commit 也丢掉，再 `git reset --mixed <prepared>`。清掉后带同一个 `--workdir` 续跑认证；嫌麻烦就换个新 workdir 重来。

`repro` 读的是当前工作区里的配置（`test-command`、`test-globs`、`timeout`、`pass-evidence`；`.failtopass.toml` 优先于 `pyproject.toml`），不是 base ref。`timeout` 默认 1800 秒，agent 和每次测试跑都用这个值；`--test-cmd`、`--test-glob`、`--timeout`、`--pass-evidence` 会盖过配置。`repro` 的 `pass-evidence` 只接受 `summary` 或 `exit-code`；`summary-allow-skipped` 是 verify 专用的，写进配置会让 `repro` 停在一个配置错误上，错误信息会提示改用 `--pass-evidence summary`（自定义 runner 用 `exit-code`）。准备时解析出的 `pass-evidence` 会记进 workdir 的 state；续跑时的优先级是显式参数 > 工作区配置 > state 里记的值 > 默认 `summary`，单次覆盖不会写回 state。`test-files` 也只给 verify 用；`--test-glob` 会替换内置的测试命名规则，不是往上叠。配置在建 worktree 之前就校验：`test-command` 得是字符串（类型不对退出 2；空字符串或没配会给 `error` verdict，不会建 worktree），`timeout` 得是正数，`test-globs` 得是非空字符串列表。工作区配置读不了或坏了时，只要显式给了 `--test-cmd`，坏掉的那部分会被忽略并给一条警告，继续跑；显式给了命令或 glob 时，坏掉的 `test-globs` 也会被忽略；没给 `--test-cmd` 还是退出 2。

### 不跑 agent，自己动手

不给 `--agent-cmd` 时，`repro` 会建好 worktree 和 `prompt.md`；worktree 里没有改动就停在这里，verdict 是 `prepared`，退出 0。已经有改动的话，它会直接认证这些改动。`prepared` 的 worktree 一定保留（哪怕带了 `--cleanup`），你可以自己跑 agent，或者手动把测试写好。

写完后用同一个 `--workdir` 再跑一次，不带 `--agent-cmd`：

```bash
failtopass repro --repo . --workdir ../failtopass-issue-6102
```

它会认证已有的改动。省略 `--test-cmd`/`--test-glob`/`--pass-evidence` 时，回退到 workdir 里 `.failtopass-repro.json` 记下的值（显式参数和工作区配置优先）；备注会说明用了 state 里的值，也会提醒你 `prompt.md` 是按旧指令生成的。`prompt.md` 不会被覆盖，只在丢了的时候重新生成。worktree 里已经有改动时再带 `--agent-cmd` 会拒绝，避免把 agent 的结果盖掉。想换测试选择或提示词，开新的 `--workdir`。

一个 workdir 认一个 repo、一个 issue、一个 ref。换 repo、换 issue、或者显式换成另一个 ref，都会被拒绝；而 `--ref` 是 `HEAD`（默认）时，如果仓库 HEAD 已经动了，会沿用 prepared 那个 commit 并给备注。workdir 里已经放了别的东西、state 坏了、worktree 丢了或没注册，也会被拒绝，你的文件不会被改。用本地 JSON 准备的 workdir，续跑时可以拿对应的 issue URL 绑上去（两边都有标题时按标题对），但绑完再换别的 URL 就不行了。

### 文件落在哪

| 文件 | 内容 |
|---|---|
| `prompt.md` | 给 agent 的提示词 |
| `agent.log` | agent 的 stdout + stderr |
| `changes.patch` | 从 prepared commit 到最终 worktree 的完整补丁（含已提交、未提交、untracked、删除、重命名；不含缓存；二进制也能存；认证改动时写，agent 超时/出错、在已有改动上拒绝跑 agent 时也会写；什么都没改时是空的，新的 `prepared` worktree 没有这个文件） |
| `.failtopass-repro.json` | 续跑用的状态：repo、ref、commit、issue、测试命令、globs、`pass-evidence` |
| `repo/` | worktree 本体 |

workdir 用 `--workdir` 指定；不给就新建一个临时目录，路径会写在报告里。默认保留 worktree，方便你直接看。`--cleanup` 会在 artifacts 写完之后删 worktree；但如果这次有改动，而 `changes.patch` 没写成或是空的，它不会删，而是留下 worktree 并说明原因，免得唯一的副本没了；没有改动时 patch 本来就是空的，照常按 `--cleanup` 删。worktree 里本来就有改动、又带了 `--agent-cmd` 被拒绝时，也会保留 worktree。`--keep` 现在是废弃的 no-op。workdir 放在目标仓库里面时，工具会提醒你它会变成未跟踪文件。agent 超时或非零退出时，日志、补丁和 worktree 也会尽量保住。

### 顺手查一下绿的一半：`--fix-ref`

`repro` 默认只证明测试在这个 commit 上挂了。挂的是不是这个 bug，它不知道：`assert False` 也能挂。想多查一步，给一个包含修复的 ref：

```bash
failtopass repro https://github.com/psf/requests/issues/6102 \
  --repo . --workdir ../failtopass-issue-6102 --fix-ref origin/fix-branch \
  --test-cmd 'pytest -q {tests}'
```

fix 检查会让红绿两边看到同一套测试侧文件：

1. 得有一份非空的 `changes.patch`，fix ref 能解析、且不是 prepared 那个 commit；否则 `fix_unverified`。唯一例外是 fix ref 就是 prepared 那个 commit，这时判 `fix_failed`（测试在那儿也挂）。
2. 如果 fix ref 相对 prepared commit 动了任何测试侧路径——harness 文件、内置命名认出来的测试路径，或者匹配当前生效 `test-globs` 的路径（新增、修改、删除都算）——这些改动会连同 `changes.patch` 一起打到一个 prepared commit 的临时 worktree 上，再跑一遍测试。这一次测试必须仍然以 `test_failure` 挂掉。要是它过了（有通过证据），说明挂不挂是 fix ref 才有的测试侧改动造成的（不是源码修复带来的），判 `not_reproduced`；报告标签会写明“test passes on the prepared commit once the fix ref's test-side changes are applied; the failure is not from the source fix”。要是这次红跑跑不起来、加载失败、超时，或者 exit 0 但没有通过证据，判 `fix_unverified`。红跑仍以 `test_failure` 挂掉、两边可比时，会在备注里说明；报告里对应 `fix_red_test`。
3. 在 fix commit 的临时 worktree 上打 `changes.patch`，跑同一条命令：exit 0 且有通过证据 → `reproduced` 加 `fix_verified: true`（显示为 `REPRODUCED AND FIX-VERIFIED`）；测试失败 → `fix_failed`；超时、加载/环境错误、补丁打不上、或者 exit 0 但没通过证据 → `fix_unverified`。通过证据按 `repro` 解析出的 pass-evidence 模式来（默认 `summary`；配置或 `--pass-evidence exit-code` 就用 `exit-code`）。

所以 fix ref 动 `conftest.py`、`tests/` 下的 helper、fixture 数据或者修自己的测试，不再是直接拒绝，而是把这些改动回放到红的那边；红的那边还挂才继续，变绿了就判 `not_reproduced`。跟修复无关的 harness 漂移也按同样规则处理。fix ref 的临时 worktree 用完就删。提前结束的 verdict（比如 `prepared`、`non_test_changes`）不会去查 fix ref，报告里会写明没查以及为什么。

用 glob 时有两个坑：窄 glob（比如 `checks/*_check.py`）下，选中测试文件所在目录里没被 glob 选中的 helper 不会回放到红的那边，会留在 fix 侧当可信改动，备注里会点名；位置更高的 helper（比如选中的测试在子目录里、helper 在 glob 根下）同样不回放，但不会点名。宽 glob（比如 `*.py`）会把源码也匹配进来，fix 的源码改动会被当成测试侧改动回放到红的那边，结果可能变成 `not_reproduced`，所以 glob 尽量只圈测试路径。

信任边界也得说清：fix ref 的测试侧改动会被回放；它的非测试改动（源码、数据文件这些）就当修复本身，信任级别跟改过的非测试文件一样。测试路径之外的 fixture 数据（比如根目录的 `fixtures/data.json`），以及窄 glob 下没匹配上的 helper，不会回放到红的那边。红回放信任 fix ref 的测试侧文件，按 git 检出的样子用；verify 有一条检查：改动的 harness 文件如果在 head 上是符号链接，就判 `error`；这条检查在回放路径上没有。

`REPRODUCED AND FIX-VERIFIED` 也只说明：在测试侧文件可比的前提下，这个测试在要复现的 commit 上挂、在 fix ref 上过。它不说明失败就是这个 issue 引起的，也不说明修复本身是对的。最后还得有人看测试。

`repro` 也支持 `--json` 和 `--markdown`；JSON 里有 `issue_url`、`ref`、`prompt_path`、`worktree`、`changed_files`、`test`、`fix_ref`、`fix_red_test`、`fix_test`、`fix_verified`、`notes` 这些字段。`repro` 的退出码：`prepared`、`reproduced` 是 0；其他 verdict 是 1。输入本身不合法（issue 读不了、网络/HTTP 读取出错、JSON 形状不对、配置类型或 pass-evidence 模式不对、issue 身份对不上）退出 2；workdir 不是 failtopass 建的、没配测试命令、或者 worktree 已经有改动又带了 `--agent-cmd` 这类情况给 `error`，退出 1。agent 退出码非零但测试确实挂了，仍可能判 `reproduced`（证据是测试，不是 agent 的退出码），备注会写 agent 的退出码。repro 也不会替你开 PR、评论或推送。

## 它证明什么，不证明什么

先把结论的边界说清楚：

- `verify` 的 `proven` 只表示：改动过的测试（和改动过的 harness）打到 base 上会挂，到了 head 上会过。它不表示测试写得好、覆盖全，也不表示通过一定是修复带来的。
- `repro` 的 `REPRODUCED` 只表示：新测试在这个 commit 上挂了。没有 `--fix-ref` 时，它不检查这个挂跟 issue 有没有关系。
- 两个命令都不评审代码风格、安全性、设计对错，也不猜作者是谁、是不是 AI 写的。它只看测试跑出来的东西。

下面这些边界，用之前最好知道：

- **只查改动过的测试文件，不跑整个套件。** 而且是按文件看红绿，不细到单个用例。同一个改动文件里如果本来就有一个失败用例，它可能把新加的空测试一起带成 `proven`；另外，工具不跟旧版测试内容做对比，没法发现“顺手把旧断言改了”或在改过的文件里删掉旧用例。没改的老测试挂了也不归它管。
- **没进 base 补丁的改动不会打到 base。** 这次 diff 里只有选中的测试文件（含被删、改名的测试路径）和 harness 文件进 base 补丁；其它改动路径在红的那边保持 base 的版本、在绿的那边是 head 的版本：源码、数据文件、文档，以及选择范围收窄后没选中的 `tests/` 下的 helper 和 fixture。测试可能依赖它们，也可能直接读源码、git HEAD/SHA。所以一个 PR 完全可能没修 bug，却靠“base 上缺文件”或“测试读源码”拿到 `proven`。报告会把没应用到 base 的文件列出来（JSON 里叫 `non_test_files`），并给一条警告；改动的 harness 文件如果在 head 上是符号链接（git mode 120000），会直接判 `error`；但测试到底在断言什么，工具替你看不了。**PR 动了非测试文件，去看那份 diff。** 这是“只把测试打到 base”这个设计消不掉的信任边界。
- **harness 文件是 PR 自己的代码。** 改过的 harness 会跟测试一起打到 base，免得 PR 只在 head 加个 `conftest.py` 来伪造绿色；但恶意 harness 仍然能看 base/head 环境来区别对待。failtopass 信任被测仓库的测试 harness，不可信的 PR 请放沙箱。harness 按文件名匹配，不区分大小写，名单是固定的；没被选中的测试路径和其它文件（比如根目录的 `fixtures/data.json`）的改动不会跟着打到 base，红的那边看到的是 base 版本。
- **base 上加载不起来不算证据。** 新测试引用了 PR 才加的模块、新 fixture 没被当成 harness、插件或 conftest 起不来，base 上是加载失败：head 通过时判 `inconclusive`，head 失败时判 `head_failed`，两边都加载失败是 `inconclusive`。回归测试最好自包含。加载失败和环境错误的识别靠 runner 输出结构；pytest/unittest 之外是按结构标记做的启发式。不认识的 runner 默认拿不到通过证据，要显式开 `pass-evidence = "exit-code"`。`--no-summary`、`--tb=no -rN` 之类藏掉细节的参数会让失败跑保守地判成 `inconclusive`；把输出整个藏掉的（比如 `-p no:terminal`）会让失败跑变成环境错误、绿色跑变成没验证。
- **通过证据靠解析输出。** 三种模式是拿严格换覆盖：`summary` 拒绝任何 skip/xfail；`summary-allow-skipped` 允许在至少一个真 passed 之外还有 skip/xfail；`exit-code` 在没有可识别摘要时信退出码，自定义 runner 静默跳过测试也会被接受。`summary-allow-skipped` 只给 verify 用；用 `summary-allow-skipped` 跑 Go 时，`--- PASS:`/`--- SKIP:` 是按文本行数的，测试自己打印的假行也会被算进去，这是这个 opt-in 的信任残留。输出是按文本解析的，wrapper 藏掉或改写输出就可能骗过解析；pytest 进度输出之前打印的东西（比如 `-s` 下测试打的）会被忽略；进度之后又出现第二行摘要（atexit 钩子、wrapper 跑了两次 pytest）会让通过证据有歧义而被拒；最后一行终端摘要之后的输出会被丢掉。还剩两个边界：测试自己再打一行终端摘要、后面跟假文本，仍算摘要之后的输入；在 `-rN`/`--no-summary` 的捕获输出里打印完整假失败块，也可能把真实的失败跑变成 `inconclusive`（保守方向）。测试和 harness 都是可信代码。
- **单次运行，超时照实报。** 两边各跑一次，不重试、也不度量 flaky。任一次跑超时判 `error`。超时只杀 shell，子进程可能还活着，所以实际返回时间可能超过 `--timeout`；`repro` 的 agent 超时也一样。
- **测试选择默认值比较粗。** 默认把 test-like 目录下的所有文件都当测试，包括非 Python 文件；用 `test-globs` 或 `--test-file` 收窄。被 `--test-file`、`--test-glob` 或配置选中的路径，即使看起来不像测试，也会按测试对待：打到 base 并交给 runner 跑；harness 文件除外。pytest 不接受带 `[]` 的显式路径。只删测试、没有新增或修改测试，会判 `no_tests`（删除本身证明不了修复）。
- **editable install 会骗过 base run。** 如果被测项目在环境里是 editable 装的，base worktree 里的测试可能 import 到 head 的源码，把失败盖掉。用 `PYTHONPATH` 指向 worktree 的源码目录，或者在干净环境里跑。0.1.0 不自动处理。
- **Windows 路径和控制台编码。** 测试路径按平台加引号；Windows 上含 `%`、`!`、`"` 或控制字符的路径会被拒绝，因为 cmd 没法安全转义（verify 在建 worktree 之前就拒，判 `error`；repro 给 `error` 或 `fix_unverified` 的备注）。POSIX 用 `shlex.quote`。Windows 上用老代码页的控制台（比如 GBK）时，打印报告里控制台编不出的字符会变成 `?`（UTF-8 控制台不受影响）；`--json`/`--markdown` 文件在打印之前就以 UTF-8 写好，控制台编码不会把报告弄丢。测试子进程继承当前的环境和编码：在老代码页的机器上，测试如果用 `-s` 打印非 ASCII 字符，可能自己在子进程里抛 `UnicodeEncodeError`，结果会被判成 `head_failed`；跑 CLI 时设 `PYTHONIOENCODING=utf-8`（子进程会继承）可以避开。
- **报告带原始输出。** 报告会带命令输出的尾部（每边最多 8000 字符）；里面可能有 token 或内部信息，往外贴之前看一眼。来自 PR 的文本（测试名、输出、issue 标题）会在代码块或代码行里转义，笔记会做 Markdown 转义，但输出本身仍是不可信数据。分类时会剥掉 ANSI 颜色码，`--color=yes` 跑出来的原始颜色码可能还留在报告的输出尾部。
- **没有防篡改，也没有基线。** 没有密封的 oracle，不存旧测试内容的哈希，没有逐用例结果表，不查相关回归，也没有覆盖率或变异提示。这是它跟更大的证据系统之间的主要差距，见下面的“同类项目”。
- **repro 的边界。** issue 文本不可信，prompt injection 是可能的；agent 继承你本地的环境和网络，能干什么取决于你的 agent 和沙箱。工具只保证认证时非测试文件没被改，挡不住 agent 把数据发出去或搞坏环境。GitHub token 会清掉，模型 key 留着。agent 超时只杀 shell，子进程可能继续跑（日志、补丁、worktree 会尽量保住）。`repro` 是本地写测试的工具，读工作区配置，不要拿它当不可信 issue 的沙箱。`--fix-ref` 是按上面的回放规则查绿的一半，不检查失败是不是这个 issue 引起的，也不检查修复本身对不对；窄 test-glob 下 fix ref 里没匹配 glob 的 helper 会留在 fix 侧当可信改动（和选中测试文件同目录的会在备注里点名，位置更高的不点名），宽 glob 匹配到源码时会把修复本身回放到红的那边。
- **Action。** 它执行 PR 的测试代码。用 `pull_request`，别用 `pull_request_target`；权限只要 `contents: read`；别给 secrets；checkout 加 `persist-credentials: false`；PR 代码仍然继承 runner 的环境、网络和文件系统写权限。环境变量清理是纵深防御，不是沙箱：runner 的命令文件还在 `$RUNNER_TEMP` 下。base 配置和 Action 的 `test-command` 是可信输入，PR 自己的测试和 harness 不可信。base ref 本身也得可信；要是攻击者能控制 base，这套保证就不成立。

## 验证到哪一步

- **三个真实 issue**：psf/requests #6102、#4965，pallets/jinja #758。每个都由独立 agent 只拿 issue URL 和 upstream clone 去做，写成离线、确定性的失败测试，再用候选修复把它跑绿。三个 issue 都在记录的 upstream commit 上复现了，截至 2026-12-16 也都还开着；候选修复是本地补丁，没有发给上游，也不代表上游会收（jinja #758 那个仓库还有明确的 AI 贡献政策）。这三轮是人工做的，早于 `repro` 现在的实现，不是工具跑出来的；它们正好是 `repro` 想替人省掉的那部分活。报告、测试和补丁在 [docs/validation/](https://github.com/LaCampanella1811/failtopass/tree/main/docs/validation)。
- **dogfooding**：`verify` 在 more-itertools 和 loguru 的 5 个真实已合并 commit 和 4 个反例/构造用例上跑过。最早那轮用的是加固前的 0.1.0 构建，抓出了分类和 verdict 的真问题：断言文本里出现 `ModuleNotFoundError` 被误判成加载错误、base 过而 head 挂的 verdict 缺口、命令跑不起来没归到环境错误；都在 0.1.0 定稿前修了，那轮结果只当历史记录看。加固后的构建把同样 9 组 commit 对重跑过（前后两版加固后的树都跑过），结论一致：POS1–POS5 是 `proven`，NEG1 `not_proven`、NEG2 `no_tests`、NEG3 `head_failed`、NEG4 `inconclusive`。逐例结果和 red/green 摘要在 [docs/validation/README.md](https://github.com/LaCampanella1811/failtopass/blob/main/docs/validation/README.md)。
- **发布树和 CI**：发布树（tag `v0.1.0`，commit `c6f17e3`）有 383 个用例（`tests/test_verify.py` 177、`tests/test_cli.py` 39、`tests/test_repro.py` 167）。CI run [49845620733](https://github.com/LaCampanella1811/failtopass/actions/runs/49845620733) 在 Ubuntu（Python 3.10–3.13，3.10 装 `tomli`，`pytest>=9,<10`）和 Windows（Python 3.12，带 Node TAP 修复）上全部通过；逐 job 耗时在 [docs/validation/README.md](https://github.com/LaCampanella1811/failtopass/blob/main/docs/validation/README.md)。更早那次 CI 只在最初的 commit 上跑过，早于发布树的代码和 Node TAP 处理。发布前那棵 379 个用例的树（173 verify、39 CLI、167 repro；还没加 Node TAP 处理）在本地 Windows 10 / Python 3.12.10 上单独串行跑过一遍，全过、退出码 0（704.07 秒）；那是历史记录。
- **Action 冒烟**：Action 在 GitHub 上用 tag `v0.1.0` 在同一个仓库的冒烟 PR 里跑过（冒烟 PR 已关，分支也删了）：一个先挂后修的测试拿到 `PROVEN`（[run 49846036220](https://github.com/LaCampanella1811/failtopass/actions/runs/49846036220)）；一个空测试拿到 `not_proven`，Action step 失败、报告已上传（[run 49846624014](https://github.com/LaCampanella1811/failtopass/actions/runs/49846624014)）；一个把修复回退掉的测试拿到 `head_failed`（[run 49846289560](https://github.com/LaCampanella1811/failtopass/actions/runs/49846289560)）。这次冒烟还检查了 workflow 命令文件的环境变量清理和报告里的非测试文件警告。示例 workflow 用的是同一个 tag 和同样的输入，但没有单独原样跑过。
- **本地验证和 PyPI**：Action 的 YAML 解析过，shell 步骤在本地 Git Bash 上跑过（base 配置回退、`RUNNER_TEMP` 报告、环境变量清理、`summary`/`summary-allow-skipped`/`exit-code` 三种模式、`test-glob`、`no_tests` + `fail-on-no-tests`、非法输入退出 2），不是在 GitHub runner 上。PyPI 上的发行名是 `failtopass-cli` 0.1.0，已用干净 venv 从 PyPI 安装验证过（为什么不是 `failtopass`，见“装和跑”）；仓库已经公开，tag `v0.1.0` 已经推上去。目前还没有外部用户。

这是早期验证，不是 benchmark：三个 issue、九个 commit 对（含两个构造的反例 head）、两个仓库、本地在 Windows 10 / Python 3.12.10 上跑过端到端，CI 在 Ubuntu 和 Windows 上都全部通过，还没有外部用户。Go、Cargo、Ruby、TypeScript 的分类只用单元测试和标准输出样本验过，端到端没装这些工具链（Node 用 v24.19.0）；本地端到端只在 Windows 10 + Python 3.12.10 上跑过。

## 同类项目

这个方向还很新，用户都不多，没有谁成了标准。下面这些是 2026 年 12 月看到的、跟 failtopass 关系最近的几个（变化很快）：

- [fail-to-pass](https://pypi.org/project/fail-to-pass/)（PyPI；Apache-2.0）：名字和方向都最近，按“逐用例迁移”分类（重复跑、结构化结果），支持 Go test JSON、Vitest JSON、base/head 快照和 composite Action；在逐用例证据上比 failtopass 现在做得深。我们的 PyPI 包名被迫加 `-cli`，也是因为它。
- [proofcheck-ai](https://github.com/bhaskargurram-ai/proofcheck)：也查 PR 测试是不是 fail→pass，也读 base 配置，也能从 issue 复现，还做了 PR 评论卡片、可选 LLM 写测试和三层工作流。它把 base 上的 import/collection 失败也算成强证据，跟我们的判断相反；依赖和接入也更重。
- [FailGate](https://github.com/san086041-glitch/FailGate)：先写测试、验它按 issue 描述失败，再封存（receipt），之后用密封测试给修复 PR 判分，还带防篡改和相关回归检查；走 Docker + App + MCP，只支持 Python/pytest。它那套判分方式比 failtopass 现在的做法强；failtopass 审的是 PR 自带的测试，也没有密封测试和防篡改检查。
- [pr-witness](https://github.com/talhayme/pr-witness)：反方向，拿 base 的旧测试去跑 PR 的新代码，查回归、被改掉的断言和 skip 注水；跟 failtopass 互补，可以一起用。
- [failfirst](https://github.com/BenMalaga/failfirst)、[prproof](https://github.com/pedronav1310/prproof)：同样盯 fail→pass。failfirst 是 Node 版的小工具，有逐用例结论，但没有 base 配置、Action 和 issue 流程；prproof 偏 PR 门禁，按文件判、没发布、9 月以后没动静。两个都不做 issue→agent 这一半。
- [fairpr](https://github.com/fairpr/fairpr)、[slopguard](https://github.com/Blue-B/slopguard)：做 AI-slop 分诊和贡献策略，不做执行证据。跟 failtopass 不是一回事；我们也不打算去猜作者是谁。

调研结论和取舍写在 [docs/design.md](https://github.com/LaCampanella1811/failtopass/blob/main/docs/design.md) 的 Related work 里。这个方向缺的不是更多可疑度分数，而是一条站得住的执行证据。failtopass 押的是：先把维护者能自己在本地重跑、成本最低又站得住的那条信号做扎实（改动过的测试离了修复还挂不挂，有了修复过不过），把证据和边界讲清楚；issue→失败测试那一步，交给你自己的 agent。不内置模型，也不做服务。

## 开发

```bash
python -m pip install -e . 'pytest>=9,<10'
python -m pytest -q
# 不装也能从源码树跑
PYTHONPATH=src python -m failtopass --help
```

实现细节和取舍看 [docs/design.md](https://github.com/LaCampanella1811/failtopass/blob/main/docs/design.md)，真实 issue 的复现记录看 [docs/validation/](https://github.com/LaCampanella1811/failtopass/tree/main/docs/validation)，Action 示例看 [examples/workflows/failtopass.yml](https://github.com/LaCampanella1811/failtopass/blob/main/examples/workflows/failtopass.yml)。

## 许可

MIT，见 [LICENSE](https://github.com/LaCampanella1811/failtopass/blob/main/LICENSE)。
