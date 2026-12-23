# expctl 中文使用指南

expctl 用 Git 仓库中的请求、回执和结果文件交接异步实验：实验设计者不必与集群操作者同时在线，也能确认运行了哪一版代码、使用了哪些参数，并追溯结果来源。

expctl 支持两种执行后端：提交到 SLURM，或在已经分配好的 Linux 计算节点上直接异步运行。固定到 SLURM 的请求也可以用 `expctl submit --backend local` 在单台机器上跑，请求文件、回执和收集到的证据都不变。它不替代调度器、工作流引擎或实验跟踪平台，只负责让实验交接可验证、可审计：

```text
发布请求 → 提交作业并生成回执 → 收集日志和指标 → 人工审阅并记录结论
```

中间两步由跑实验的人完成，只需要一条命令：[`expctl run`](#一条命令跑完)。

本文约定：

- **发布请求**：将请求文件提交并推送到 Git 仓库。
- **提交作业**：运行 `expctl submit`，按请求中的 `[slurm]` 或 `[local]` 后端启动实验；`--backend local` 可以把 `[slurm]` 请求改在本机运行。
- **回执**：`<root>/results/<id>/receipt.json`。回执生成后，请求文件不得再修改；重跑或修改参数必须使用新 ID。

`<root>` 默认为 `expctl/`，可通过 `expctl.toml` 中的 `paths.root` 修改。

## 一、安装

所有机器都需要 Git 和 Python 3.11 或更高版本。`local` 后端需要带 `/proc` 的 Linux 运行环境，在本机运行 SLURM 脚本还需要 `bash`；`slurm` 后端还需要可用的 `sbatch`、`squeue`、`sacct`、`scancel`，启用节点预算时还会使用 `scontrol`。

推荐使用 `uv` 安装：

```bash
uv tool install git+https://github.com/xfeng01/expctl
```

更新，以及查看当前安装的版本：

```bash
uv tool upgrade expctl
expctl --version
```

若目标机器不能安装包，可只复制 `src/expctl/core.py`，然后运行：

```bash
python core.py <command>
```

`core.py` 仅依赖 Python 标准库；Git 和所选后端的系统能力仍须存在。所有命令都应在 Git 工作树内运行。

## 二、初始化项目

在项目仓库中运行：

```bash
expctl init
```

该命令只补齐缺失项，不覆盖已有文件：

```text
expctl.toml                  # 仓库级策略
expctl/
├── requests/               # 实验请求
├── results/                # 回执、日志、指标和报告
└── templates/request.toml  # 请求模板
```

随后编辑 `expctl.toml`，至少确认共享运行时目录和 worktree 位置；使用 SLURM 时还要确认允许的脚本参数和节点上限。若修改 `paths.root`，再次运行 `expctl init` 会在新位置补齐目录，但不会移动或删除旧目录。

可随时检查仓库配置、目录权限和集群依赖：

```bash
expctl doctor
expctl doctor --backend local
expctl doctor --backend slurm
```

`doctor` 分别报告仓库、local 和 SLURM 是否可用；local 部分还会检查本机是否像 SLURM 登录节点，并列出本机 GPU 及其占用情况。默认只有仓库检查影响退出码；`--backend local` 或 `--backend slurm` 会要求对应后端可用。旧的 `--cluster` 等价于 `--backend slurm`。使用 `--json` 可供脚本读取。

将 `expctl.toml`、请求、模板和结果元数据纳入版本控制。不要提交数据集、模型权重、缓存或密钥。expctl 默认只读写文件，不会自动执行 `git add`、`git commit` 或 `git push`；只有 `expctl run`，或把 `git.push_results` 设为 `true` 之后（见[自动推送结果](#自动推送结果)），它才会提交并推送自己记录的结果文件。

## 三、创建并发布实验请求

1. 提交并推送本次实验所需的脚本、配置和评测代码。
2. 从模板创建请求；命令会自动填写 ID、当前 commit、branch 和 worktree 名称：

   ```bash
   expctl new 20260901-lr-sweep
   expctl new lr-sweep --title "Learning-rate sweep"   # 自动补上当天日期
   ```

   只写短名时自动加上当天日期前缀；`--title` 直接填好标题。`rerun --as` 同样接受只写短名的新 ID。

   想在新代码上重复以前的实验时，用 `--from` 复制已有请求：

   ```bash
   expctl new lr-sweep-v2 --from lr-sweep
   ```

   新请求沿用原请求的问题、判定规则、后端、环境变量、输出和备注，只替换 ID、branch、commit（当前 `HEAD`）和 worktree 名称，并去掉 `rerun_of`/`rerun_reason`。代码不变的重跑仍用 `rerun`。

   只改几项设置时，不用打开文件：

   ```bash
   expctl new lr-high --from lr-sweep --title "提高学习率" --set env.LR=3e-3
   expctl set lr-high env.SEED=1 metrics='loss accuracy' --unset env.WARMUP
   ```

   `new --set` 在创建时修改，`set` 修改还没有提交作业的请求，并列出每一项的旧值和新值。字段名和文件里一致，省去后端的表名：`title`、`question`、`decision_rule`、`script`、`env.NAME`、`log_glob`、`metrics`、`notes.NAME`，SLURM 还有 `max_concurrent_nodes`，local 还有 `args` 和 `gpus`。列表可以写成 TOML 数组，也可以像 shell 参数那样用空格分开。文件里的注释、顺序和换行都保持原样。

   若工作树存在未提交改动，`new` 默认拒绝创建，因为这些内容不属于固定的 `HEAD`；请求和结果文件除外，作业不会从固定的提交里读它们。应先提交或暂存；只有明确接受该风险时才使用 `--allow-dirty`。

   提交作业之前又改了代码时，先提交代码，再把请求重新固定到当前 `HEAD`：

   ```bash
   expctl pin 'lr-*'
   ```

   `pin` 只改 `code.commit` 和 `code.branch`，文件其余内容一个字节都不动；已有回执的请求不会被修改。工作树里除请求和结果文件以外还有未提交改动时会拒绝，`--allow-dirty` 可以跳过。

3. 编辑生成的请求，填写实验问题、判定规则、输出和指标，并且只保留 `[slurm]` 或 `[local]` 其中一种后端，然后验证：

   ```bash
   expctl validate 20260901-lr-sweep
   ```

4. 将请求文件提交并推送到 Git 仓库。

`validate` 会检查请求格式、固定提交和脚本。SLURM 脚本必须满足 `scheduler.required_script_lines`；local 脚本必须在固定提交中带有可执行位。模板占位符没有改掉、提交不在本地或脚本不在固定提交里时都会直接拒绝并给出提示。在终端中还会打印一屏后端、commit、脚本、环境、日志、指标和依赖摘要。回执生成前可以修正并重新发布请求；回执生成后必须保持文件字节不变。

`expctl validate --all` 按 ID 从旧到新一次校验全部请求文件（与 `list` 一样使用批量 Git 查询），逐个列出无效请求及原因，有任何无效请求时退出码为非零，适合放进 CI 或 pre-commit 钩子。已有回执的请求不会再按当前策略检查，只标记为 `submitted`（已提交），不算无效；`list` 也直接显示它们回执里记录的状态。所以收紧 `scheduler.required_script_lines`（例如缩小分区列表）只影响还没提交的请求。

## 四、选择执行后端

每个请求必须且只能包含一种后端。

提交到 SLURM：

```toml
[slurm]
script = "scripts/train.slurm"
max_concurrent_nodes = 1

[slurm.env]
CONFIG = "configs/run.toml"
```

`max_concurrent_nodes` 是可选的：省略时该请求的节点数不受限制，脚本也不再要求写出 `#SBATCH --nodes`（启用 `scheduler.max_total_nodes` 时除外，见下文）。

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
- 本机可用的 GPU 是运行 `expctl submit` 时的 `CUDA_VISIBLE_DEVICES`，未设置时是 `nvidia-smi` 列出的全部 GPU。在 SLURM 分配里，这就是分到的那几张卡；在工作站上，`CUDA_VISIBLE_DEVICES=2,3 expctl submit <id>` 可以把 0、1 号卡留给自己用。GPU 编号与 `nvidia-smi` 一致（未设置 `CUDA_DEVICE_ORDER` 时导出 `PCI_BUS_ID`）。
- 认领是 `/tmp/expctl-gpu-locks` 下由作业监督进程持有的 `flock`，因此对本机所有仓库和用户都生效，作业无论以何种方式结束都会随之释放。空闲 GPU 不够时 `submit` 直接拒绝并指出占用者，不会排队；`submit --all` 先提交放得下的请求，其余请求报错跳过、不生成回执，下次 `submit --all` 会接着提交。
- `local.env` 不能设置 `CUDA_VISIBLE_DEVICES`。没有 `nvidia-smi` 且未设置 `CUDA_VISIBLE_DEVICES` 时，需要一定数量 GPU 的作业会被拒绝，未写 `gpus` 的 `[local]` 请求则按原有环境运行。

回执、`status` 和报告都会记录认领到的 GPU，`doctor` 会列出本机 GPU 以及哪些正被占用。

有 `sbatch` 却没有运行 `slurmd` 的主机是 SLURM 登录节点，在这里本机执行会被拒绝：把请求提交到集群，或进入分配（`srun --pty bash`，此时会设置 `SLURMD_NODENAME`）后再运行 expctl。确实要在这台主机上跑作业时，用 `--allow-login-node` 跳过检查。`doctor --backend local` 中对应的检查项是 `Execution host`。

### 在本机运行 SLURM 请求

```bash
expctl submit <id> --backend local
```

`--backend local` 不调用 `sbatch`，而是把 `[slurm]` 请求固定的脚本放在当前主机上跑。请求文件、worktree、回执和收集到的证据都不变：同一份申请单，集群上的人用 SLURM 提交，你在一台机器上加这个参数就能跑，账本格式一致。

脚本里的 `#SBATCH` 行仍然只是注释，expctl 读它来复现调度器本会做的事：

- 脚本在自己的 detached worktree 里由 `bash` 执行，进程组独立，并导出 `SLURM_SUBMIT_DIR`、`SLURM_SUBMIT_HOST`、`SLURM_JOB_ID`、`SLURM_JOB_NAME`、`SLURM_JOB_USER`、单节点相关变量以及 `[slurm.env]`；
- `#SBATCH --partition`、`--account`、`--cpus-per-task`、`--ntasks`、`--gpus-per-node` 会按 `SLURM_JOB_PARTITION`、`SLURM_JOB_ACCOUNT`、`SLURM_CPUS_PER_TASK`、`SLURM_NTASKS`/`SLURM_NPROCS`、`SLURM_GPUS_PER_NODE` 重新导出；
- `#SBATCH --array` 的任务按下标顺序一个接一个地跑，每个任务都带 `SLURM_ARRAY_JOB_ID`、`SLURM_ARRAY_TASK_ID`、`SLURM_ARRAY_TASK_COUNT`、`SLURM_ARRAY_TASK_MIN`、`SLURM_ARRAY_TASK_MAX`。`%N` 并发上限会被记录但不生效：单机没有队列可以铺开；
- `#SBATCH --output` 和 `--error` 按 SLURM 的规则展开（`%j`、`%A`、`%a`、`%x`、`%N`、`%u`、`%%`，以及 `%4a` 这类补零宽度），没有声明时用 `slurm-%j.out`，数组作业用 `slurm-%A_%a.out`。所有日志文件在任何任务开始前就创建好，避免数组跑到一半才因为日志已存在而失败。

作业号是本机生成的八位数字；数组任务的 `SLURM_JOB_ID` 形如 `<作业号>_<任务号>`。回执记录 `backend = "local"` 和 `emulated_backend = "slurm"`，`collect` 写入的每个任务的 `job_id`、`state`、`exit_code` 与 `sacct` 的形状一致，因此报告和指标仍是集群那套格式。`status` 改为核对记录的进程和退出状态文件，不再调用 `squeue` 和 `sacct`；`cancel` 改为向进程组发送 `SIGTERM`，不再调用 `scancel`，正在跑的任务和后面尚未开始的数组任务都会停下。

`submit` 会对单机无法复现的地方给出警告：脚本在 SLURM 上可能占用多个节点，或 `#SBATCH --output` 的文件名与 `outputs.log_glob` 对不上。除 GPU 外，`#SBATCH` 里的资源申请不会被强制执行——没有分区、没有节点隔离、没有时间上限。

对已经声明 `[local]` 的请求，`--backend local` 不产生任何变化，因此混合仓库里 `submit --all --backend local` 依然可用；`--backend slurm` 会拒绝 `[local]` 请求；`--skip-node-check` 属于 SLURM，与 `--backend local` 同时使用会报错。

## 五、提交、查看和收集

### 一条命令跑完

在执行主机的项目仓库里只需要一条命令。请在不会断开的终端里运行，例如 `tmux`：

```bash
expctl run
```

它会拉取最新的请求，列出本机能跑的，等你确认后提交；然后推送回执、等待作业，每个作业一结束就收集并推送它的结果，不论成功还是失败：

```text
TO SUBMIT (2)

1. 20261222-warmup-10k  预热 10000 步
  scripts/train.slurm (slurm), up to 1 node, code main @ dd7dc66c53
  instructions: 单卡就够，大约 3 小时。先确认模型已经缓存。

2. 20261222-warmup-5k  预热 5000 步
  scripts/train.slurm (slurm), up to 1 node, code main @ dd7dc66c53
  instructions: 单卡就够，大约 3 小时。先确认模型已经缓存。

Receipts, logs, and metrics are pushed to origin/main as soon as they exist.
Nobody reads the logs before that; --no-push keeps them here.

Submit all 2 experiments? [y/N, or numbers to pick some] y

12-22 19:02  20261222-warmup-10k submitted as job 53115
12-22 19:02  20261222-warmup-5k submitted as job 53116
12-22 19:02  pushed to origin/main (d67db4e)
12-22 19:02  20261222-warmup-10k is RUNNING
12-22 19:02  20261222-warmup-5k is RUNNING
12-22 20:37  20261222-warmup-10k is FAILED after 1 h 35 min; results collected
12-22 20:37  pushed to origin/main (0e4606e)
```

只想跑其中一个时，回答它的编号，或者直接写名字：`expctl run warmup-5k`，其余的继续等着。

`expctl run` 中断后作业照常运行，再执行一次就会接着处理。

- 它处理本机能跑的所有待提交请求，也可以只跑指定的几个，例如 `expctl run 'lr-*'`。你确认之前不会提交任何作业，确认时也可以只选其中几个的编号；在脚本或定时任务里要加 `--yes`。之后才推送过来的新请求，需要再运行一次 `expctl run`。
- `git push` 必须不用输密码就能成功，因为作业结束时可能没人在场。提交之前会先检查这一点；之后推送失败会自动重试。
- 失败的作业同样会收集并推送，作者很快就能看到报错。作业没有留下可以收集的结果时，回执里会写明原因。
- GPU 或节点预算被占用时，请求会一直等到能提交为止。
- 可能被 SLURM 重新排队的作业（例如被抢占的）离开队列十分钟后才会收集。
- 你之前在这个检出里提交、还没收集的作业也会一并收集。别人提交的作业不会动，除非你直接写出它的 ID。
- 不管 `git.push_results` 怎么设置，`run` 都会推送结果，而且日志在推送前没有人看过。作业可能打印密钥时请加 `--no-push`：其他步骤不变，但回执和结果只留在本机的检出里。
- 所有结果都收集并推送后，退出码为 0（作业本身失败也算）；你没有确认时为 1；有需要人处理的问题时为 2。

### 看下一步该做什么

不确定下一步该做什么时，直接运行不带子命令的 `expctl`。它按 `list` 的方式刷新状态，列出所有还没有结束的实验（既没有 `reviewed` 也没有 `closed`），并给出每个实验下一步要执行的命令：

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

在跑不了这些请求的机器上（例如作者自己的电脑），同一条命令显示的是交接进展到了哪一步：

```text
20261015-warmup    requested  Commit and push it; others cannot see this version yet
20261014-lr-sweep  requested  Waiting to be submitted on the cluster, 14 h so far
20261012-decoder   submitted  george submitted job 53115 3 h ago; check it on the cluster
```

各行按阶段排列：

| 阶段 | 含义 |
| --- | --- |
| `share` | 请求还没提交到 Git 或还没推送，别人看不到；本机又跑不了它 |
| `pull` | 上游分支已有更新的回执或结果，先 `git pull` |
| `submit` | 可以在本机提交 |
| `running` | 排队或运行中 |
| `collect` | 已结束，待收集 |
| `waiting` | 等别的机器提交，并写出已等多久 |
| `elsewhere` | 已提交，只能在别的机器上查看 |
| `report` | 已收集，待写报告 |
| `attention` | 需要人工处理：请求无效、回执无法读取、提交没有确认的作业号 |

`[slurm]` 请求要在有 `sbatch` 的机器上提交，`[local]` 请求可以在任意 Linux 主机上提交。别人能看到什么，是按最近一次 `git fetch` 的结果判断的，`expctl` 不会为此联网；上游分支有本机没拉的提交时会另外提示。命令里用短名指代请求，只有和其他请求重名时才写完整 ID；有请求可以在本机提交或收集时，还会提示可以用 `expctl run` 一次做完。输出到管道或文件时是 JSON，每行带 `stage` 和 `next` 字段。`expctl --help` 按工作流阶段分组列出全部命令。

也可以在 VS Code 里完成这些事：[VS Code 插件](../vscode/README.md)（在[扩展商店](https://marketplace.visualstudio.com/items?itemName=pride7.expctl)搜索 `expctl` 安装）列出你或 AI 写好的请求，过目后点一下就推送，并复制要发给对方的那条命令；对方把结果推回来时会通知你，点“查看”就能看到指标，结论也直接在页面上写。

### 分步执行

也可以不用 `expctl run`，在执行主机上的项目仓库中一步一步来：

```bash
git pull --ff-only
expctl list
expctl show <id>
expctl submit <id> --dry-run
expctl submit <id>
```

`submit` 返回后立刻提交并推送回执，这样作者能看到作业，别的机器也不会重复提交（打开[自动推送](#自动推送结果)后，`submit` 会自己完成这一步）：

```bash
git add expctl/results && git commit -m "Submit <id>" && git push
```

expctl 只凭 `results/<id>/receipt.json` 判断请求是否已经提交过。另一台机器如果还没拉到这份回执，会把请求当成 `requested`，`expctl` 会建议提交，`submit --all` 也会把它再跑一遍。作业的状态、取消和收集都要在运行它的机器上执行；在别的机器上，`expctl` 会写明是谁提交的、该去哪里看，例如 `george submitted job 53115 3 h ago; check it on the cluster`。

`expctl submit --all` 会按 ID 从旧到新提交所有还没有回执的请求（即 `list` 中状态为 `requested` 的请求）。每个请求单独验证和提交：某个请求无效、节点预算不足或空闲 GPU 不够时只跳过该请求并记录错误，其余请求继续；有任何失败时退出码为非零。`--backend`、`--dry-run`、`--worktree-root`、`--skip-node-check` 和 `--allow-login-node` 同样适用于每个请求。

`expctl list` 在交互终端中显示对齐表格，管道或文件输出默认使用稳定 TSV。它批量刷新 SLURM 作业状态，并从记录的进程身份和退出状态文件刷新 local 状态；刷新是只读的，不修改回执。SLURM 查询失败时，受影响的行回退为 `submitted` 并只在标准错误输出一条警告。可用 `--table`、`--tsv`、`--json` 强制格式，或用 `--no-color` 关闭颜色。

`list` 默认从新到旧排列：先按 ID 中的日期，同一天的请求再按其文件首次提交的 Git 时间排序（尚未提交的文件视为当天最新）；可用 `--sort oldest` 反转。`--status running,failed` 按实时或回执状态筛选且不区分大小写。`display.list_limit` 设置仓库默认显示数量，`--limit 20` 可临时覆盖，`--all` 则忽略默认限制并显示全部；限制在筛选和排序后应用。没有状态筛选时，有限列表只验证和刷新最终可能显示的 N 个请求；带状态筛选时按固定大小分批扫描，找到 N 个匹配项后停止；`--all` 才执行完整扫描。未配置 `display.list_limit` 的旧仓库仍显示所有请求。每批请求的固定 commit 和脚本通过少量批量 `git cat-file` 查询一次校验，而不是每个请求各起一个 Git 进程。

`list --long`（或 `-l`）额外显示回执记录的后端、作业号、提交时间和执行主机；用 `--backend local` 运行的 `[slurm]` 请求显示为 `local (slurm)`。表格中提交时间换算为本地时间，并省略所有行都为空的详情列；TSV 和 JSON 始终包含全部列，时间保留回执中的 ISO 格式。

面向生命周期的命令在交互终端中使用对齐表格显示详情和建议的下一步；输出到管道或文件时保持 JSON，原始日志除外。需要在终端中获取 JSON 时使用命令支持的 `--json`。

`--dry-run` 会验证请求并输出后端、固定提交、worktree 路径和将要执行的命令；SLURM 请求还显示声明和推导的节点上限。它不会创建 worktree、链接共享目录、检查运行时依赖或启动作业。

正式提交时，两种后端都会：

1. 以独占方式创建 `preparing` 回执，阻止同一请求被并发提交；
2. 创建或验证属于当前仓库、位于固定提交且内容干净的 detached worktree；
3. 链接 `runtime.shared_dirs`，并检查 `notes.requirements`；
4. 启动后端并原子完成回执。

SLURM 还会核验脚本资源、节点预算并调用 `sbatch --parsable`。local 会启动独立进程组，记录 PID、进程启动标识和 `local-status.json`；`[local]` 请求的 job ID 形如 `local-...`，用 `--backend local` 跑的 `[slurm]` 请求则是本机生成的八位数字。`[slurm]` 请求即使在本机运行也仍然核验节点上限，但不占用节点预算：本机不是集群。已有回执的请求不能再次提交；需要重跑时使用 `expctl rerun <id>`。SLURM 无法确认作业号时会保留 `submission_unknown`，必须人工与调度器对账，不能自动重试。

查看状态：

```bash
expctl status <id>
expctl status <id> --watch
```

SLURM 状态优先查询 `squeue`，离开队列后使用 `sacct`。local 状态会同时核对 PID 和进程启动标识，避免 PID 被复用后误判；进程结束后读取 `local-status.json` 得到退出码。`--watch [SECONDS]` 默认每 5 秒刷新直到终态；管道或 `--json` 模式每次输出一行 JSON。

运行中查看日志，或在收集后查看已归档日志：

```bash
expctl logs <id> --tail 100
expctl logs <id> --follow
```

运行时从回执核验的 worktree 读取 `outputs.log_glob`，收集后则从结果目录读取。提交时即使用了 `--worktree-root`，这里也无需重复传入；`--follow` 以 Ctrl+C 结束。

不再需要作业时先预览，再发出取消请求：

```bash
expctl cancel <id> --reason "superseded" --dry-run
expctl cancel <id> --reason "superseded"
```

`cancel` 只接受已提交且尚未收集的回执。SLURM 调用 `scancel`；local 向记录的进程组发送 `SIGTERM`，并先核对进程启动标识。后端接受后，回执记录操作者、时间和原因并进入 `cancel_requested`。取消不会替代 `collect`，已有日志仍应收集并审阅。

确认作业结束且日志写入完成后收集结果：

```bash
expctl collect <id> [--worktree-root <dir>]
expctl collect --all [--worktree-root <dir>]
```

`collect` 会：

- 校验请求文件的 SHA-256 是否与回执一致；
- 使用回执记录的 worktree，并核对其目录名等于 `code.worktree`、且不在主仓库内；提交时用过的 `--worktree-root` 无需重复传入，显式传入时则要求两者一致；
- 确认后端已经终止，再将匹配 `outputs.log_glob` 且文件名不冲突的日志暂存并发布到 `<root>/results/<id>/logs/`；
- 从复制后的日志提取指标并写入 `metrics.json`，在回执中记录 `missing_metrics`；
- 将后端终态写入回执，并把回执状态改为 `collected`。

收集时还会记录作业的开始和结束时间（SLURM 作业取自 `sacct`），`status`、`collect` 和报告会显示跑了多久。

`collect` 不会等待作业，也不会覆盖已经收集或残留的日志和指标。同一请求的收集过程使用互斥锁串行化；作业仍在队列、没有匹配日志、worktree 不一致、结果已存在或不同来源日志会使用同一目标文件名时都会报错。指标缺失不会阻止失败作业的证据收集，但会明确记录。

`expctl collect --all` 会按 ID 从旧到新处理所有已有回执但尚未收集的请求。每个请求单独收集：作业仍在队列或仍在运行的请求只标记为未完成并跳过，待作业结束后再次运行该命令即可；其他错误（如请求被修改、worktree 不一致、没有匹配日志）只跳过该请求并记录，其余继续；有任何失败时退出码为非零。`--worktree-root` 同样适用于每个请求。

收集之后生成报告骨架并写结论：

```bash
expctl report <id>
```

`report` 从请求、回执和 `metrics.json` 生成 `<root>/results/<id>/report.md`：后端、标题、commit、作业身份与提交人、执行终态、日志清单、原文的 `question` 和 `decision_rule`、指标表和缺失指标，末尾留出 `Observations` 和 `Conclusion` 供人工填写；用 `--conclusion <结论>` 则直接写入结论，不留空节。已有文件不会被覆盖。报告存在后，`list` 和 `status` 将请求显示为 `reviewed`。

结果收集后可清理 detached worktree：

```bash
expctl clean <id> --dry-run
expctl clean <id>
```

`clean` 重新核对回执、固定提交、仓库归属和工作树内容，只允许 `collected` 回执，并拒绝仍被未收集 rerun 使用的 worktree。它只删除 worktree，不删除结果证据；共享目录的符号链接目标不会被删除。与 `logs`、`collect` 一样，它直接使用回执记录的 worktree，无需重复传入提交时的 `--worktree-root`。

不会再继续的实验用 `close` 了结，例如从未提交、已被新方案取代，或所在机器已经停用：

```bash
expctl close <id>... --reason "所在的 VM 已停用"
expctl close <id>... --undo
```

`close` 只写入 `results/<id>/closed.json`，记录原因、操作者和时间，不改动请求、回执和已有证据。之后 `list` 显示 `closed`，`expctl`、`submit --all` 和 `collect --all` 不再处理它；请求本身无效时，`validate --all` 也不再报错。确知仍在排队或运行的作业必须先 `cancel`；在本机查不到状态的作业只给出警告，以你的判断为准，并且不再占用它的 worktree 路径。`--undo` 重新打开。`close` 在 Windows 上也能用。

一次了结所有无效请求：

```bash
expctl list --all --status invalid --tsv | cut -f1 | xargs expctl close --reason "从未提交"
```

`closed.json` 要像回执一样提交并推送；其他机器拉到它、并且装的 expctl 不低于 0.14.0，才知道这个实验已经了结。

## 六、请求文件参考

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
| `rerun_of` | 可选，顶层字段；由 `expctl rerun` 写入，指向被重跑的请求 ID |
| `rerun_reason` | 可选，顶层字段；`expctl rerun --reason` 记录的重跑原因 |

支持 `name: 1.2`、`name = 1.2` 和 `name  1.2` 三种完整行。指标名必须完全匹配；单个日志中同名指标出现多次时保留最后一个值，未找到的指标不写入结果。`metrics.json` 按日志文件分组。

复用 worktree 时，expctl 会验证它属于当前 Git 仓库、`HEAD` 等于固定提交，而且除 `runtime.shared_dirs` 外没有 tracked、untracked 或 ignored 变更。同一 worktree 若仍有已记录的排队/运行作业或结果不确定的提交，也不能再次使用。

## 七、配置参考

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

### 自动推送结果

请求由别人来跑时，回执和结果要等对方推送之后才能看到。`expctl run` 总会推送；把 `git.push_results` 设为 `true`，分步执行时也由 expctl 完成这一步：`submit`、`cancel`、`collect` 结束后，把回执、日志、指标和 local 作业的退出状态提交并推送到当前分支的上游分支。报告、`closed.json` 和请求文件仍由人来推送。`expctl collect --all` 会跳过没跑完的作业，所以对方可以定时运行它。

- 只推送这些文件。已暂存的改动、未提交的编辑和其他没推送的提交都保持原样；即使上游分支有了新提交，工作区里的文件也不会变，这时结果以一个合并提交的形式进入上游。
- 推送失败只给出警告，因为作业本身不受影响；下一次 `submit`、`cancel` 或 `collect` 会再试。
- 如果上游已经有同一请求的另一次提交的回执，绝不会覆盖它，而是报告是谁提交的。
- 日志在推送前没有人看过，作业可能打印密钥时不要打开。被 `.gitignore` 排除的文件不会推送。
- `--no-push` 可以跳过一次；`expctl doctor` 会显示结果将推送到哪里。
- 对方需要有推送权限，并安装 0.14.0 或更新的 expctl；旧版本会忽略它，什么也不推送。

SLURM 节点预算按以下方式计算：`RUNNING`、`COMPLETING`、`CONFIGURING`、`SUSPENDED` 和 `RESIZING` 作业按实际节点名去重，`PENDING` 作业按 `squeue` 报告的节点数累加，再加上请求中的 `slurm.max_concurrent_nodes`（未声明时使用脚本推导出的节点数）。数组任务使用 `squeue -r` 展开，因此该检查有意偏保守。expctl 会在同一 Git checkout 内串行化预算查询和 `sbatch`，但不同 clone 或人工提交之间的硬上限仍应由 SLURM QOS/account 策略保证。`--skip-node-check` 仅适用于 SLURM，并且只应在操作者明确授权后使用。

## 八、命令与状态

| 命令 | 作用 |
|---|---|
| `expctl` | 列出所有还没有结束的实验及各自的下一步命令；重定向时输出 JSON |
| `expctl init` | 补齐配置和 `paths.root` 指定的目录结构 |
| `expctl doctor [--backend local\|slurm] [--cluster] [--json]` | 检查仓库和两个后端；选择 `--backend` 后对应检查计入退出码，`--cluster` 是 SLURM 别名 |
| `expctl new <id> [--from <id>] [--title <text>] [--set <name>=<value>]... [--unset <name>]... [--allow-dirty] [--json]` | 从模板（或用 `--from` 从已有请求）创建请求并固定当前 `HEAD`；`--set`/`--unset` 修改单项设置；只写短名时自动加当天日期；默认拒绝未提交改动 |
| `expctl set <id> <name>=<value>... [--unset <name>]... [--json]` | 修改还没有提交作业的请求的单项设置，例如 `env.LR=3e-3` |
| `expctl list [--table\|--tsv\|--json] [-l\|--long] [--status <states>] [--sort newest\|oldest] [--limit <n>\|--all] [--no-color]` | 列出请求及实时状态；默认数量可由 `display.list_limit` 配置，`--all` 显示全部；`--long` 增加后端、作业号、提交时间和执行主机列 |
| `expctl pin <id>... [--allow-dirty] [--json]` | 把还没有提交的请求重新固定到当前 `HEAD` |
| `expctl validate <id>... [--json]` | 验证请求、固定提交和作业脚本策略 |
| `expctl validate --all [--json]` | 校验全部请求并列出无效项；有无效请求时退出码非零，适合 CI |
| `expctl show <id> [--json]` | 终端下显示请求摘要（问题、判定规则、代码、后端、输出、已记录状态和下一步）；重定向或 `--json` 时输出 JSON；`--no-validate` 也能输出还不合格的请求 |
| `expctl show --template` | 以 JSON 输出新请求的模板 |
| `expctl run [<id>...] [-y\|--yes] [--backend local\|slurm] [--allow-login-node] [--no-push] [--json]` | 拉取，确认后提交本机能跑的请求，推送回执，等待作业，逐个收集并推送结果；中断后再次运行会接着处理 |
| `expctl submit <id>... [--no-push] [--json]` | 准备 worktree，并通过请求声明的后端启动作业 |
| `expctl submit <id> --backend local\|slurm` | 覆盖请求声明的后端；`--backend local` 在本机运行 `[slurm]` 请求的脚本 |
| `expctl submit <id> --dry-run` | 验证并预览提交，不创建资源或启动作业 |
| `expctl submit <id> --worktree-root <dir>` | 本次提交使用指定的 worktree 父目录 |
| `expctl submit <id> --allow-login-node` | 在看起来像 SLURM 登录节点的主机上仍然启动本机作业 |
| `expctl submit --all [--dry-run] [--no-push] [--json]` | 按 ID 从旧到新提交所有还没有回执的请求；单个失败不影响其余请求 |
| `expctl status <id>... [--watch [<seconds>]] [--json]` | 查询一次状态，或定时刷新直到终态；多个请求时每个一行 |
| `expctl logs <id> [--tail <n>] [--follow] [--worktree-root <dir>]` | 查看运行中或已收集的日志；默认显示末尾 100 行 |
| `expctl cancel <id> [--reason <text>] [--dry-run] [--no-push] [--json]` | 预览或执行后端取消，并在回执中记录审计信息 |
| `expctl collect <id>... [--worktree-root <dir>] [--no-push] [--json]` | 复制日志、提取指标并更新回执；默认使用回执记录的 worktree |
| `expctl collect --all [--worktree-root <dir>] [--no-push] [--json]` | 按 ID 从旧到新收集所有尚未收集的回执；未结束的作业跳过，单个失败不影响其余请求 |
| `expctl close <id>... --reason <text> [--json]` | 了结不会再继续的实验并记录原因 |
| `expctl close <id>... --undo [--json]` | 重新打开已了结的实验 |
| `expctl clean <id> [--dry-run] [--worktree-root <dir>] [--json]` | 结果收集后验证并删除 detached worktree，不删除结果证据 |
| `expctl report <id> [--conclusion <text>] [--json]` | 从请求、回执和指标生成 `results/<id>/report.md` 骨架，或用 `--conclusion` 直接写入结论；已存在时拒绝覆盖 |
| `expctl rerun <id> [--as <new-id>] [--reason <text>] [--json]` | 把已提交的请求复制为新 ID（默认 `<id>-r2`、`-r3`……），写入 `rerun_of`，供再次提交；commit 和 worktree 不变 |

所有指向已有请求的 `<id>` 都可以简写：写日期之后的短名（如 `20260829-cross-probe` 写成 `cross-probe`），或写 ID 中任意一段只匹配一个请求的片段；`@` 表示按 `list` 顺序最新的请求。匹配到多个请求时会报错并列出候选；展开结果会打印到 stderr，例如 `expctl: cross-probe -> 20260829-cross-probe`。PowerShell 中需写成 `'@'`。

表中写作 `<id>...` 的命令可以一次接受多个 ID，也接受带 `*`、`?`、`[...]` 的通配符。通配符同时匹配短名和完整 ID，所以 `'e86-*'` 和 `'202611*'` 都可以；要加引号，避免被 shell 展开。它按 ID 从旧到新，只选中该命令能处理的请求，并在 stderr 列出跳过了哪些：`collect 'e86-*'` 只选已提交、未收集的请求，因此可以反复执行直到全部收完。直接写出的 ID 不会被跳过，处理不了就报错。多个 ID 或通配符的输出与 `--all` 相同：按给出的顺序逐个处理，单个失败不影响其余请求，有任何失败时退出码为非零。

`expctl list` 显示的标准状态：

```text
requested  只有有效的请求文件
preparing  已独占请求，正在执行提交前检查
submitting 已开始调用执行后端，尚未持久化确认的作业身份
submission_unknown  后端结果不确定，必须人工对账且不能自动重试
submitted  已生成回执
cancel_requested  已请求后端取消，等待确认终态
collected  已执行 collect
reviewed   results/<id>/report.md 存在，且已收集或没有回执（不经 expctl 跑的）
closed     已用 expctl close 了结
invalid    请求验证失败、仍含模板占位符，或回执不是有效的 JSON
```

`list` 会临时用大写的实时状态替换 `submitted`。SLURM 可显示 `PENDING`、`RUNNING`、`COMPLETING`、`COMPLETED`、`FAILED`、`CANCELLED`、`TIMEOUT`、`OUT_OF_MEMORY` 或数组任务的 `MIXED`；local 显示 `RUNNING`、`COMPLETED`、`FAILED` 或 `CANCELLED`。需要详情时使用 `expctl status <id>`。

`reviewed` 只看 `report.md` 是否存在，回执不会为它写入任何字段。有报告而没有回执的请求视为不经 expctl 跑完的实验，`submit` 会拒绝再跑一遍；要重跑用 `expctl rerun`。结论本身仍由操作者写在 `report.md` 或项目自己的实验记录里。

## 九、异常处理与自动化约定

- **请求在提交作业后被修改**：恢复与回执中 `request_sha256` 完全一致的文件；否则 `collect` 会拒绝执行。
- **回执损坏、不可读或缺少有效 worktree**：从 Git 或可靠备份恢复回执，并与请求所用后端对账。在恢复前，expctl 会保守阻止 worktree 复用和清理。
- **提交结果不确定**：保留 `submission_unknown` 回执，根据时间、命令和操作者信息与后端对账；确认是否存在作业前不得删除回执、执行 `rerun` 或再次提交。
- **SLURM 节点预算不足**：等待已有作业释放节点后重试。不要通过修改旧请求或静默重提绕过限制。
- **作业不再需要**：先执行 `expctl cancel <id> --dry-run` 核对作业号，再正式取消；作业离开队列后仍应运行 `collect` 保存失败或取消证据。
- **作业失败、超时或被抢占**：保留原回执和日志，在报告中记录失败原因。代码不需要改动时，运行方执行 `expctl rerun <id> --reason "..."`，再提交生成的新请求；需要改代码时由请求方发布固定新提交的新请求。任何情况下都不要删除回执重提。
- **日志未找到**：核对作业是否结束、`outputs.log_glob` 是否包含正确的 `{job_id}` 位置，以及日志是否写在固定 worktree 中。
- **自动化或 AI 操作**：先执行并审阅 `--dry-run`，再明确授权正式提交；`expctl run --yes` 同样要先得到授权。expctl 不会自动重跑失败的作业，也不会判定实验结论；除了 `expctl run`，以及 `git.push_results` 为 `true` 时，也不会提交 Git 变更。
