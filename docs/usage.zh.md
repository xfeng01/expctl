# expctl 使用指南

expctl 是基于 Git 的异步实验交接工具，适用于实验的编写者与运行者不是同一人、且不使用同一台机器的场景。请求和结果均通过 Git 仓库传递，双方无须同时在线。

| 角色 | 职责 |
|---|---|
| **请求方** | 编写代码与实验请求，审阅结果并记录结论 |
| **执行方** | 在其机器上运行实验，结果由 expctl 自动推送 |

```text
请求方发布请求 → 执行方运行 expctl run → 结果自动推送至仓库 → 请求方记录结论
```

本指南介绍基本流程。请求字段、配置项、执行后端等详细说明见[参考手册](reference.zh.md)。

## 1. 安装

双方均须安装 Git、Python 3.11 或更高版本，以及 expctl：

```bash
uv tool install git+https://github.com/xfeng01/expctl
```

升级命令为 `uv tool upgrade expctl`。

请求方可选装 [VS Code 插件](../vscode/README.md)（扩展市场搜索 `expctl`），在图形界面中完成第 2.2 节的全部步骤。

## 2. 请求方：发布实验

### 2.1 初始化仓库

每个仓库只需执行一次：

```bash
expctl init
```

该命令生成配置文件 `expctl.toml` 和目录 `expctl/`。检查配置后，将两者提交并推送。通常只需确认 `runtime.shared_dirs`，该项列出作业所需、但未纳入版本控制的目录，如 `.venv` 和 `data`。

### 2.2 发布请求

**步骤 1：创建请求。** 请求固定当前提交，因此须先提交并推送实验代码。

```bash
expctl new lr-sweep --title "学习率扫描"                # 从模板创建
expctl new lr-high --from lr-sweep --set env.LR=3e-3   # 基于已有请求创建，并修改指定设置
```

从模板创建后，编辑生成的请求文件。主要字段如下，未使用的字段可以删除：

```toml
title = "学习率扫描"
question = "提高学习率能否加快收敛？"
decision_rule = "若 loss 低于 1.8，则采用 3e-3"

[slurm]
script = "scripts/train.slurm"        # 作业脚本，须已提交至 Git

[slurm.env]
LR = "3e-3"                           # 传递给脚本的环境变量

[outputs]
log_glob = "logs/train-{job_id}.out"  # 日志路径，须与脚本中的 #SBATCH -o 一致
metrics = ["loss"]                    # 从日志中提取的指标，格式如 "loss: 1.84"

[notes]
instructions = "单卡，约 3 小时"        # 供执行方参考的说明
```

请求也可由 AI 编写，参见[示例 skill](../examples/skill/SKILL.md)。

**步骤 2：校验并推送。**

```bash
expctl validate lr-sweep
git add expctl/requests && git commit -m "Request lr-sweep" && git push
```

**步骤 3：通知执行方。** 将以下命令发送给执行方。指定实验名称后，仅运行该实验，其他待运行的请求不受影响。

```bash
expctl run lr-sweep
```

**步骤 4：审阅结果并记录结论。** 执行 `git pull` 获取结果，日志和指标位于 `expctl/results/<id>/`。不带参数运行 `expctl`，可查看各实验的当前状态和后续操作。

```bash
expctl report lr-sweep --conclusion "学习率 3e-3 收敛更快，予以采用。"
git add expctl/results && git commit -m "Conclude lr-sweep" && git push
```

## 3. 执行方：运行实验

### 3.1 准备环境

每台机器只需执行一次：

1. 在运行作业的 Linux 机器上克隆项目仓库，并按项目要求配置环境和数据。
2. 配置 Git 凭据，确保 `git push` 无须输入密码。expctl 需要在作业结束后自动推送结果。
3. 运行 `expctl doctor --backend slurm` 检查依赖。未使用 SLURM 的机器改用 `--backend local`。

### 3.2 运行请求

在可保持会话的终端（如 `tmux`）中运行：

```bash
expctl run
```

expctl 拉取最新请求，列出可在本机运行的实验，并在提交前要求确认：

```text
TO SUBMIT (2)

1. 20261222-warmup-10k  预热 10000 步
  scripts/train.slurm (slurm), up to 1 node, code main @ dd7dc66c53
  instructions: 单卡，约 3 小时

2. 20261222-warmup-5k  预热 5000 步
  scripts/train.slurm (slurm), up to 1 node, code main @ dd7dc66c53
  instructions: 单卡，约 3 小时

Submit all 2 experiments? [y/N, or numbers to pick some] 2
```

| 输入 | 结果 |
|---|---|
| `y` | 提交全部实验 |
| 编号，如 `2` 或 `1 3` | 仅提交指定的实验 |
| 直接回车 | 不提交任何实验 |

提交后无须人工干预。每个作业结束时，无论成功或失败，其日志和指标都会立即推送至仓库。

- **工作目录**：每个作业在仓库旁的独立 worktree 中运行。作业成功且结果推送后，该目录自动删除；作业失败，或目录中有未保存在别处的文件时予以保留，可用 `expctl clean <id>` 删除。
- **中断恢复**：`expctl run` 中断不影响已提交的作业，重新运行该命令即可继续。
- **无 SLURM 的机器**：添加 `--backend local`，在本机直接运行。
- **敏感信息**：日志在推送前不经人工审阅。若其中可能包含密钥等敏感信息，应添加 `--no-push`，审阅后再手动推送。

## 4. 常见问题

| 情形 | 处理方式 |
|---|---|
| 执行方未发现待运行的请求 | 请求通常尚未推送。请求方运行 `expctl`，未推送的请求标记为 `Commit and push it` |
| 请求推送后代码有改动，作业尚未提交 | 提交新代码，运行 `expctl pin <id>` 将请求固定至新提交，然后重新推送 |
| 作业失败，代码无须修改 | 运行 `expctl rerun <id>` 生成新请求并推送 |
| 作业失败，代码需要修改 | 提交新代码，运行 `expctl new <新名称> --from <id>` 创建新请求并推送 |
| 需要终止运行中的作业 | 由执行方在运行该作业的机器上执行 `expctl cancel <id> --reason "<原因>"` |
| 实验不再继续 | 运行 `expctl close <id> --reason "<原因>"`，然后提交并推送 `expctl/results` |
| GPU 或节点资源不足 | `expctl run` 会自动等待，资源可用后提交 |
| 作业已结束，但未收集到结果 | 通常是请求中的 `log_glob` 与脚本实际的日志路径不一致，应以正确的路径创建新请求 |

作业提交后，不得修改对应的请求文件，也不得通过删除回执重新提交。其他问题见参考手册的[异常处理](reference.zh.md#异常处理)。
