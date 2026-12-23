# expctl 参考手册

本手册是[使用指南](usage.zh.md)的补充，说明各项功能的详细行为。`expctl --help` 列出全部命令，`expctl <命令> --help` 列出各命令的选项。

- [运行要求](#运行要求)
- [指定请求](#指定请求)
- [运行请求](#运行请求)
- [编写和修改请求](#编写和修改请求)
- [总览和列表](#总览和列表)
- [配置](#配置)
- [执行后端](#执行后端)
- [文件和状态](#文件和状态)
- [异常处理](#异常处理)

## 运行要求

所有机器均须安装 Git 和 Python 3.11 或更高版本。作业须在具有 `/proc` 的 Linux 机器上运行。SLURM 后端需要 `sbatch`、`squeue`、`sacct` 和 `scancel`，启用节点预算时还需要 `scontrol`；在本机运行 SLURM 脚本需要 `bash`。

无法安装软件包时，可仅复制 `src/expctl/core.py`，并以 `python core.py <命令>` 运行。该文件只依赖 Python 标准库。

## 指定请求

所有指向已有请求的 `<id>` 都可以简写：写日期之后的短名（如 `20260829-cross-probe` 写成 `cross-probe`），或写 ID 中任意一段只匹配一个请求的片段；`@` 表示按 `list` 顺序最新的请求。匹配到多个请求时会报错并列出候选；展开结果会打印到 stderr，例如 `expctl: cross-probe -> 20260829-cross-probe`。PowerShell 中需写成 `'@'`。

`run`、`validate`、`submit`、`status`、`collect`、`pin` 和 `close` 可以一次接受多个 ID，也接受带 `*`、`?`、`[...]` 的通配符。通配符同时匹配短名和完整 ID，所以 `'e86-*'` 和 `'202611*'` 都可以；要加引号，避免被 shell 展开。它按 ID 从旧到新，只选中该命令能处理的请求，并在 stderr 列出跳过了哪些：`collect 'e86-*'` 只选已提交、未收集的请求，因此可以反复执行直到全部收完。直接写出的 ID 不会被跳过，处理不了就报错。多个 ID 或通配符的输出与 `--all` 相同：按给出的顺序逐个处理，单个失败不影响其余请求，有任何失败时退出码为非零。

## 运行请求

`run`、`submit`、`status`、`logs --follow`、`cancel`、`collect` 和 `clean` 须在运行作业的 Linux 机器上执行，其他命令也支持 Windows。

`expctl run` 的行为如下：

- **范围与确认**：默认处理可在本机运行的全部待提交请求，也可指定其中一部分，例如 `expctl run 'lr-*'`。确认之前不会提交任何作业，确认时可按编号选择部分请求；在脚本或定时任务中须添加 `--yes`。运行期间新推送的请求不会自动纳入，须再次运行 `expctl run`。
- **推送权限**：作业可能在无人值守时结束，因此 `git push` 必须能够免密码完成。提交作业前会先检查这一条件；此后推送失败时自动重试。
- **失败的作业**：同样会收集并推送，便于请求方及时查看错误。作业未留下可收集的结果时，原因会写入回执。
- **worktree 清理**：作业状态为 `COMPLETED` 且结果已推送后，自动删除其 worktree。作业失败，或 worktree 中有未保存在别处的文件（如检查点）时予以保留，并给出提示。使用 `--no-push` 时，以及作业由其他用户提交时，同样保留。
- **资源等待**：GPU 或节点预算不足时，请求保持等待，直至可以提交。
- **重新排队**：可能被 SLURM 重新排队的作业（如被抢占的作业），离开队列满十分钟后才会收集。
- **已提交的作业**：当前用户此前在该检出中提交、尚未收集的作业会一并收集。其他用户提交的作业不予处理，除非明确指定其 ID。
- **结果推送**：无论 `git.push_results` 如何设置，`run` 均会推送结果，且日志在推送前不经人工审阅。作业可能输出敏感信息时，应添加 `--no-push`：其余步骤不变，回执和结果仅保留在本机的检出中。
- **退出码**：全部结果均已收集并推送时为 0（包括作业本身失败的情况），未确认提交时为 1，存在需要人工处理的问题时为 2。

### 分步执行

`expctl run` 的各步骤也可以分别执行：

```bash
git pull --ff-only
expctl submit <id> --dry-run       # 预览后端、提交、worktree 和命令，不启动作业
expctl submit <id>
git add expctl/results && git commit -m "Submit <id>" && git push
expctl status <id> --watch         # 定时刷新，直到作业结束
expctl logs <id> --follow          # 可选：持续查看日志
expctl collect <id>                # 复制日志、提取指标、记录终态
git add expctl/results && git commit -m "Results for <id>" && git push
```

`submit` 返回后应立即推送回执。expctl 仅根据 `results/<id>/receipt.json` 判断请求是否已提交；尚未拉取该回执的机器会将请求视为 `requested`，并可能重复提交。查询状态、取消和收集均须在运行该作业的机器上执行；在其他机器上，`expctl` 会显示提交人和运行位置，例如 `george submitted job 53115 3 h ago; check it on the cluster`。

`expctl submit --all` 会按 ID 从旧到新提交所有还没有回执的请求（即 `list` 中状态为 `requested` 的请求）。每个请求单独验证和提交：某个请求无效、节点预算不足或空闲 GPU 不够时只跳过该请求并记录错误，其余请求继续；有任何失败时退出码为非零。`--backend`、`--dry-run`、`--worktree-root`、`--skip-node-check` 和 `--allow-login-node` 同样适用于每个请求。

正式提交时，两种后端都会：

1. 以独占方式创建 `preparing` 回执，阻止同一请求被并发提交；
2. 创建或验证属于当前仓库、位于固定提交且内容干净的 detached worktree；
3. 链接 `runtime.shared_dirs`，并检查 `notes.requirements`；
4. 启动后端并原子完成回执。

SLURM 还会核验脚本资源、节点预算并调用 `sbatch --parsable`。local 会启动独立进程组，记录 PID、进程启动标识和 `local-status.json`；`[local]` 请求的 job ID 形如 `local-...`，以 `--backend local` 运行的 `[slurm]` 请求则为本机生成的八位数字。`[slurm]` 请求即使在本机运行也仍然核验节点上限，但不占用节点预算：本机不是集群。已有回执的请求不能再次提交；需要重新运行时使用 `expctl rerun <id>`。SLURM 无法确认作业号时会保留 `submission_unknown`，必须人工与调度器对账，不能自动重试。

SLURM 状态优先查询 `squeue`，离开队列后使用 `sacct`。local 状态会同时核对 PID 和进程启动标识，避免 PID 被复用后误判；进程结束后读取 `local-status.json` 得到退出码。`--watch [SECONDS]` 默认每 5 秒刷新直到终态；管道或 `--json` 模式每次输出一行 JSON。

`logs` 在运行时从回执核验的 worktree 读取 `outputs.log_glob`，收集后则从结果目录读取。提交时即使用了 `--worktree-root`，这里也无需重复传入；`--follow` 以 Ctrl+C 结束。

`cancel` 只接受已提交且尚未收集的回执。SLURM 调用 `scancel`；local 向记录的进程组发送 `SIGTERM`，并先核对进程启动标识。后端接受后，回执记录操作者、时间和原因并进入 `cancel_requested`。取消不会替代 `collect`，已有日志仍应收集并审阅。

`collect` 会：

- 校验请求文件的 SHA-256 是否与回执一致；
- 使用回执记录的 worktree，并核对其目录名等于 `code.worktree`、且不在主仓库内；提交时用过的 `--worktree-root` 无需重复传入，显式传入时则要求两者一致；
- 确认后端已经终止，再将匹配 `outputs.log_glob` 且文件名不冲突的日志暂存并发布到 `<root>/results/<id>/logs/`；
- 从复制后的日志提取指标并写入 `metrics.json`，在回执中记录 `missing_metrics`；
- 将后端终态写入回执，并把回执状态改为 `collected`。

收集时会同时记录作业的开始和结束时间（SLURM 作业取自 `sacct`），`status`、`collect` 和报告据此显示运行时长。

`collect` 不会等待作业，也不会覆盖已经收集或残留的日志和指标。同一请求的收集过程使用互斥锁串行化；作业仍在队列、没有匹配日志、worktree 不一致、结果已存在或不同来源日志会使用同一目标文件名时都会报错。指标缺失不会阻止失败作业的证据收集，但会明确记录。

`expctl collect --all` 会按 ID 从旧到新处理所有已有回执但尚未收集的请求。每个请求单独收集：作业仍在队列或仍在运行的请求只标记为未完成并跳过，待作业结束后再次运行该命令即可；其他错误（如请求被修改、worktree 不一致、没有匹配日志）只跳过该请求并记录，其余继续；有任何失败时退出码为非零。`--worktree-root` 同样适用于每个请求。

`report` 从请求、回执和 `metrics.json` 生成 `<root>/results/<id>/report.md`：后端、标题、commit、作业身份与提交人、执行终态、日志清单、原文的 `question` 和 `decision_rule`、指标表和缺失指标，末尾留出 `Observations` 和 `Conclusion` 供人工填写；用 `--conclusion <结论>` 则直接写入结论，不留空节。已有文件不会被覆盖。报告存在后，`list` 和 `status` 将请求显示为 `reviewed`。

`clean` 重新核对回执、固定提交、仓库归属和工作树内容，只允许 `collected` 回执，并拒绝仍被未收集 rerun 使用的 worktree。如果其中有改动过的文件或未保存在别处的文件，同样拒绝删除，须先自行保存或删除这些文件；共享目录的链接、已收集的日志和 `__pycache__` 不在此列。它只删除 worktree，不删除结果证据；共享目录的符号链接目标不会被删除。与 `logs`、`collect` 一样，它直接使用回执记录的 worktree，无需重复传入提交时的 `--worktree-root`。

## 编写和修改请求

请求必须且只能包含 `[slurm]` 或 `[local]` 之一；不能同时包含，也不能都省略。

| 字段 | 约束与含义 |
|---|---|
| `id` | 形如 `20260901-lr-sweep`；必须与文件名一致，并匹配 `^[0-9]{8}-[a-z0-9][a-z0-9-]*$` |
| `title` | 非空的实验标题 |
| `question` | 本实验要消除的不确定性 |
| `decision_rule` | 哪种结果会改变下一步决策 |
| `code.commit` | 完整的 40 位 Git 提交哈希；这是实际运行的代码版本 |
| `code.branch` | 仅供阅读的分支标签，不参与检出或校验 |
| `code.worktree` | 实验 worktree 的普通目录名（不能是 `.` 或 `..`）；不得与主仓库重叠 |
| `slurm.script` | 固定提交中的仓库相对路径，不得越出仓库 |
| `slurm.max_concurrent_nodes` | 可选。设置时为本请求允许的最坏并发节点数，至少为 1，且不能超过非零的 `scheduler.max_total_nodes`；此时固定脚本必须显式写出数字形式的 `#SBATCH --nodes`，数组范围和 `%N` 节流也必须可静态解析，推导值不得超过这里的声明。省略时本请求不限制节点数；但若启用了 `scheduler.max_total_nodes`，脚本仍必须能推导出节点数且不超过该上限，该推导值会用于节点预算 |
| `slurm.env` | 传给 `sbatch --export` 的环境变量；名称须匹配 `[A-Za-z_][A-Za-z0-9_]*` 且不能是 `GROUPS`，值必须是字符串且不能包含逗号或换行 |
| `local.script` | 固定提交中的仓库相对可执行文件；必须带 Git 可执行位 |
| `local.args` | 可选的字符串数组，按顺序作为脚本参数，不经过 shell 展开 |
| `local.gpus` | 可选的非负整数，作业在本机认领的 GPU 数；省略时认领全部 GPU |
| `local.env` | 传给本地进程的环境变量；名称须合法、值必须是字符串且不能包含 NUL |
| `outputs.log_glob` | 相对于实验 worktree，且必须包含 `{job_id}`；SLURM 可使用 glob，local 必须是一个不含通配符的精确路径 |
| `outputs.metrics` | 非空指标名数组；可提取的名称须匹配 `[A-Za-z_][A-Za-z0-9_.-]*`，对应值必须是独占一行的数字 |
| `notes.requirements` | 可选的 worktree 相对路径数组；正式提交前逐项检查是否存在 |
| `notes.instructions` | 可选的操作说明；expctl 不解释其内容 |
| `rerun_of` | 可选，顶层字段；由 `expctl rerun` 写入，指向原请求的 ID |
| `rerun_reason` | 可选，顶层字段；`expctl rerun --reason` 记录的重新运行原因 |

支持 `name: 1.2`、`name = 1.2` 和 `name  1.2` 三种完整行。指标名必须完全匹配；单个日志中同名指标出现多次时保留最后一个值，未找到的指标不写入结果。`metrics.json` 按日志文件分组。

复用 worktree 时，expctl 会验证它属于当前 Git 仓库、`HEAD` 等于固定提交，而且除 `runtime.shared_dirs` 外没有 tracked、untracked 或 ignored 变更。同一 worktree 若仍有已记录的排队/运行作业或结果不确定的提交，也不能再次使用。

### 创建

`expctl new` 从模板创建请求，自动填写 ID、当前提交、分支和 worktree 名称。只写短名时自动加上当天日期前缀；`--title` 直接填好标题。`rerun --as` 同样接受只写短名的新 ID。

`new --from` 沿用原请求的问题、判定规则、后端、环境变量、输出和备注，只替换 ID、branch、commit（当前 `HEAD`）和 worktree 名称，并去掉 `rerun_of`/`rerun_reason`。代码不变时，应使用 `rerun` 重新运行。

`new --set` 在创建时修改，`set` 修改还没有提交作业的请求，并列出每一项的旧值和新值。字段名和文件里一致，省去后端的表名：`title`、`question`、`decision_rule`、`script`、`env.NAME`、`log_glob`、`metrics`、`notes.NAME`，SLURM 还有 `max_concurrent_nodes`，local 还有 `args` 和 `gpus`。列表可以写成 TOML 数组，也可以像 shell 参数那样用空格分开。文件里的注释、顺序和换行都保持原样。

若工作树存在未提交改动，`new` 默认拒绝创建，因为这些内容不属于固定的 `HEAD`；请求和结果文件除外，作业不会从固定的提交里读它们。应先提交或暂存；只有明确接受该风险时才使用 `--allow-dirty`。

### 修改、重新运行和终结

`pin` 把还没提交作业的请求重新固定到当前 `HEAD`，只改 `code.commit` 和 `code.branch`，文件其余内容一个字节都不动；已有回执的请求不会被修改。工作树里除请求和结果文件以外还有未提交改动时会拒绝，`--allow-dirty` 可以跳过。

`rerun` 将已提交的请求复制为新 ID（默认为 `<id>-r2`、`<id>-r3`……），代码保持不变，并记录所重新运行的请求。

`close` 用于终结不再继续的实验，例如从未提交、已被新方案取代，或所在机器已停用的实验。该命令仅写入 `results/<id>/closed.json`，记录原因、操作者和时间，不改动请求、回执和已有证据。之后 `list` 显示 `closed`，`expctl`、`submit --all` 和 `collect --all` 不再处理它；请求本身无效时，`validate --all` 也不再报错。确知仍在排队或运行的作业必须先 `cancel`；无法在本机查询状态的作业仅产生警告，以操作者的判断为准，且不再占用其 worktree 路径。`--undo` 可重新打开实验。

终结全部无效请求：

```bash
expctl list --all --status invalid --tsv | cut -f1 | xargs expctl close --reason "从未提交"
```

`closed.json` 要像回执一样提交并推送；其他机器须拉取该文件，且 expctl 不低于 0.14.0，才能识别该实验已终结。

### 校验

`validate` 会检查请求格式、固定提交和脚本。SLURM 脚本必须满足 `scheduler.required_script_lines`；local 脚本必须在固定提交中带有可执行位。模板占位符没有改掉、提交不在本地或脚本不在固定提交里时都会直接拒绝并给出提示。在终端中还会打印一屏后端、commit、脚本、环境、日志、指标和依赖摘要。回执生成前可以修正并重新发布请求；回执生成后必须保持文件字节不变。

`expctl validate --all` 按 ID 从旧到新一次校验全部请求文件（与 `list` 一样使用批量 Git 查询），逐个列出无效请求及原因，有任何无效请求时退出码为非零，适合放进 CI 或 pre-commit 钩子。已有回执的请求不会再按当前策略检查，只标记为 `submitted`（已提交），不算无效；`list` 也直接显示它们回执里记录的状态。所以收紧 `scheduler.required_script_lines`（例如缩小分区列表）只影响还没提交的请求。

## 总览和列表

不带子命令运行 `expctl`，可查看各实验的当前状态和后续操作。该命令按 `list` 的方式刷新状态，列出所有还没有结束的实验（既没有 `reviewed` 也没有 `closed`），并给出每个实验下一步要执行的命令：

```text
OPEN EXPERIMENTS
EXPERIMENT ID      STATUS     NEXT
-----------------  ---------  -----------------------------
20261014-lr-sweep  requested  expctl submit lr-sweep
20261012-decoder   RUNNING    expctl status decoder --watch
20261011-stagger   COMPLETED  expctl collect stagger
20261009-metric    collected  expctl report metric

Submit, wait, collect, and push, all at once: expctl run
3 reviewed experiments not shown: expctl list --status reviewed
Every command, by workflow stage: expctl --help
```

在无法运行这些请求的机器上（如请求方的个人电脑），该命令显示交接的当前进展：

```text
20261015-warmup    requested  Commit and push it; others cannot see this version yet
20261014-lr-sweep  requested  Waiting to be submitted on the cluster, 14 h so far
20261012-decoder   submitted  george submitted job 53115 3 h ago; check it on the cluster
```

各行按阶段排列：

| 阶段 | 含义 |
| --- | --- |
| `share` | 请求尚未提交至 Git 或尚未推送，其他机器不可见，且无法在本机运行 |
| `pull` | 上游分支已有更新的回执或结果，先 `git pull` |
| `submit` | 可以在本机提交 |
| `running` | 排队或运行中 |
| `collect` | 已结束，待收集 |
| `waiting` | 等别的机器提交，并写出已等多久 |
| `elsewhere` | 已提交，只能在别的机器上查看 |
| `report` | 已收集，待写报告 |
| `attention` | 需要人工处理：请求无效、回执无法读取、提交没有确认的作业号 |

`[slurm]` 请求要在有 `sbatch` 的机器上提交，`[local]` 请求可以在任意 Linux 主机上提交。请求对其他机器是否可见，依据最近一次 `git fetch` 的结果判断，`expctl` 不会为此访问网络；上游分支存在尚未拉取的提交时会另行提示。命令里用短名指代请求，只有和其他请求重名时才写完整 ID；有请求可以在本机提交或收集时，还会提示可使用 `expctl run` 一次完成。输出到管道或文件时是 JSON，每行带 `stage` 和 `next` 字段。`expctl --help` 按工作流阶段分组列出全部命令。

`expctl list` 在交互终端中显示对齐表格，管道或文件输出默认使用稳定 TSV。它批量刷新 SLURM 作业状态，并从记录的进程身份和退出状态文件刷新 local 状态；刷新是只读的，不修改回执。SLURM 查询失败时，受影响的行回退为 `submitted` 并只在标准错误输出一条警告。可用 `--table`、`--tsv`、`--json` 强制格式，或用 `--no-color` 关闭颜色。

`list` 默认从新到旧排列：先按 ID 中的日期，同一天的请求再按其文件首次提交的 Git 时间排序（尚未提交的文件视为当天最新）；可用 `--sort oldest` 反转。`--status running,failed` 按实时或回执状态筛选且不区分大小写。`display.list_limit` 设置仓库默认显示数量，`--limit 20` 可临时覆盖，`--all` 则忽略默认限制并显示全部；限制在筛选和排序后应用。没有状态筛选时，有限列表只验证和刷新最终可能显示的 N 个请求；带状态筛选时按固定大小分批扫描，找到 N 个匹配项后停止；`--all` 才执行完整扫描。未配置 `display.list_limit` 的旧仓库仍显示所有请求。每批请求的固定 commit 和脚本通过少量批量 `git cat-file` 查询一次校验，而不是每个请求各起一个 Git 进程。

`list --long`（或 `-l`）额外显示回执记录的后端、作业号、提交时间和执行主机；用 `--backend local` 运行的 `[slurm]` 请求显示为 `local (slurm)`。表格中提交时间换算为本地时间，并省略所有行都为空的详情列；TSV 和 JSON 始终包含全部列，时间保留回执中的 ISO 格式。

面向生命周期的命令在交互终端中使用对齐表格显示详情和建议的下一步；输出到管道或文件时保持 JSON，原始日志除外。需要在终端中获取 JSON 时使用命令支持的 `--json`。

## 配置

```toml
version = 1

[paths]
root = "expctl"

[display]
list_limit = 20

[scheduler]
required_script_lines = ["#SBATCH -p my-partition"]
max_total_nodes = 4

[runtime]
shared_dirs = [".venv", "data", "runs", "logs"]
create_missing = ["runs", "logs"]

[worktree]
root = ".."

[report]
required = true

[git]
push_results = false
```

- `paths.root`：请求、结果和模板的仓库相对目录。
- `display.list_limit`：可选，`expctl list` 默认显示的最大条数，必须是正整数；省略时显示全部。命令行 `--limit` 可覆盖，`--all` 可忽略该限制。
- `scheduler.required_script_lines`：仅用于 SLURM；必须出现在固定脚本可生效的头部区域，其中的 `#SBATCH` 选项还会作为命令行参数再次传入。
- `scheduler.max_total_nodes`：仅用于 SLURM；当前用户的跨作业节点上限，`0` 表示禁用检查。
- `runtime.shared_dirs`：从主工作树链接到实验 worktree 的顶层目录名。源目录不存在时跳过。
- `runtime.create_missing`：提交前可在主工作树中自动创建的共享目录，必须是 `shared_dirs` 的子集。
- `worktree.root`：实验 worktree 的父目录；相对路径以仓库根目录为基准。`expctl.toml` 由所有人共享，若某台机器需要放到别处（例如集群的 scratch 文件系统），设置环境变量 `EXPCTL_WORKTREE_ROOT` 即可在本机覆盖它（支持 `~`）；`submit --worktree-root` 仍可单次覆盖两者，`doctor` 会显示当前生效的目录。
- `report.required`：收集之后是否还需要 `report.md`，默认 `true`。结论记在别处的仓库可设为 `false`，不带子命令的 `expctl` 就把 `collected` 视为已结束。
- `git.push_results`：`submit`、`cancel`、`collect` 之后是否自动提交并推送它们记录的结果，默认 `false`。

`expctl doctor` 检查仓库、local 和 SLURM 是否可用。默认只有仓库检查影响退出码；加上 `--backend local` 或 `--backend slurm`，对应的后端也必须可用。

### 自动推送结果

请求方须在执行方推送之后才能看到回执和结果。`expctl run` 始终自动推送；将 `git.push_results` 设为 `true` 后，分步执行时也会自动推送：`submit`、`cancel`、`collect` 结束后，把回执、日志、指标和 local 作业的退出状态提交并推送到当前分支的上游分支。报告、`closed.json` 和请求文件仍须手动推送。`expctl collect --all` 会跳过未结束的作业，因此执行方可定时运行该命令。

- 只推送这些文件。已暂存的改动、未提交的编辑和其他没推送的提交都保持原样；即使上游分支有了新提交，工作区里的文件也不会变，这时结果以一个合并提交的形式进入上游。
- 推送失败只给出警告，因为作业本身不受影响；下一次 `submit`、`cancel` 或 `collect` 会再试。
- 如果上游已经有同一请求的另一次提交的回执，绝不会覆盖它，而是报告是谁提交的。
- 日志在推送前不经人工审阅，作业可能输出敏感信息时不应启用。被 `.gitignore` 排除的文件不会推送。
- `--no-push` 可以跳过一次；`expctl doctor` 会显示结果将推送到哪里。
- 执行方须具有推送权限，并安装 0.14.0 或更高版本的 expctl；更早的版本会忽略该设置，不推送任何内容。

### 节点预算

SLURM 节点预算按以下方式计算：`RUNNING`、`COMPLETING`、`CONFIGURING`、`SUSPENDED` 和 `RESIZING` 作业按实际节点名去重，`PENDING` 作业按 `squeue` 报告的节点数累加，再加上请求中的 `slurm.max_concurrent_nodes`（未声明时使用脚本推导出的节点数）。数组任务使用 `squeue -r` 展开，因此该检查有意偏保守。expctl 会在同一 Git checkout 内串行化预算查询和 `sbatch`，但不同 clone 或人工提交之间的硬上限仍应由 SLURM QOS/account 策略保证。`--skip-node-check` 仅适用于 SLURM，并且只应在操作者明确授权后使用。

## 执行后端

提交到 SLURM：

```toml
[slurm]
script = "scripts/train.slurm"
max_concurrent_nodes = 1

[slurm.env]
CONFIG = "configs/run.toml"
```

`max_concurrent_nodes` 是可选的：省略时该请求的节点数不受限制，脚本也不再要求写出 `#SBATCH --nodes`（启用 `scheduler.max_total_nodes` 时除外，见[节点预算](#节点预算)）。

直接在当前计算节点运行：

```toml
[local]
script = "scripts/train.py"
args = ["--config", "configs/run.toml"]
gpus = 1

[local.env]
MODE = "evaluation"
```

local 脚本必须在固定提交中带可执行位，例如先运行 `git update-index --chmod=+x scripts/train.py` 并提交。local 的 `outputs.log_glob` 必须是包含 `{job_id}` 的单个精确路径，不能包含通配符；expctl 会把 stdout 和 stderr 都写入该文件。回执会固定启动节点的主机名，local 的状态、取消和收集必须在同一节点执行，并用 `/proc` 防止 PID 复用误判。除下面的 GPU 认领外，local 不提供排队、资源隔离或机器重启后的自动恢复。

### GPU 与登录节点

无论来自 `[local]` 请求还是 `--backend local`，每个本机作业都会在所在主机上认领 GPU，并通过 `CUDA_VISIBLE_DEVICES` 只看到这些 GPU：

- `[local]` 请求认领 `local.gpus` 张，省略 `gpus` 时认领本机全部 GPU。用 `--backend local` 运行的 `[slurm]` 请求按脚本里的 `#SBATCH --gpus-per-node`、`--gres=gpu`、`--gpus` 或 `--gpus-per-task` 认领；一个都没写就不分配 GPU，和 SLURM 一样。它还会拿到 `SLURM_GPUS_ON_NODE` 和 `SLURM_JOB_GPUS`。
- 本机可用的 GPU 是运行 `expctl submit` 时的 `CUDA_VISIBLE_DEVICES`，未设置时是 `nvidia-smi` 列出的全部 GPU。在 SLURM 分配里，这就是分到的那几张卡；在工作站上，`CUDA_VISIBLE_DEVICES=2,3 expctl submit <id>` 可将 0、1 号 GPU 保留作其他用途。GPU 编号与 `nvidia-smi` 一致（未设置 `CUDA_DEVICE_ORDER` 时导出 `PCI_BUS_ID`）。
- 认领是 `/tmp/expctl-gpu-locks` 下由作业监督进程持有的 `flock`，因此对本机所有仓库和用户都生效，作业无论以何种方式结束都会随之释放。空闲 GPU 不够时 `submit` 直接拒绝并指出占用者，不会排队；`submit --all` 先提交放得下的请求，其余请求报错跳过、不生成回执，下次 `submit --all` 会接着提交。
- `local.env` 不能设置 `CUDA_VISIBLE_DEVICES`。没有 `nvidia-smi` 且未设置 `CUDA_VISIBLE_DEVICES` 时，需要一定数量 GPU 的作业会被拒绝，未写 `gpus` 的 `[local]` 请求则按原有环境运行。

回执、`status` 和报告都会记录认领到的 GPU，`doctor` 会列出本机 GPU 以及哪些正被占用。

有 `sbatch` 却没有运行 `slurmd` 的主机是 SLURM 登录节点，在这里本机执行会被拒绝：把请求提交到集群，或进入分配（`srun --pty bash`，此时会设置 `SLURMD_NODENAME`）后再运行 expctl。确需在该主机上运行作业时，用 `--allow-login-node` 跳过检查。`doctor --backend local` 中对应的检查项是 `Execution host`。

### 在本机运行 SLURM 请求

```bash
expctl submit <id> --backend local
```

`--backend local` 不调用 `sbatch`，而是把 `[slurm]` 请求固定的脚本放在当前主机上运行。请求文件、worktree、回执和收集到的结果格式均保持不变，同一请求既可提交至集群，也可在单台机器上运行。

脚本里的 `#SBATCH` 行仍然只是注释，expctl 读它来复现调度器本会做的事：

- 脚本在自己的 detached worktree 里由 `bash` 执行，进程组独立，并导出 `SLURM_SUBMIT_DIR`、`SLURM_SUBMIT_HOST`、`SLURM_JOB_ID`、`SLURM_JOB_NAME`、`SLURM_JOB_USER`、单节点相关变量以及 `[slurm.env]`；
- `#SBATCH --partition`、`--account`、`--cpus-per-task`、`--ntasks`、`--gpus-per-node` 会按 `SLURM_JOB_PARTITION`、`SLURM_JOB_ACCOUNT`、`SLURM_CPUS_PER_TASK`、`SLURM_NTASKS`/`SLURM_NPROCS`、`SLURM_GPUS_PER_NODE` 重新导出；
- `#SBATCH --array` 的任务按下标顺序依次运行，每个任务都带 `SLURM_ARRAY_JOB_ID`、`SLURM_ARRAY_TASK_ID`、`SLURM_ARRAY_TASK_COUNT`、`SLURM_ARRAY_TASK_MIN`、`SLURM_ARRAY_TASK_MAX`。`%N` 并发上限会被记录但不生效：单机没有用于并行调度的队列；
- `#SBATCH --output` 和 `--error` 按 SLURM 的规则展开（`%j`、`%A`、`%a`、`%x`、`%N`、`%u`、`%%`，以及 `%4a` 这类补零宽度），没有声明时用 `slurm-%j.out`，数组作业用 `slurm-%A_%a.out`。所有日志文件在任何任务开始前就创建好，避免数组运行中途因日志已存在而失败。

作业号是本机生成的八位数字；数组任务的 `SLURM_JOB_ID` 形如 `<作业号>_<任务号>`。回执记录 `backend = "local"` 和 `emulated_backend = "slurm"`，`collect` 写入的每个任务的 `job_id`、`state`、`exit_code` 与 `sacct` 的形状一致，因此报告和指标的格式与集群一致。`status` 改为核对记录的进程和退出状态文件，不再调用 `squeue` 和 `sacct`；`cancel` 改为向进程组发送 `SIGTERM`，不再调用 `scancel`，正在运行的任务和尚未开始的数组任务均会终止。

`submit` 会对单机无法复现的地方给出警告：脚本在 SLURM 上可能占用多个节点，或 `#SBATCH --output` 的文件名与 `outputs.log_glob` 对不上。除 GPU 外，`#SBATCH` 里的资源申请不会被强制执行——没有分区、没有节点隔离、没有时间上限。

对已经声明 `[local]` 的请求，`--backend local` 不产生任何变化，因此混合仓库里 `submit --all --backend local` 依然可用；`--backend slurm` 会拒绝 `[local]` 请求；`--skip-node-check` 属于 SLURM，与 `--backend local` 同时使用会报错。

## 文件和状态

```text
expctl.toml                      仓库级策略
expctl/
├── requests/<id>.toml           实验请求
├── results/<id>/receipt.json    回执：谁在哪里提交了哪个作业
├── results/<id>/logs/           收集到的日志
├── results/<id>/metrics.json    提取的指标
├── results/<id>/report.md       结论
├── results/<id>/closed.json     终结原因（如有）
└── templates/request.toml       请求模板
```

回执生成后，请求文件不得再修改；重新运行或修改参数必须使用新 ID。不得提交数据集、模型权重、缓存或密钥。

`expctl list` 显示的标准状态：

```text
requested  只有有效的请求文件
preparing  已独占请求，正在执行提交前检查
submitting 已开始调用执行后端，尚未持久化确认的作业身份
submission_unknown  后端结果不确定，必须人工对账且不能自动重试
submitted  已生成回执
cancel_requested  已请求后端取消，等待确认终态
collected  已执行 collect
reviewed   results/<id>/report.md 存在，且已收集或没有回执（未经 expctl 运行）
closed     已通过 expctl close 终结
invalid    请求验证失败、仍含模板占位符，或回执不是有效的 JSON
```

`list` 会临时用大写的实时状态替换 `submitted`。SLURM 可显示 `PENDING`、`RUNNING`、`COMPLETING`、`COMPLETED`、`FAILED`、`CANCELLED`、`TIMEOUT`、`OUT_OF_MEMORY` 或数组任务的 `MIXED`；local 显示 `RUNNING`、`COMPLETED`、`FAILED` 或 `CANCELLED`。需要详情时使用 `expctl status <id>`。

`reviewed` 只看 `report.md` 是否存在，回执不会为它写入任何字段。有报告而没有回执的请求视为未经 expctl 运行的实验，`submit` 会拒绝提交；需要重新运行时使用 `expctl rerun`。结论本身仍由操作者写在 `report.md` 或项目自己的实验记录里。

## 异常处理

- **请求在提交作业后被修改**：恢复与回执中 `request_sha256` 完全一致的文件；否则 `collect` 会拒绝执行。
- **回执损坏、不可读或缺少有效 worktree**：从 Git 或可靠备份恢复回执，并与请求所用后端对账。在恢复前，expctl 会保守阻止 worktree 复用和清理。
- **提交结果不确定**：保留 `submission_unknown` 回执，根据时间、命令和操作者信息与后端对账；确认是否存在作业前不得删除回执、执行 `rerun` 或再次提交。
- **SLURM 节点预算不足**：等待已有作业释放节点后重试，`expctl run` 会自动等待。不要通过修改旧请求或静默重提绕过限制。
- **作业不再需要**：先执行 `expctl cancel <id> --dry-run` 核对作业号，再正式取消；作业离开队列后仍应运行 `collect` 保存失败或取消证据。
- **作业失败、超时或被抢占**：保留原回执和日志，在报告中记录失败原因。代码不需要改动时，运行方执行 `expctl rerun <id> --reason "..."`，再提交生成的新请求；需要改代码时由请求方发布固定新提交的新请求。任何情况下都不要删除回执重提。
- **日志未找到**：核对作业是否结束、`outputs.log_glob` 是否包含正确的 `{job_id}` 位置，以及日志是否写在固定 worktree 中。
- **自动化或 AI 操作**：先执行并审阅 `--dry-run`，再明确授权正式提交；使用 `expctl run --yes` 同样须事先获得授权。expctl 不会自动重新运行失败的作业，也不会判定实验结论；除了 `expctl run`，以及 `git.push_results` 为 `true` 时，也不会提交 Git 变更。
