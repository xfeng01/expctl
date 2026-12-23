import datetime as dt
import itertools
import json
import os
import shutil
import stat
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

import pytest

from expctl import core
from expctl.core import (
    Config,
    ExpctlError,
    __version__,
    _ensure_runtime_links,
    _ensure_worktree,
    _receipt_summary,
    _script_max_concurrent_nodes,
    build_sbatch_command,
    extract_metrics,
    init_repo,
    load_config,
    load_request,
    rerun_request,
    status_request,
    submit_request,
)

EXAMPLE_ID = "20260101-example"
ZERO_COMMIT = "0" * 40
EXAMPLE_CONFIG = """\
version = 1

[scheduler]
required_script_lines = ["#SBATCH -p example-partition"]
max_total_nodes = 4

[runtime]
shared_dirs = [".venv", "data", "runs", "logs"]
create_missing = ["runs", "logs"]

[worktree]
root = ".."
"""
EXAMPLE_REQUEST = f"""\
version = 1
id = "{EXAMPLE_ID}"
title = "Example sweep"
question = "Does the framework parse a well-formed request?"
decision_rule = "Validation passes."

[code]
branch = "main"
commit = "{ZERO_COMMIT}"
worktree = "myproject-example"

[slurm]
script = "scripts/sweep.slurm"
max_concurrent_nodes = 4

[slurm.env]
NUM_SAMPLES = "256"

[outputs]
log_glob = "logs/example-{{job_id}}_*.out"
metrics = ["gen_ppl"]
"""
LOCAL_REQUEST = f"""\
version = 1
id = "{EXAMPLE_ID}"
title = "Local example"
question = "Does direct execution work?"
decision_rule = "The local process exits successfully."

[code]
branch = "main"
commit = "{ZERO_COMMIT}"
worktree = "myproject-local-example"

[local]
script = "scripts/run-local.py"
args = ["--one", "two words"]

[local.env]
LOCAL_VALUE = "3.5"

[outputs]
log_glob = "logs/local-{{job_id}}.out"
metrics = ["score"]
"""


@pytest.fixture(autouse=True)
def _neutral_execution_host(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Keep local runs off this machine's GPUs, GPU locks, and login-node check."""
    monkeypatch.setattr(core, "GPU_LOCK_DIR", tmp_path_factory.mktemp("gpu-locks"))
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "")
    monkeypatch.setenv("SLURMD_NODENAME", "test-node")
    monkeypatch.delenv("SLURM_JOB_ID", raising=False)


def _example_repo(tmp_path: Path, request_text: str = EXAMPLE_REQUEST) -> Path:
    (tmp_path / "expctl.toml").write_text(EXAMPLE_CONFIG, encoding="utf-8")
    requests = tmp_path / "expctl" / "requests"
    requests.mkdir(parents=True)
    (requests / f"{EXAMPLE_ID}.toml").write_text(request_text, encoding="utf-8")
    return tmp_path


def test_missing_config_points_to_init(tmp_path: Path) -> None:
    with pytest.raises(ExpctlError, match="expctl init"):
        load_config(tmp_path)


def test_init_creates_skeleton_and_is_idempotent(tmp_path: Path) -> None:
    created = init_repo(tmp_path)

    assert "expctl.toml" in created
    assert (tmp_path / "expctl" / "templates" / "request.toml").is_file()
    assert (tmp_path / "expctl" / "requests" / ".gitkeep").is_file()
    assert load_config(tmp_path).max_total_nodes == 0
    assert load_config(tmp_path).list_limit == 20
    assert init_repo(tmp_path) == []


def test_init_honors_an_existing_custom_root(tmp_path: Path) -> None:
    config_text = EXAMPLE_CONFIG.replace(
        "[scheduler]", '[paths]\nroot = "handoffs/cluster"\n\n[scheduler]'
    )
    (tmp_path / "expctl.toml").write_text(config_text, encoding="utf-8")

    created = init_repo(tmp_path)

    assert "handoffs/cluster/templates/request.toml" in created
    assert (tmp_path / "handoffs" / "cluster" / "requests" / ".gitkeep").is_file()
    assert not (tmp_path / "expctl").exists()


def test_root_directory_is_configurable(tmp_path: Path) -> None:
    config_text = EXAMPLE_CONFIG.replace(
        "[scheduler]", '[paths]\nroot = "handoffs/cluster"\n\n[scheduler]'
    )
    (tmp_path / "expctl.toml").write_text(config_text, encoding="utf-8")
    requests = tmp_path / "handoffs" / "cluster" / "requests"
    requests.mkdir(parents=True)
    (requests / f"{EXAMPLE_ID}.toml").write_text(EXAMPLE_REQUEST, encoding="utf-8")

    config = load_config(tmp_path)
    _, path = load_request(tmp_path, config, EXAMPLE_ID, check_git=False)

    assert config.root == "handoffs/cluster"
    assert path.parent == requests


def test_list_limit_is_optional_and_must_be_positive(tmp_path: Path) -> None:
    (tmp_path / "expctl.toml").write_text(EXAMPLE_CONFIG, encoding="utf-8")
    assert load_config(tmp_path).list_limit is None

    configured = EXAMPLE_CONFIG.replace(
        "[scheduler]", "[display]\nlist_limit = 12\n\n[scheduler]"
    )
    (tmp_path / "expctl.toml").write_text(configured, encoding="utf-8")
    assert load_config(tmp_path).list_limit == 12

    for invalid in ("0", "-1", "true", '"12"'):
        invalid_config = EXAMPLE_CONFIG.replace(
            "[scheduler]", f"[display]\nlist_limit = {invalid}\n\n[scheduler]"
        )
        (tmp_path / "expctl.toml").write_text(invalid_config, encoding="utf-8")
        with pytest.raises(ExpctlError, match="display.list_limit"):
            load_config(tmp_path)


def test_root_directory_must_stay_inside_the_repo(tmp_path: Path) -> None:
    config_text = EXAMPLE_CONFIG.replace(
        "[scheduler]", '[paths]\nroot = "../elsewhere"\n\n[scheduler]'
    )
    (tmp_path / "expctl.toml").write_text(config_text, encoding="utf-8")

    with pytest.raises(ExpctlError, match="paths.root"):
        load_config(tmp_path)


def test_root_directory_symlink_must_stay_inside_the_repo(tmp_path: Path) -> None:
    if not _symlinks_allowed(tmp_path):
        pytest.skip("symlinks not permitted here")
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()
    (repo / "outside-link").symlink_to(outside, target_is_directory=True)
    config_text = EXAMPLE_CONFIG.replace(
        "[scheduler]", '[paths]\nroot = "outside-link"\n\n[scheduler]'
    )
    (repo / "expctl.toml").write_text(config_text, encoding="utf-8")

    with pytest.raises(ExpctlError, match="resolve inside the repository"):
        load_config(repo)


def test_wellformed_request_validates(tmp_path: Path) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)

    request, path = load_request(repo, config, EXAMPLE_ID, check_git=False)

    assert path.name == f"{EXAMPLE_ID}.toml"
    assert len(request["code"]["commit"]) == 40


def test_local_request_validates_an_executable_pinned_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path, LOCAL_REQUEST)
    config = load_config(repo)

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if args[1] == "cat-file":
            return subprocess.CompletedProcess(args, 0, "", "")
        if args[1] == "show":
            return subprocess.CompletedProcess(args, 0, "#!/usr/bin/env python3\n", "")
        assert args[1] == "ls-tree"
        return subprocess.CompletedProcess(
            args,
            0,
            f"100755 blob {'a' * 40}\tscripts/run-local.py\n",
            "",
        )

    monkeypatch.setattr(core, "_run", fake_run)

    request, _ = load_request(repo, config, EXAMPLE_ID)

    assert core._execution_table(request)[0] == "local"
    assert core.build_local_command(request) == [
        "./scripts/run-local.py",
        "--one",
        "two words",
    ]
    assert core._validate_request_git(repo, config, request) is None


def test_request_requires_one_backend_and_local_logs_are_exact(tmp_path: Path) -> None:
    both = LOCAL_REQUEST.replace(
        "[local]",
        '[slurm]\nscript = "scripts/sweep.slurm"\nmax_concurrent_nodes = 1\n\n[local]',
    )
    repo = _example_repo(tmp_path, both)
    config = load_config(repo)
    with pytest.raises(ExpctlError, match="exactly one"):
        load_request(repo, config, EXAMPLE_ID, check_git=False)

    wildcard = LOCAL_REQUEST.replace(
        'log_glob = "logs/local-{job_id}.out"',
        'log_glob = "logs/local-{job_id}-*.out"',
    )
    request_file = repo / "expctl" / "requests" / f"{EXAMPLE_ID}.toml"
    request_file.write_text(wildcard, encoding="utf-8")
    with pytest.raises(ExpctlError, match="exact log file"):
        load_request(repo, config, EXAMPLE_ID, check_git=False)


def test_local_gpus_must_be_a_non_negative_integer(tmp_path: Path) -> None:
    repo = _example_repo(tmp_path, LOCAL_REQUEST)
    config = load_config(repo)
    request_file = repo / "expctl" / "requests" / f"{EXAMPLE_ID}.toml"
    for value in ("-1", "true", '"2"', "1.5"):
        request_file.write_text(
            LOCAL_REQUEST.replace("[local.env]", f"gpus = {value}\n\n[local.env]"),
            encoding="utf-8",
        )
        with pytest.raises(ExpctlError, match=r"local\.gpus must be an integer"):
            load_request(repo, config, EXAMPLE_ID, check_git=False)

    request_file.write_text(
        LOCAL_REQUEST.replace("[local.env]", "gpus = 0\n\n[local.env]"),
        encoding="utf-8",
    )
    request, _ = load_request(repo, config, EXAMPLE_ID, check_git=False)
    assert request["local"]["gpus"] == 0
    summary = core._render_validate_summary(EXAMPLE_ID, request, verified_nodes=None)
    assert "GPUs" in summary
    assert core._request_gpus({"script": "run.sh"}) == "every GPU on the host"


def test_new_request_fills_git_identity_and_never_overwrites(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    template = repo / "expctl" / "templates" / "request.toml"
    template.parent.mkdir()
    template.write_text(core.STARTER_TEMPLATE, encoding="utf-8")
    monkeypatch.setattr(core, "_git_text", lambda *args: "a" * 40 + "\n")

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        output = "" if args[:2] == ["git", "status"] else "feature/better-ux\n"
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(
        core,
        "_run",
        fake_run,
    )
    experiment_id = "20260102-new-sweep"

    result = core.new_request(repo, config, experiment_id)
    request, path = load_request(
        repo, config, experiment_id, check_git=False, check_placeholders=False
    )

    assert result["path"] == f"expctl/requests/{experiment_id}.toml"
    assert result["branch"] == "feature/better-ux"
    assert request["id"] == experiment_id
    assert request["code"]["commit"] == "a" * 40
    assert request["code"]["branch"] == "feature/better-ux"
    assert request["code"]["worktree"].endswith("-new-sweep")
    rendered = core._render_new_result(result)
    assert "FIELD" in rendered and "VALUE" in rendered
    assert "NEXT STEPS" in rendered and "ACTION" in rendered
    original = path.read_text(encoding="utf-8")
    with pytest.raises(ExpctlError, match="already exists"):
        core.new_request(repo, config, experiment_id)
    assert path.read_text(encoding="utf-8") == original


def _fake_new_request_git(monkeypatch: pytest.MonkeyPatch, commit: str) -> None:
    monkeypatch.setattr(core, "_git_text", lambda *args: commit + "\n")

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        output = "" if args[:2] == ["git", "status"] else "main\n"
        return subprocess.CompletedProcess(args, 0, output, "")

    monkeypatch.setattr(core, "_run", fake_run)


def test_new_request_dates_a_bare_short_name_and_fills_the_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    template = repo / "expctl" / "templates" / "request.toml"
    template.parent.mkdir()
    template.write_text(core.STARTER_TEMPLATE, encoding="utf-8")
    _fake_new_request_git(monkeypatch, "a" * 40)
    today = core.dt.date.today().strftime("%Y%m%d")

    result = core.new_request(repo, config, "lr-sweep", title='LR "sweep" 学习率')

    assert result["experiment_id"] == f"{today}-lr-sweep"
    request, _ = load_request(
        repo, config, f"{today}-lr-sweep", check_git=False, check_placeholders=False
    )
    assert request["title"] == 'LR "sweep" 学习率'
    assert request["code"]["worktree"].endswith("-lr-sweep")

    with pytest.raises(ExpctlError, match="request.title must be a non-empty"):
        core.new_request(repo, config, "blank-title", title="  ")
    assert not (repo / "expctl" / "requests" / f"{today}-blank-title.toml").exists()
    with pytest.raises(ExpctlError, match="must look like YYYYMMDD"):
        core.new_request(repo, config, "Not_A_Name")


def test_new_request_from_another_request_pins_head_and_keeps_its_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source_text = EXAMPLE_REQUEST.replace(
        "title = ", 'rerun_of = "20251231-older"\nrerun_reason = "preempted"\ntitle = '
    ).replace("\n", "\r\n")
    repo = _example_repo(tmp_path)
    source = repo / "expctl" / "requests" / f"{EXAMPLE_ID}.toml"
    source.write_bytes(source_text.encode("utf-8"))
    config = load_config(repo)
    _fake_new_request_git(monkeypatch, "b" * 40)

    result = core.new_request(
        repo, config, "20260105-follow-up", source_id=EXAMPLE_ID, title="Follow-up"
    )

    assert result["copied_from"] == EXAMPLE_ID
    assert result["commit"] == "b" * 40
    copy, copy_path = load_request(repo, config, "20260105-follow-up", check_git=False)
    original, _ = load_request(repo, config, EXAMPLE_ID, check_git=False)
    assert copy["title"] == "Follow-up"
    assert copy["code"]["branch"] == "main"
    assert copy["code"]["commit"] == "b" * 40
    assert copy["code"]["worktree"].endswith("-follow-up")
    assert "rerun_of" not in copy and "rerun_reason" not in copy
    for key in ("question", "decision_rule", "slurm", "outputs"):
        assert copy[key] == original[key]
    # The copy keeps the source's line endings.
    assert b"\n" not in copy_path.read_bytes().replace(b"\r\n", b"")
    rendered = core._render_new_result(result)
    assert "Copied from" in rendered and f"Review {result['path']}" in rendered

    with pytest.raises(ExpctlError, match="request not found"):
        core.new_request(repo, config, "20260105-orphan", source_id="20260104-gone")


def test_rerun_as_a_bare_short_name_gets_todays_date(tmp_path: Path) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    _fake_receipt(repo, EXAMPLE_ID)
    today = core.dt.date.today().strftime("%Y%m%d")

    result = rerun_request(repo, config, EXAMPLE_ID, new_id="retry", check_git=False)

    assert result["experiment_id"] == f"{today}-retry"


def test_fields_change_without_touching_the_rest_of_a_request() -> None:
    source = (
        'title = "old"  # keep me\n'
        'question = """\ntitle = \'decoy\' [x]\n[slurm]\n""""\n'
        "\n"
        "[ slurm ] # a header\n"
        "script = 'a.sh'\n"
        'env."LR" = "1" # dotted\n'
        "\n"
        "[outputs]\n"
        "metrics = [ # first\n"
        '  "a", # ]\n'
        "  'b',\n"
        "] # last\n"
        'log_glob = "x"'
    )

    changed = core._with_fields(
        source,
        {
            ("title",): 'say "hi" \\ 你好',
            ("slurm", "env", "LR"): "2",
            ("slurm", "max_concurrent_nodes"): 4,
            ("outputs", "metrics"): ["c"],
            ("outputs", "log_glob"): None,
            ("notes", "why"): 'one\n"""two"""',
        },
        name="request.toml",
    )

    assert changed == source.replace('"old"', '"say \\"hi\\" \\\\ 你好"').replace(
        'env."LR" = "1" # dotted\n',
        'env."LR" = "2" # dotted\nmax_concurrent_nodes = 4\n',
    ).replace("[ # first\n  \"a\", # ]\n  'b',\n]", '["c"]').replace(
        'log_glob = "x"', '\n[notes]\nwhy = """\none\n""\\"two""\\""""\n'
    )
    # Long lists get a line per item, and CRLF files keep their line endings.
    names = [f"metric_number_{index}" for index in range(8)]
    crlf = core._with_fields(
        "[outputs]\r\nmetrics = []\r\n",
        {("outputs", "metrics"): names, ("title",): "a\nb"},
        name="request.toml",
    )
    assert crlf.count("\n") == crlf.count("\r\n") == 14
    assert core.tomllib.loads(crlf) == {"title": "a\nb", "outputs": {"metrics": names}}

    with pytest.raises(ExpctlError, match="slurm.env.LR in request.toml; edit it by"):
        core._with_fields(
            'slurm = {script = "a.sh"}\n',
            {("slurm", "env", "LR"): "2"},
            name="request.toml",
        )


def test_new_and_set_change_named_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _pinned_repo(tmp_path)
    monkeypatch.setattr(core, "find_repo_root", lambda: repo)
    head = _commit_all(repo, "add the policy")
    _write_pinned_request(repo, EXAMPLE_ID, head)
    _write_pinned_request(repo, "20260102-local", head, template=LOCAL_REQUEST)
    requests = repo / "expctl" / "requests"

    # Drafts of requests and results do not keep the next request from HEAD.
    (repo / "expctl" / "results" / EXAMPLE_ID).mkdir(parents=True)
    (repo / "expctl" / "results" / EXAMPLE_ID / "report.md").write_text("done")
    assert (
        core.main(
            [
                *("new", "20260103-lr", "--from", EXAMPLE_ID, "--title", "LR 2"),
                *("--set", "env.LR=2e-4", "--set", "metrics=loss gen_ppl"),
                *("--unset", "env.NUM_SAMPLES", "--set", "question=a = b?"),
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    assert result["uncommitted_changes"] == []
    assert {item["field"]: item["after"] for item in result["changed"]} == {
        "title": "LR 2",
        "slurm.env.LR": "2e-4",
        "outputs.metrics": ["loss", "gen_ppl"],
        "slurm.env.NUM_SAMPLES": None,
        "question": "a = b?",
    }
    created = core.tomllib.loads(
        (requests / "20260103-lr.toml").read_text(encoding="utf-8")
    )
    assert created["slurm"]["env"] == {"LR": "2e-4"}
    assert "slurm.env.LR" in core._render_new_result(result)

    before = (requests / "20260102-local.toml").read_text(encoding="utf-8")
    assert (
        core.main(
            [
                *("set", "local", "args=--seed 2 --name 'two words'", "gpus=2"),
                *("notes.requirements=[]", "--unset", "env.LOCAL_VALUE"),
            ]
        )
        == 0
    )
    result = json.loads(capsys.readouterr().out)
    changed = core.tomllib.loads(
        (requests / "20260102-local.toml").read_text(encoding="utf-8")
    )
    assert changed["local"] == {
        "script": "scripts/run-local.py",
        "args": ["--seed", "2", "--name", "two words"],
        "gpus": 2,
        "env": {},
    }
    assert changed["notes"] == {"requirements": []}
    rendered = core._render_set_result(result)
    assert "BEFORE" in rendered and "local.gpus" in rendered and "(none)" in rendered
    unchanged = core.set_fields(
        repo, load_config(repo), "20260102-local", [("gpus", "2")]
    )
    assert "nothing changed" in core._render_set_result(unchanged)

    # A change that would not validate leaves the file as it was.
    (requests / "20260102-local.toml").write_text(before, encoding="utf-8")
    for arguments, message in (
        (["set", "local"], "nothing to change"),
        (["set", "local", "gpus=many"], "gpus needs a number"),
        (["set", "local", "gpus=-1"], "local.gpus must be an integer"),
        (["set", "local", "args='open"], "args needs a list"),
        (["set", "local", "title= "], "title must be a non-empty string"),
        (["set", "local", "--unset", "env.NO"], "the request has no env.NO"),
        (["set", "local", "slurm.script=x"], "unknown field: slurm.script"),
        (["set", "local", "scirpt=x"], "unknown field: scirpt"),
        (["set", "local", "code.commit=x"], "expctl pin"),
    ):
        assert core.main(arguments) == 2, arguments
        assert message in capsys.readouterr().err, arguments
    assert (requests / "20260102-local.toml").read_text(encoding="utf-8") == before
    with pytest.raises(SystemExit):
        core.main(["set", "local", "title"])
    assert "must look like NAME=VALUE" in capsys.readouterr().err
    _fake_receipt(repo, "20260102-local")
    assert core.main(["set", "local", "title=x"]) == 2
    assert "already submitted" in capsys.readouterr().err


def test_show_prints_the_template_of_new_requests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _example_repo(tmp_path)
    monkeypatch.setattr(core, "find_repo_root", lambda: repo)
    assert core.main(["show", "--template"]) == 2
    assert "run `expctl init`" in capsys.readouterr().err
    template = repo / "expctl" / "templates" / "request.toml"
    template.parent.mkdir()
    template.write_text(core.STARTER_TEMPLATE, encoding="utf-8")

    assert core.main(["show", "--template"]) == 0
    assert json.loads(capsys.readouterr().out) == core._BUILTIN_TEMPLATE
    with pytest.raises(SystemExit):
        core.main(["show"])

    # A draft can be read before it is valid.
    assert core.main(["show", EXAMPLE_ID]) == 2
    assert "is not in this clone" in capsys.readouterr().err
    assert core.main(["show", EXAMPLE_ID, "--no-validate"]) == 0
    draft = json.loads(capsys.readouterr().out)
    assert draft == core.tomllib.loads(EXAMPLE_REQUEST)


def test_new_request_uses_real_git_metadata(tmp_path: Path) -> None:
    repo = tmp_path / "My Project"
    repo.mkdir()
    _git(repo, "init", "-q")
    init_repo(repo)
    (repo / "train.py").write_text("version = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(
        repo,
        "-c",
        "user.name=expctl tests",
        "-c",
        "user.email=expctl@example.invalid",
        "commit",
        "-q",
        "-m",
        "initial",
    )
    config = load_config(repo)
    experiment_id = "20260103-real-git"
    (repo / "train.py").write_text("version = 2\n", encoding="utf-8")

    with pytest.raises(ExpctlError, match="not included in the pinned HEAD"):
        core.new_request(repo, config, experiment_id)
    result = core.new_request(repo, config, experiment_id, allow_dirty=True)

    assert result["commit"] == _git(repo, "rev-parse", "HEAD")
    assert result["branch"] == _git(repo, "branch", "--show-current")
    assert result["worktree"] == "my-project-real-git"
    assert any("train.py" in change for change in result["uncommitted_changes"])
    request, _ = load_request(
        repo, config, experiment_id, check_git=False, check_placeholders=False
    )
    assert request["code"]["commit"] == result["commit"]


def test_request_cannot_exceed_the_node_ceiling(tmp_path: Path) -> None:
    text = EXAMPLE_REQUEST.replace(
        "max_concurrent_nodes = 4", "max_concurrent_nodes = 5"
    )
    repo = _example_repo(tmp_path, text)
    config = load_config(repo)

    with pytest.raises(ExpctlError, match="max_total_nodes"):
        load_request(repo, config, EXAMPLE_ID, check_git=False)


def test_max_concurrent_nodes_is_optional_without_a_node_budget(
    tmp_path: Path,
) -> None:
    repo = _pinned_repo(
        tmp_path, EXAMPLE_CONFIG.replace("max_total_nodes = 4", "max_total_nodes = 0")
    )
    script = repo / "scripts" / "sweep.slurm"
    script.parent.mkdir()
    script.write_text("#!/bin/bash\n#SBATCH -p example-partition\n", encoding="utf-8")
    commit = _commit_all(repo, "script without a node envelope")
    unlimited = EXAMPLE_REQUEST.replace("max_concurrent_nodes = 4\n", "")
    _write_pinned_request(repo, EXAMPLE_ID, commit, template=unlimited)
    _write_pinned_request(repo, "20260102-capped", commit)
    config = load_config(repo)

    request, _ = load_request(repo, config, EXAMPLE_ID)
    assert "max_concurrent_nodes" not in request["slurm"]
    assert core._validate_request_git(repo, config, request) is None
    with pytest.raises(ExpctlError, match="explicit integer"):
        load_request(repo, config, "20260102-capped")
    statuses = {row["id"]: row["status"] for row in core.list_requests(repo, config)}
    assert statuses == {EXAMPLE_ID: "requested", "20260102-capped": "invalid"}


def test_unlimited_request_still_needs_a_node_envelope_for_the_budget(
    tmp_path: Path,
) -> None:
    repo = _pinned_repo(tmp_path)
    script = repo / "scripts" / "sweep.slurm"
    script.parent.mkdir()
    unlimited = EXAMPLE_REQUEST.replace("max_concurrent_nodes = 4\n", "")
    config = load_config(repo)

    script.write_text("#!/bin/bash\n#SBATCH -p example-partition\n", encoding="utf-8")
    _write_pinned_request(
        repo, EXAMPLE_ID, _commit_all(repo, "no nodes"), template=unlimited
    )
    with pytest.raises(ExpctlError, match="explicit integer"):
        load_request(repo, config, EXAMPLE_ID)

    script.write_text(
        "#!/bin/bash\n#SBATCH -p example-partition\n#SBATCH --nodes=8\n",
        encoding="utf-8",
    )
    _write_pinned_request(
        repo, EXAMPLE_ID, _commit_all(repo, "too many"), template=unlimited
    )
    with pytest.raises(ExpctlError, match="scheduler.max_total_nodes=4"):
        load_request(repo, config, EXAMPLE_ID)

    script.write_text(
        "#!/bin/bash\n#SBATCH -p example-partition\n#SBATCH --nodes=2\n",
        encoding="utf-8",
    )
    _write_pinned_request(
        repo, EXAMPLE_ID, _commit_all(repo, "fits"), template=unlimited
    )
    request, _ = load_request(repo, config, EXAMPLE_ID)
    assert core._validate_request_git(repo, config, request) == 2


def test_unlimited_request_reserves_the_derived_nodes_against_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    request = tomllib.loads(EXAMPLE_REQUEST.replace("max_concurrent_nodes = 4\n", ""))
    _stub_submit_preflight(monkeypatch, repo, request)
    monkeypatch.setattr(
        core,
        "_run",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 0, "123;cluster\n", ""),
    )
    monkeypatch.setattr(
        core, "_node_budget_guard", lambda *args: core.contextlib.nullcontext()
    )
    budgeted: list[int] = []

    def fake_budget(_repo: Path, _config: Config, requested: int) -> dict[str, int]:
        budgeted.append(requested)
        return {"requested_nodes": requested}

    monkeypatch.setattr(core, "_check_node_budget", fake_budget)

    preview = submit_request(
        repo,
        config,
        EXAMPLE_ID,
        dry_run=True,
        skip_node_check=False,
        worktree_root=None,
    )
    assert preview["declared_max_concurrent_nodes"] is None
    assert preview["verified_max_concurrent_nodes"] == 1

    receipt = submit_request(
        repo,
        config,
        EXAMPLE_ID,
        dry_run=False,
        skip_node_check=False,
        worktree_root=tmp_path.parent / f"{tmp_path.name}-worktrees",
    )
    assert budgeted == [1]
    assert receipt["declared_max_concurrent_nodes"] is None
    assert receipt["verified_max_concurrent_nodes"] == 1


def test_node_envelope_rendering_handles_unlimited_requests() -> None:
    assert core._format_node_envelope(2, 4) == "2 verified / 4 declared"
    assert core._format_node_envelope(2, None) == "2 verified / unlimited"
    assert (
        core._format_node_envelope(None, None) == "not derived from script / unlimited"
    )


def test_submit_all_handles_every_request_without_a_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    _write_pinned_request(repo, "20251231-older", ZERO_COMMIT)
    _write_pinned_request(repo, "20260102-broken", ZERO_COMMIT)
    _write_pinned_request(repo, "20260103-done", ZERO_COMMIT)
    receipt = core.result_dir(repo, config, "20260103-done") / "receipt.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text("{}", encoding="utf-8")
    attempted: list[tuple[str, bool]] = []

    def fake_submit(
        _repo: Path, _config: Config, experiment_id: str, **kwargs: Any
    ) -> dict[str, Any]:
        attempted.append((experiment_id, kwargs["dry_run"]))
        if experiment_id == "20260102-broken":
            raise ExpctlError("SLURM node budget would exceed 4")
        return {"experiment_id": experiment_id, "job_id": "1"}

    monkeypatch.setattr(core, "submit_request", fake_submit)

    assert core.requested_experiment_ids(repo, config) == [
        "20251231-older",
        EXAMPLE_ID,
        "20260102-broken",
    ]
    result = core.submit_requested(
        repo, config, dry_run=False, skip_node_check=False, worktree_root=None
    )

    assert attempted == [
        ("20251231-older", False),
        (EXAMPLE_ID, False),
        ("20260102-broken", False),
    ]
    assert [item["experiment_id"] for item in result["results"]] == [
        "20251231-older",
        EXAMPLE_ID,
    ]
    assert result["failed"] == [
        {
            "experiment_id": "20260102-broken",
            "error": "SLURM node budget would exceed 4",
        }
    ]
    text = core._render_submit_batch_result(
        result, dry_run=False, worktree_root=None, skip_node_check=False
    )
    assert "SUBMITTED 2 OF 3 REQUESTED" in text
    assert "20260102-broken" in text and "node budget" in text
    assert core._render_submit_batch_result(
        {"requested": [], "results": [], "failed": []},
        dry_run=True,
        worktree_root=None,
        skip_node_check=False,
    ).startswith("No requested experiments")


def test_submit_all_cli_reports_failures_with_a_nonzero_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _example_repo(tmp_path)
    monkeypatch.setattr(core, "find_repo_root", lambda: repo)
    _write_pinned_request(repo, "20260102-broken", ZERO_COMMIT)

    def fake_submit(
        _repo: Path, _config: Config, experiment_id: str, **kwargs: Any
    ) -> dict[str, Any]:
        if experiment_id == "20260102-broken":
            raise ExpctlError("commit is not in this clone")
        return {"experiment_id": experiment_id, "command": ["sbatch"]}

    monkeypatch.setattr(core, "submit_request", fake_submit)

    assert core.main(["submit", "--all", "--dry-run", "--json"]) == 2
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["dry_run"] is True
    assert payload["requested"] == [EXAMPLE_ID, "20260102-broken"]
    assert [item["experiment_id"] for item in payload["results"]] == [EXAMPLE_ID]
    assert payload["failed"][0]["experiment_id"] == "20260102-broken"
    assert "1 of 2 requested experiments failed" in captured.err

    (repo / "expctl" / "requests" / "20260102-broken.toml").unlink()
    assert core.main(["submit", "--all", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["failed"] == []

    assert core.main(["submit", "--json"]) == 2
    assert "exactly one of" in capsys.readouterr().err
    assert core.main(["submit", EXAMPLE_ID, "--all", "--json"]) == 2
    assert "exactly one of" in capsys.readouterr().err


def test_plain_names_reject_dot_segments(tmp_path: Path) -> None:
    text = EXAMPLE_REQUEST.replace('worktree = "myproject-example"', 'worktree = ".."')
    repo = _example_repo(tmp_path, text)
    config = load_config(repo)

    with pytest.raises(ExpctlError, match="plain directory name"):
        load_request(repo, config, EXAMPLE_ID, check_git=False)

    (repo / "expctl.toml").write_text(
        EXAMPLE_CONFIG.replace(
            'shared_dirs = [".venv", "data", "runs", "logs"]',
            'shared_dirs = [".."]',
        ).replace('create_missing = ["runs", "logs"]', "create_missing = []"),
        encoding="utf-8",
    )
    with pytest.raises(ExpctlError, match="plain directory name"):
        load_config(repo)


def test_log_glob_rejects_unknown_placeholders_cleanly(tmp_path: Path) -> None:
    request_text = EXAMPLE_REQUEST.replace(
        'log_glob = "logs/example-{job_id}_*.out"',
        'log_glob = "logs/{job_id}-{task}.out"',
    )
    repo = _example_repo(tmp_path, request_text)
    config = load_config(repo)

    with pytest.raises(ExpctlError, match="supports only the plain .*job_id"):
        load_request(repo, config, EXAMPLE_ID, check_git=False)


def test_metric_names_must_match_the_extractor_grammar(tmp_path: Path) -> None:
    request = EXAMPLE_REQUEST.replace(
        'metrics = ["gen_ppl"]', 'metrics = ["loss total"]'
    )
    repo = _example_repo(tmp_path, request)
    config = load_config(repo)

    with pytest.raises(ExpctlError, match="outputs.metrics entries must match"):
        load_request(repo, config, EXAMPLE_ID, check_git=False)


def test_script_node_envelope_includes_array_throttle() -> None:
    lines = ["#!/bin/bash", "#SBATCH --nodes=2", "#SBATCH --array=0-9%3"]

    assert _script_max_concurrent_nodes(lines, "job.slurm") == 6
    assert _script_max_concurrent_nodes(["#SBATCH -N 1-4"], "job.slurm") == 4
    with pytest.raises(ExpctlError, match="explicit integer"):
        _script_max_concurrent_nodes(["#!/bin/bash"], "job.slurm")
    with pytest.raises(ExpctlError, match="numeric indexes"):
        _script_max_concurrent_nodes(
            ["#SBATCH --nodes=1", "#SBATCH --array=$TASKS"], "job.slurm"
        )
    with pytest.raises(ExpctlError, match="heterogeneous"):
        _script_max_concurrent_nodes(
            ["#SBATCH --nodes=1", "#SBATCH hetjob", "#SBATCH --nodes=2"],
            "job.slurm",
        )
    assert (
        _script_max_concurrent_nodes(
            ["#SBATCH --nodes=2", "echo start", "#SBATCH --nodes=1"], "job.slurm"
        )
        == 2
    )


SLURM_ARRAY_SCRIPT = """\
#!/bin/bash
#SBATCH -p example-partition
#SBATCH --job-name=sweep
#SBATCH --nodes=1
#SBATCH --cpus-per-task=8
#SBATCH --array=0-2
#SBATCH --output=logs/example-%A_%a.out
echo running
"""


def test_array_indexes_list_every_task_with_its_throttle() -> None:
    assert core._array_indexes("0-3") == ([0, 1, 2, 3], 4)
    assert core._array_indexes("1,4-8:2%2") == ([1, 4, 6, 8], 2)
    assert core._array_task_count("0-9%3") == (10, 3)
    with pytest.raises(ExpctlError, match="throttle"):
        core._array_indexes("0-3%0")


def test_slurm_output_patterns_expand_like_the_scheduler() -> None:
    fields = {"A": "42", "a": "7", "j": "42_7", "u": "ada", "x": "sweep"}

    assert (
        core._expand_slurm_filename("logs/%x-%A_%a.out", fields)
        == "logs/sweep-42_7.out"
    )
    assert core._expand_slurm_filename("logs/%j-%3a.out", fields) == "logs/42_7-007.out"
    assert core._expand_slurm_filename("100%% -%u-%Q", fields) == "100% -ada-%Q"


def test_local_slurm_plan_maps_array_tasks_onto_one_host(tmp_path: Path) -> None:
    request = tomllib.loads(EXAMPLE_REQUEST)
    worktree = tmp_path / "worktree"

    plan = core.build_local_slurm_plan(
        request,
        SLURM_ARRAY_SCRIPT.splitlines(),
        worktree=worktree,
        experiment_id=EXAMPLE_ID,
        job_id="90000001",
    )

    assert plan["argv"] == ["bash", "scripts/sweep.slurm"]
    assert plan["array"] == "0-2"
    assert plan["env"]["SLURM_SUBMIT_DIR"] == str(worktree)
    assert plan["env"]["SLURM_JOB_NAME"] == "sweep"
    assert plan["env"]["SLURM_JOB_PARTITION"] == "example-partition"
    assert plan["env"]["SLURM_CPUS_PER_TASK"] == "8"
    assert plan["env"]["NUM_SAMPLES"] == "256"
    assert [task["task_id"] for task in plan["tasks"]] == [0, 1, 2]
    assert [task["output"] for task in plan["tasks"]] == [
        f"logs/example-90000001_{index}.out" for index in range(3)
    ]
    assert plan["tasks"][0]["env"] == {
        "SLURM_JOB_ID": "90000001_0",
        "SLURM_JOBID": "90000001_0",
        "SLURM_ARRAY_JOB_ID": "90000001",
        "SLURM_ARRAY_TASK_ID": "0",
        "SLURM_ARRAY_TASK_COUNT": "3",
        "SLURM_ARRAY_TASK_MIN": "0",
        "SLURM_ARRAY_TASK_MAX": "2",
    }
    assert core._local_slurm_warnings(
        request, plan, verified_nodes=3, job_id="90000001"
    ) == [
        (
            "the script can occupy 3 concurrent nodes under SLURM; "
            "this host runs it one task at a time"
        )
    ]


def test_local_slurm_plan_falls_back_to_slurm_default_log_names(
    tmp_path: Path,
) -> None:
    request = tomllib.loads(EXAMPLE_REQUEST)

    plan = core.build_local_slurm_plan(
        request,
        ["#!/bin/bash", "#SBATCH --nodes=1"],
        worktree=tmp_path / "worktree",
        experiment_id=EXAMPLE_ID,
        job_id="90000002",
    )

    assert plan["array"] is None
    assert plan["tasks"][0]["task_id"] is None
    assert plan["tasks"][0]["output"] == "slurm-90000002.out"
    assert plan["tasks"][0]["env"]["SLURM_JOB_ID"] == "90000002"
    assert core._local_slurm_warnings(
        request, plan, verified_nodes=1, job_id="90000002"
    ) == [
        (
            "outputs.log_glob (logs/example-90000002_*.out) does not match "
            "slurm-90000002.out; collect only copies logs the glob matches"
        )
    ]


def test_local_slurm_plan_separates_a_distinct_error_file(tmp_path: Path) -> None:
    def plan_for(*directives: str) -> dict[str, Any]:
        return core.build_local_slurm_plan(
            tomllib.loads(EXAMPLE_REQUEST),
            ["#SBATCH --nodes=1", *directives],
            worktree=tmp_path / "worktree",
            experiment_id=EXAMPLE_ID,
            job_id="90000003",
        )

    separate = plan_for("#SBATCH -o logs/a-%j.out", "#SBATCH -e logs/a-%j.err")
    assert separate["tasks"][0]["output"] == "logs/a-90000003.out"
    assert separate["tasks"][0]["error"] == "logs/a-90000003.err"

    merged = plan_for("#SBATCH -o logs/a-%j.out", "#SBATCH -e logs/a-%j.out")
    assert merged["tasks"][0]["error"] is None

    with pytest.raises(ExpctlError, match="must stay inside the repository"):
        plan_for("#SBATCH --output=/var/log/%j.out")


def test_local_task_accounting_reports_each_array_task(tmp_path: Path) -> None:
    status_path = tmp_path / "local-status.json"
    status_path.write_text(
        json.dumps(
            {
                "returncode": 1,
                "started_at": "2026-01-01T00:00:00+00:00",
                "finished_at": "2026-01-01T00:01:00+00:00",
                "tasks": [
                    {"job_id": "7_0", "task_id": 0, "returncode": 0},
                    {"job_id": "7_1", "task_id": 1, "returncode": 1, "error": "boom"},
                ],
            }
        ),
        encoding="utf-8",
    )

    accounting, running = core._local_accounting({"job_id": "7"}, status_path)

    assert running is False
    assert accounting["state"] == "MIXED"
    assert accounting["jobs"] == [
        {"job_id": "7_0", "state": "COMPLETED", "exit_code": "0:0"},
        {"job_id": "7_1", "state": "FAILED", "exit_code": "1:0"},
    ]
    assert accounting["detail"] == "7_1: boom"


def test_required_scheduler_line_after_code_is_not_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    monkeypatch.setattr(
        core,
        "_run",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 0, "", ""),
    )
    monkeypatch.setattr(
        core,
        "_git_text",
        lambda *args: (
            "#!/bin/bash\n#SBATCH --nodes=1\necho start\n#SBATCH -p example-partition\n"
        ),
    )

    with pytest.raises(ExpctlError, match="missing the required line"):
        load_request(repo, config, EXAMPLE_ID)


def test_ambient_sbatch_options_are_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SBATCH_NODES", "99")
    monkeypatch.setenv("EXPCTL_TEST_VALUE", "kept")

    environment, removed = core._sbatch_environment()

    assert removed == ["SBATCH_NODES"]
    assert "SBATCH_NODES" not in environment
    assert environment["EXPCTL_TEST_VALUE"] == "kept"


def test_sbatch_command_is_argument_safe(tmp_path: Path) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    request, _ = load_request(repo, config, EXAMPLE_ID, check_git=False)

    assert build_sbatch_command(request) == [
        "sbatch",
        "--parsable",
        "--export=ALL,NUM_SAMPLES=256",
        "scripts/sweep.slurm",
    ]
    assert build_sbatch_command(request, ("-p", "example-partition")) == [
        "sbatch",
        "--parsable",
        "--export=ALL,NUM_SAMPLES=256",
        "-p",
        "example-partition",
        "scripts/sweep.slurm",
    ]


def test_extract_metrics_keeps_last_value() -> None:
    text = "gen_ppl: 40\nignored: 1\ngen_ppl = 24.65\ngen_ppl_full: 30.5\n"

    assert extract_metrics(text, ["gen_ppl", "gen_ppl_full"]) == {
        "gen_ppl": 24.65,
        "gen_ppl_full": 30.5,
    }


def test_extract_metrics_reads_column_aligned_lines() -> None:
    # Plain metric dumps with no colon, just column alignment, still parse.
    text = (
        "  gen_ppl                        24.6500\n"
        "  gap   3 blocks          0.0400\n"
        "  different sample       0.0100   <- unrelated-document floor\n"
        "  gen_blockovlp_ratio_d32: 1.02\n"
    )

    assert extract_metrics(text, ["gen_ppl", "gen_blockovlp_ratio_d32"]) == {
        "gen_ppl": 24.65,
        "gen_blockovlp_ratio_d32": 1.02,
    }


def test_list_table_aligns_cjk_and_truncates_to_terminal_width() -> None:
    rows = [
        {
            "id": "20260828-decoder-cross-repo",
            "status": "requested",
            "title": "跨仓库解码器实验：这个标题需要被安全截断",
        },
        {
            "id": "20260828-decoder-metric",
            "status": "submission_unknown",
            "title": "line one\nline two\x1b[31m",
        },
    ]

    table = core._render_list_table(rows, terminal_width=80, color=False)
    lines = table.splitlines()

    assert lines[0].startswith("EXPERIMENT ID")
    assert len(lines) == 4
    assert all(core._display_width(line) <= 80 for line in lines)
    assert "…" in table
    assert "line one line two?[31m" in table
    assert core._display_width("实验A") == 5
    narrow = core._render_list_table(rows, terminal_width=30, color=False)
    assert all(core._display_width(line) <= 30 for line in narrow.splitlines())


def test_list_table_colors_status_only_when_requested() -> None:
    rows = [{"id": EXAMPLE_ID, "status": "collected", "title": "done"}]

    plain = core._render_list_table(rows, terminal_width=80, color=False)
    colored = core._render_list_table(rows, terminal_width=80, color=True)

    assert "\x1b[" not in plain
    assert "\x1b[32m" in colored
    assert colored.endswith("done")


def test_summary_table_aligns_cjk_and_sanitizes_control_characters() -> None:
    rendered = core._render_summary(
        "SUMMARY",
        [("实验", "中文 value"), ("Detail", "line one\nline two\x1b[31m")],
        next_steps=["expctl status 20260829-example --watch"],
    )

    lines = rendered.splitlines()
    assert lines[0] == "SUMMARY"
    assert lines[1].startswith("FIELD   VALUE")
    assert lines[2][6:8] == "  "
    assert "实验    中文 value" in rendered
    assert "line one line two?[31m" in rendered
    assert "NEXT STEPS\nSTEP  ACTION" in rendered


def test_list_tsv_is_single_line_per_request_and_parser_exposes_formats() -> None:
    rows = [{"id": EXAMPLE_ID, "status": "requested", "title": "a\tb\nc"}]

    assert core._render_list_tsv(rows) == f"{EXAMPLE_ID}\trequested\ta b c"
    assert core._parser().parse_args(["list", "--table"]).list_format == "table"
    assert core._parser().parse_args(["list", "--tsv"]).list_format == "tsv"
    assert core._parser().parse_args(["list", "--json"]).list_format == "json"
    collect_args = core._parser().parse_args(
        ["collect", EXAMPLE_ID, "--worktree-root", "worktrees"]
    )
    assert collect_args.worktree_root == Path("worktrees")
    assert core._parser().parse_args(["new", EXAMPLE_ID]).json is False
    assert (
        core._parser().parse_args(["new", EXAMPLE_ID, "--allow-dirty"]).allow_dirty
        is True
    )
    assert core._parser().parse_args(["status", EXAMPLE_ID, "--json"]).json is True
    list_args = core._parser().parse_args(
        [
            "list",
            "--status",
            "running,failed",
            "--status",
            "requested",
            "--sort",
            "oldest",
            "--limit",
            "2",
        ]
    )
    assert list_args.status == [("running", "failed"), ("requested",)]
    assert list_args.sort == "oldest" and list_args.limit == 2
    assert list_args.all is False
    assert core._parser().parse_args(["list", "--all"]).all is True


def test_list_filters_sorts_and_limits_after_live_status_resolution() -> None:
    rows = [
        {"id": "20260101-old", "status": "requested", "title": "old"},
        {"id": "20260103-new", "status": "RUNNING", "title": "new"},
        {"id": "20260102-middle", "status": "FAILED", "title": "middle"},
    ]

    selected = core._select_list_rows(
        rows,
        statuses={"running", "failed"},
        sort_order="newest",
        limit=1,
    )

    assert selected == [rows[1]]


def test_list_caches_git_validation_for_shared_commits_and_scripts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    second_id = "20260102-second"
    second = EXAMPLE_REQUEST.replace(EXAMPLE_ID, second_id)
    (repo / "expctl" / "requests" / f"{second_id}.toml").write_text(
        second, encoding="utf-8"
    )
    config = load_config(repo)
    queries: list[tuple[str, list[str]]] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        assert args[:2] == ["git", "cat-file"], args
        names = kwargs["input"].decode("utf-8").splitlines()
        queries.append((args[2], names))
        if args[2] == "--batch-check":
            output = "".join(f"{ZERO_COMMIT} commit 200\n" for _ in names)
        else:
            content = "#SBATCH -p example-partition\n#SBATCH --nodes=1\n"
            output = "".join(
                f"{ZERO_COMMIT} blob {len(content)}\n{content}\n" for _ in names
            )
        return subprocess.CompletedProcess(args, 0, output.encode("utf-8"), b"")

    monkeypatch.setattr(core, "_run", fake_run)

    rows = core.list_requests(repo, config)

    assert [row["id"] for row in rows] == [EXAMPLE_ID, second_id]
    assert [row["status"] for row in rows] == ["requested", "requested"]
    assert queries == [
        ("--batch-check", [f"{ZERO_COMMIT}^{{commit}}"]),
        ("--batch", [f"{ZERO_COMMIT}:scripts/sweep.slurm"]),
    ]


def _commit_all(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c",
        "user.name=expctl tests",
        "-c",
        "user.email=expctl@example.invalid",
        "commit",
        "-q",
        "-m",
        message,
    )
    return _git(repo, "rev-parse", "HEAD")


def _pinned_repo(tmp_path: Path, config_text: str = EXAMPLE_CONFIG) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "expctl.toml").write_text(config_text, encoding="utf-8")
    (repo / "expctl" / "requests").mkdir(parents=True)
    return repo


def _write_pinned_request(
    repo: Path,
    experiment_id: str,
    commit: str,
    *,
    template: str = EXAMPLE_REQUEST,
    script: str | None = None,
) -> None:
    text = template.replace(EXAMPLE_ID, experiment_id).replace(ZERO_COMMIT, commit)
    if script is not None:
        text = text.replace("scripts/sweep.slurm", script).replace(
            "scripts/run-local.py", script
        )
    (repo / "expctl" / "requests" / f"{experiment_id}.toml").write_text(
        text, encoding="utf-8"
    )


def test_list_verifies_distinct_pinned_commits_with_two_git_queries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _pinned_repo(tmp_path)
    script = repo / "scripts" / "sweep.slurm"
    script.parent.mkdir()
    script.write_text(
        "#!/bin/bash\n#SBATCH -p example-partition\n#SBATCH --nodes=1\n",
        encoding="utf-8",
    )
    first = _commit_all(repo, "first")
    (repo / "notes.txt").write_text("second", encoding="utf-8")
    second = _commit_all(repo, "second")
    script.write_text("#!/bin/bash\n#SBATCH --nodes=1\n", encoding="utf-8")
    third = _commit_all(repo, "third")
    _write_pinned_request(repo, "20260101-first", first)
    _write_pinned_request(repo, "20260102-second", second)
    _write_pinned_request(repo, "20260103-third", third)
    _write_pinned_request(repo, "20260104-unfetched", "f" * 40)
    _write_pinned_request(repo, "20260105-noscript", second, script="scripts/no.slurm")
    config = load_config(repo)
    real_run = core._run
    commands: list[list[str]] = []

    def counting_run(
        args: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[Any]:
        commands.append(args[:3])
        return real_run(args, **kwargs)

    monkeypatch.setattr(core, "_run", counting_run)
    expected = {
        "20260101-first": ("requested", "Example sweep"),
        "20260102-second": ("requested", "Example sweep"),
        "20260103-third": ("invalid", "missing the required line"),
        "20260104-unfetched": ("invalid", "is not in this clone"),
        "20260105-noscript": ("invalid", "does not exist at commit"),
    }

    rows = core.list_requests(repo, config)

    assert commands == [
        ["git", "cat-file", "--batch-check"],
        ["git", "cat-file", "--batch"],
    ]
    assert {row["id"]: row["status"] for row in rows} == {
        experiment_id: status for experiment_id, (status, _) in expected.items()
    }
    for row in rows:
        assert expected[row["id"]][1] in row["title"], row

    # Without batched answers, per-request Git validation still resolves rows.
    monkeypatch.setattr(core, "_git_cat_file_batch", lambda *args, **kwargs: None)
    commands.clear()

    assert core.list_requests(repo, config) == rows
    assert ["git", "show", f"{first}:scripts/sweep.slurm"] in commands


def test_policy_change_does_not_invalidate_requests_that_already_have_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A later required line applies to new submissions, not to finished ones."""
    repo = _pinned_repo(tmp_path)
    script = repo / "scripts" / "sweep.slurm"
    script.parent.mkdir()
    script.write_text(
        "#!/bin/bash\n#SBATCH -p example-partition\n#SBATCH --nodes=1\n",
        encoding="utf-8",
    )
    commit = _commit_all(repo, "old partition line")
    for experiment_id in ("20260101-done", "20260102-running", "20260103-pending"):
        _write_pinned_request(repo, experiment_id, commit)
    results = repo / "expctl" / "results"
    (results / "20260101-done").mkdir(parents=True)
    (results / "20260101-done" / "receipt.json").write_text(
        json.dumps({"status": "collected"}), encoding="utf-8"
    )
    (results / "20260101-done" / "report.md").write_text("# done\n", encoding="utf-8")
    (results / "20260102-running").mkdir(parents=True)
    (results / "20260102-running" / "receipt.json").write_text(
        json.dumps({"status": "failed", "backend": "slurm"}), encoding="utf-8"
    )
    # The policy changes after all three were filed.
    (repo / "expctl.toml").write_text(
        EXAMPLE_CONFIG.replace("example-partition", "new-partition"), encoding="utf-8"
    )
    config = load_config(repo)

    rows = {row["id"]: row for row in core.list_requests(repo, config)}

    assert {k: row["status"] for k, row in rows.items()} == {
        "20260101-done": "reviewed",
        "20260102-running": "failed",
        "20260103-pending": "invalid",
    }
    assert "missing the required line" in rows["20260103-pending"]["title"]

    result = core.validate_requests(repo, config)
    assert result["submitted"] == ["20260101-done", "20260102-running"]
    assert result["valid"] == []
    assert [item["experiment_id"] for item in result["invalid"]] == ["20260103-pending"]
    rendered = core._render_validate_batch_result(result)
    assert rendered.startswith(
        "VALIDATED 3 REQUESTS: 0 VALID, 1 INVALID, 2 ALREADY SUBMITTED\n"
    )
    monkeypatch.setattr(core, "find_repo_root", lambda: repo)
    assert core.main(["validate", "--all", "--json"]) == 2
    assert capsys.readouterr().err == "error: 1 of 3 requests are invalid\n"
    # A new submission is still held to the current policy.
    with pytest.raises(ExpctlError, match="missing the required line"):
        core.load_request(repo, config, "20260103-pending")


def test_list_batches_local_script_mode_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _pinned_repo(
        tmp_path,
        EXAMPLE_CONFIG.replace(
            'required_script_lines = ["#SBATCH -p example-partition"]',
            "required_script_lines = []",
        ),
    )
    scripts = repo / "scripts"
    scripts.mkdir()
    for name in ("run-local.py", "plain.py"):
        (scripts / name).write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    # With core.filemode, the `git add -A` in _commit_all restages the mode on
    # disk, so the executable bit has to be there too and not only in the index.
    (scripts / "run-local.py").chmod(0o755)
    _git(repo, "add", "-A")
    _git(repo, "update-index", "--chmod=+x", "scripts/run-local.py")
    commit = _commit_all(repo, "local scripts")
    _write_pinned_request(repo, "20260101-exec", commit, template=LOCAL_REQUEST)
    _write_pinned_request(
        repo,
        "20260102-plain",
        commit,
        template=LOCAL_REQUEST,
        script="scripts/plain.py",
    )
    _write_pinned_request(
        repo, "20260103-gone", commit, template=LOCAL_REQUEST, script="scripts/gone.py"
    )
    config = load_config(repo)
    real_run = core._run
    commands: list[list[str]] = []

    def counting_run(
        args: list[str], **kwargs: Any
    ) -> subprocess.CompletedProcess[Any]:
        commands.append(args[:3])
        return real_run(args, **kwargs)

    monkeypatch.setattr(core, "_run", counting_run)

    rows = core.list_requests(repo, config)

    assert commands == [
        ["git", "cat-file", "--batch-check"],
        ["git", "cat-file", "--batch"],
    ]
    assert {row["id"]: row["status"] for row in rows} == {
        "20260101-exec": "requested",
        "20260102-plain": "invalid",
        "20260103-gone": "invalid",
    }
    titles = {row["id"]: row["title"] for row in rows}
    assert "must be executable at commit" in titles["20260102-plain"]
    assert "does not exist at commit" in titles["20260103-gone"]


def test_limited_list_only_validates_requests_that_can_be_displayed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    requests = repo / "expctl" / "requests"
    for experiment_id in ("20260102-middle", "20260103-new"):
        (requests / f"{experiment_id}.toml").write_text(
            EXAMPLE_REQUEST.replace(EXAMPLE_ID, experiment_id), encoding="utf-8"
        )
    real_load_request = core.load_request
    loaded: list[str] = []

    def tracked_load_request(
        loaded_repo: Path,
        loaded_config: Config,
        experiment_id: str,
        **kwargs: Any,
    ) -> tuple[dict[str, Any], Path]:
        loaded.append(experiment_id)
        return real_load_request(loaded_repo, loaded_config, experiment_id, **kwargs)

    monkeypatch.setattr(core, "load_request", tracked_load_request)
    monkeypatch.setattr(core, "_validate_request_git", lambda *args, **kwargs: None)

    rows = core.list_requests(repo, config, sort_order="newest", limit=1)

    assert [row["id"] for row in rows] == ["20260103-new"]
    assert loaded == ["20260103-new"]


def test_status_filtered_limit_scans_in_order_until_enough_rows_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    requests = repo / "expctl" / "requests"
    for experiment_id in ("20260102-match", "20260103-third", "20260104-new"):
        (requests / f"{experiment_id}.toml").write_text(
            EXAMPLE_REQUEST.replace(EXAMPLE_ID, experiment_id), encoding="utf-8"
        )
    receipt_dir = repo / "expctl" / "results" / "20260102-match"
    receipt_dir.mkdir(parents=True)
    (receipt_dir / "receipt.json").write_text(
        json.dumps({"status": "collected"}), encoding="utf-8"
    )
    real_load_request = core.load_request
    loaded: list[str] = []

    def tracked_load_request(
        loaded_repo: Path,
        loaded_config: Config,
        experiment_id: str,
        **kwargs: Any,
    ) -> tuple[dict[str, Any], Path]:
        loaded.append(experiment_id)
        return real_load_request(loaded_repo, loaded_config, experiment_id, **kwargs)

    monkeypatch.setattr(core, "load_request", tracked_load_request)
    monkeypatch.setattr(core, "_validate_request_git", lambda *args, **kwargs: None)
    monkeypatch.setattr(core, "LIST_STATUS_SCAN_BATCH_SIZE", 1)

    rows = core.list_requests(
        repo,
        config,
        statuses={"collected"},
        sort_order="newest",
        limit=1,
    )

    assert [row["id"] for row in rows] == ["20260102-match"]
    assert loaded == ["20260104-new", "20260103-third", "20260102-match"]


def test_list_orders_same_day_requests_by_git_creation_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _pinned_repo(tmp_path)
    config = load_config(repo)
    requests = repo / "expctl" / "requests"

    def committed(experiment_id: str, committer_date: str) -> None:
        (requests / f"{experiment_id}.toml").write_text(
            EXAMPLE_REQUEST.replace(EXAMPLE_ID, experiment_id), encoding="utf-8"
        )
        _git(repo, "add", "-A")
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=expctl tests",
                "-c",
                "user.email=expctl@example.invalid",
                "commit",
                "-q",
                "-m",
                experiment_id,
            ],
            cwd=repo,
            check=True,
            text=True,
            capture_output=True,
            env={**os.environ, "GIT_COMMITTER_DATE": committer_date},
        )

    # Reverse-alphabetical within the day would put banana before apple, and
    # elder's late commit must not outrank its earlier ID date.
    committed("20260107-banana", "1700000100 +0000")
    committed("20260107-apple", "1700000200 +0000")
    committed("20260106-elder", "1700000300 +0000")
    (requests / "20260107-canary.toml").write_text(
        EXAMPLE_REQUEST.replace(EXAMPLE_ID, "20260107-canary"), encoding="utf-8"
    )
    monkeypatch.setattr(core, "_validate_request_git", lambda *args, **kwargs: None)

    newest = [
        row["id"] for row in core.list_requests(repo, config, sort_order="newest")
    ]

    assert newest == [
        "20260107-canary",
        "20260107-apple",
        "20260107-banana",
        "20260106-elder",
    ]
    oldest = [
        row["id"] for row in core.list_requests(repo, config, sort_order="oldest")
    ]
    assert oldest == list(reversed(newest))


def test_doctor_reports_repository_and_cluster_readiness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    template = repo / "expctl" / "templates" / "request.toml"
    template.parent.mkdir()
    template.write_text(core.STARTER_TEMPLATE, encoding="utf-8")
    (repo / "expctl" / "results").mkdir()
    monkeypatch.setattr(core.shutil, "which", lambda command: f"/bin/{command}")
    monkeypatch.setattr(core, "fcntl", object())
    monkeypatch.setattr(core, "_process_start_token", lambda pid: "42")
    monkeypatch.setattr(core, "GPU_LOCK_DIR", tmp_path / "gpu-locks")
    monkeypatch.setenv("SLURMD_NODENAME", "gpu07")
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0,1")

    result = core.doctor_repo(repo)

    assert result["repository_ready"] is True
    assert result["cluster_ready"] is True
    assert all(check["ok"] for check in result["checks"])
    details = {check["name"]: check["detail"] for check in result["checks"]}
    assert details["Execution host"] == "inside a SLURM allocation on gpu07"
    assert details["GPUs"] == "0,1 (from CUDA_VISIBLE_DEVICES)"
    rendered = core._render_doctor_result(result)
    assert "EXPCTL DOCTOR" in rendered
    assert "AREA" in rendered and "STATUS" in rendered and "SLURM" in rendered
    assert "Local" in rendered
    assert "READY" in rendered
    assert core._parser().parse_args(["doctor", "--json"]).json is True
    assert core._parser().parse_args(["doctor", "--backend", "local"]).backend == (
        "local"
    )


def test_doctor_json_returns_nonzero_when_cluster_is_not_ready(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    result = {
        "repository": str(tmp_path),
        "repository_ready": True,
        "cluster_ready": False,
        "checks": [
            {
                "name": "sbatch",
                "ok": False,
                "detail": "not found on PATH",
                "scope": "cluster",
                "required": True,
            }
        ],
    }
    monkeypatch.setattr(core, "find_repo_root", lambda: tmp_path)
    monkeypatch.setattr(core, "doctor_repo", lambda repo: result)

    # An author's machine has no SLURM: repository readiness alone is success.
    assert core.main(["doctor", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == result
    assert core.main(["doctor", "--cluster", "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == result
    assert core.main(["doctor", "--backend", "local", "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == result
    rendered = core._render_doctor_result(result)
    assert "informational" in rendered and "--backend local|slurm" in rendered
    assert "INFO" in rendered and "FAIL" not in rendered
    strict = core._render_doctor_result(result, require_cluster=True)
    assert "informational" not in strict and "cluster host" in strict
    assert "FAIL" in strict and "INFO" not in strict


def test_list_cli_keeps_tsv_for_pipes_and_supports_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rows = [{"id": EXAMPLE_ID, "status": "requested", "title": "中文标题"}]
    config = Config(
        root="expctl",
        required_script_lines=(),
        max_total_nodes=0,
        shared_dirs=(),
        create_missing=(),
        worktree_root="..",
        list_limit=1,
    )
    monkeypatch.setattr(core, "find_repo_root", lambda: tmp_path)
    monkeypatch.setattr(core, "load_config", lambda repo: config)
    monkeypatch.setattr(
        core,
        "list_requests",
        lambda repo, loaded, details=False, **options: core._select_list_rows(
            rows, **options
        ),
    )

    assert core.main(["list"]) == 0
    assert capsys.readouterr().out == f"{EXAMPLE_ID}\trequested\t中文标题\n"

    assert core.main(["list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == rows

    filtered_rows = [
        *rows,
        {"id": "20260102-running", "status": "RUNNING", "title": "active"},
        {"id": "20260103-failed", "status": "FAILED", "title": "failed"},
    ]
    monkeypatch.setattr(
        core,
        "list_requests",
        lambda repo, loaded, details=False, **options: core._select_list_rows(
            filtered_rows, **options
        ),
    )
    assert core.main(["list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [filtered_rows[2]]

    assert core.main(["list", "--json", "--all"]) == 0
    assert json.loads(capsys.readouterr().out) == list(reversed(filtered_rows))

    assert (
        core.main(["list", "--json", "--status", "running,failed", "--limit", "1"]) == 0
    )
    assert json.loads(capsys.readouterr().out) == [filtered_rows[2]]


def test_status_cli_uses_a_human_summary_on_tty_and_honors_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config = Config(
        root="expctl",
        required_script_lines=(),
        max_total_nodes=0,
        shared_dirs=(),
        create_missing=(),
        worktree_root="..",
    )
    payload = {
        "experiment_id": EXAMPLE_ID,
        "job_id": "123",
        "receipt_status": "submitted",
        "in_queue": False,
        "queue_counts": {},
        "queue": [],
        "accounting": {"state": "COMPLETED", "jobs": []},
    }
    monkeypatch.setattr(core, "find_repo_root", lambda: tmp_path)
    monkeypatch.setattr(core, "load_config", lambda repo: config)
    monkeypatch.setattr(core, "status_request", lambda *args: payload)
    monkeypatch.setattr(core.sys.stdout, "isatty", lambda: True)

    assert core.main(["status", EXAMPLE_ID]) == 0
    human = capsys.readouterr().out
    assert "EXPERIMENT STATUS" in human
    assert "FIELD" in human and "VALUE" in human
    assert "Status" in human and "COMPLETED" in human
    assert f"expctl collect {EXAMPLE_ID}" in human

    assert core.main(["status", EXAMPLE_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == payload

    monkeypatch.setattr(core.sys.stdout, "isatty", lambda: False)
    assert core.main(["status", EXAMPLE_ID]) == 0
    assert json.loads(capsys.readouterr().out) == payload


def test_human_result_renderers_include_lifecycle_next_steps() -> None:
    preview = {
        "experiment_id": EXAMPLE_ID,
        "commit": ZERO_COMMIT,
        "worktree": "/worktrees/example",
        "command": ["sbatch", "scripts/sweep.slurm"],
        "declared_max_concurrent_nodes": 4,
        "verified_max_concurrent_nodes": 2,
    }
    submit_text = core._render_submit_result(
        preview,
        dry_run=True,
        worktree_root=Path("/worktrees"),
        skip_node_check=False,
    )
    collect_text = core._render_collect_result(
        {
            "logs": ["one.out"],
            "metrics_file": "expctl/results/example/metrics.json",
            "missing_metrics": [],
            "scheduler": {"state": "COMPLETED"},
        },
        experiment_id=EXAMPLE_ID,
    )
    rerun_text = core._render_rerun_result(
        {
            "experiment_id": f"{EXAMPLE_ID}-r2",
            "rerun_of": EXAMPLE_ID,
            "path": f"expctl/requests/{EXAMPLE_ID}-r2.toml",
            "commit": ZERO_COMMIT,
            "worktree": "myproject-example",
        }
    )

    assert "SUBMISSION PREVIEW" in submit_text
    assert f"expctl submit {EXAMPLE_ID}" in submit_text
    assert "RESULTS COLLECTED" in collect_text
    assert f"expctl report {EXAMPLE_ID}" in collect_text
    assert "RERUN REQUEST CREATED" in rerun_text
    assert f"expctl submit {EXAMPLE_ID}-r2" in rerun_text


def test_list_refreshes_submitted_receipts_without_mutating_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    receipt_dir = repo / "expctl" / "results" / EXAMPLE_ID
    receipt_dir.mkdir(parents=True)
    receipt = receipt_dir / "receipt.json"
    original = {"job_id": "123", "status": "submitted"}
    receipt.write_text(json.dumps(original), encoding="utf-8")
    request = tomllib.loads(EXAMPLE_REQUEST)
    request_path = repo / "expctl" / "requests" / f"{EXAMPLE_ID}.toml"
    monkeypatch.setattr(
        core, "load_request", lambda *args, **kwargs: (request, request_path)
    )
    monkeypatch.setattr(core, "_validate_request_git", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        core,
        "_live_scheduler_statuses",
        lambda *args: ({"123": "RUNNING"}, None),
    )

    assert core.list_requests(repo, config) == [
        {"id": EXAMPLE_ID, "status": "RUNNING", "title": "Example sweep"}
    ]
    assert json.loads(receipt.read_text(encoding="utf-8")) == original


def test_list_long_adds_backend_job_submission_and_host_columns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    requests = repo / "expctl" / "requests"
    (requests / "20260102-local.toml").write_text(
        LOCAL_REQUEST.replace(EXAMPLE_ID, "20260102-local"), encoding="utf-8"
    )
    (requests / "20260103-broken.toml").write_text("version = [", encoding="utf-8")
    receipt_dir = repo / "expctl" / "results" / EXAMPLE_ID
    receipt_dir.mkdir(parents=True)
    (receipt_dir / "receipt.json").write_text(
        json.dumps(
            {
                "backend": "slurm",
                "job_id": "123",
                "status": "submitted",
                "submitted_at": "2026-08-28T00:26:08+00:00",
            }
        ),
        encoding="utf-8",
    )
    config = load_config(repo)
    monkeypatch.setattr(core, "_validate_request_git", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        core, "_live_scheduler_statuses", lambda *args: ({"123": "RUNNING"}, None)
    )

    rows = core.list_requests(repo, config, sort_order="oldest", details=True)

    assert rows[0] == {
        "id": EXAMPLE_ID,
        "status": "RUNNING",
        "title": "Example sweep",
        "backend": "slurm",
        "job_id": "123",
        "submitted_at": "2026-08-28T00:26:08+00:00",
        "host": "",
    }
    assert rows[1]["backend"] == "local" and rows[1]["job_id"] == ""
    assert rows[2]["status"] == "invalid" and rows[2]["backend"] == ""
    first_tsv_row = core._render_list_tsv(rows, details=True).splitlines()[0]
    assert first_tsv_row.split("\t") == [
        EXAMPLE_ID,
        "RUNNING",
        "slurm",
        "123",
        "2026-08-28T00:26:08+00:00",
        "",
        "Example sweep",
    ]
    table = core._render_long_list_table(rows, terminal_width=200, color=False)
    header, _, first, *_ = table.splitlines()
    assert header.split() == [
        "EXPERIMENT",
        "ID",
        "STATUS",
        "BACKEND",
        "JOB",
        "ID",
        "SUBMITTED",
        "TITLE",
    ]
    assert core._local_timestamp("2026-08-28T00:26:08+00:00") in first
    assert first.endswith("Example sweep")
    # Without --long the rows keep their three keys.
    assert set(core.list_requests(repo, config)[0]) == {"id", "status", "title"}


def test_live_list_status_summarizes_queue_and_accounting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(core.shutil, "which", lambda command: f"/bin/{command}")
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[0] == "squeue":
            assert args[args.index("-j") + 1] == "123,456"
            return subprocess.CompletedProcess(
                args,
                0,
                "123_1|RUNNING|None\n123_2|PENDING|Resources\n",
                "",
            )
        assert args[0] == "sacct"
        assert args[args.index("-j") + 1] == "456"
        return subprocess.CompletedProcess(
            args,
            0,
            "456|FAILED|1:0\n456.batch|FAILED|1:0\n",
            "",
        )

    monkeypatch.setattr(core, "_run", fake_run)

    statuses, warning = core._live_scheduler_statuses(tmp_path, ["123", "456"])

    assert statuses == {"123": "MIXED", "456": "FAILED"}
    assert warning is None
    assert [call[0] for call in calls] == ["squeue", "sacct"]


def test_live_list_status_falls_back_when_slurm_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(core.shutil, "which", lambda command: None)
    monkeypatch.setattr(
        core,
        "_queue_statuses",
        lambda *args: pytest.fail("squeue should not be called when it is unavailable"),
    )

    statuses, warning = core._live_scheduler_statuses(tmp_path, ["123", "456"])
    assert statuses == {}
    assert warning == "squeue not found; showing stored receipt states"
    assert core._slurm_state_name("CANCELLED by 456") == "CANCELLED"

    monkeypatch.setattr(core.shutil, "which", lambda command: f"/bin/{command}")
    monkeypatch.setattr(
        core,
        "_queue_statuses",
        lambda *args: (_ for _ in ()).throw(ExpctlError("controller unavailable")),
    )
    statuses, warning = core._live_scheduler_statuses(tmp_path, ["123", "456"])
    assert statuses == {}
    assert warning == "controller unavailable; showing stored receipt states"

    monkeypatch.setattr(core, "_queue_statuses", lambda *args: [])
    monkeypatch.setattr(core, "_scheduler_status_rows", lambda *args: [])
    statuses, warning = core._live_scheduler_statuses(tmp_path, ["123", "456"])
    assert statuses == {}
    assert warning == (
        "SLURM returned no state for 2 submitted job(s); showing stored receipt states"
    )


def test_list_warns_once_when_live_status_is_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    receipt_dir = repo / "expctl" / "results" / EXAMPLE_ID
    receipt_dir.mkdir(parents=True)
    (receipt_dir / "receipt.json").write_text(
        json.dumps({"job_id": "123", "status": "submitted"}), encoding="utf-8"
    )
    request = tomllib.loads(EXAMPLE_REQUEST)
    request_path = repo / "expctl" / "requests" / f"{EXAMPLE_ID}.toml"
    monkeypatch.setattr(
        core, "load_request", lambda *args, **kwargs: (request, request_path)
    )
    monkeypatch.setattr(core, "_validate_request_git", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        core,
        "_live_scheduler_statuses",
        lambda *args: ({}, "squeue not found; showing stored receipt states"),
    )
    monkeypatch.setattr(core, "find_repo_root", lambda: repo)
    monkeypatch.setattr(core, "load_config", lambda loaded: config)

    assert core.main(["list", "--json"]) == 0
    captured = capsys.readouterr()

    assert json.loads(captured.out)[0]["status"] == "submitted"
    assert captured.err == (
        "warning: squeue not found; showing stored receipt states\n"
    )


def test_invalid_id_is_rejected(tmp_path: Path) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)

    with pytest.raises(ExpctlError, match="experiment ID"):
        load_request(repo, config, "../unsafe")


def test_status_before_submission_is_a_clear_error(tmp_path: Path) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)

    with pytest.raises(ExpctlError, match="not submitted yet"):
        status_request(repo, config, EXAMPLE_ID)


def test_status_falls_back_to_sacct_and_watch_stops_at_terminal_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    _fake_receipt(repo, EXAMPLE_ID)
    monkeypatch.setattr(
        core,
        "_queue_status",
        lambda *args: (_ for _ in ()).throw(ExpctlError("controller unavailable")),
    )
    monkeypatch.setattr(
        core,
        "_scheduler_status",
        lambda *args: {
            "state": "COMPLETED",
            "jobs": [{"job_id": "123", "state": "COMPLETED", "exit_code": "0:0"}],
        },
    )

    result = status_request(repo, config, EXAMPLE_ID)

    assert result["source"] == "sacct"
    assert result["accounting"]["state"] == "COMPLETED"
    assert "used sacct" in result["detail"]
    assert core._status_is_terminal(result) is True

    running = {
        **result,
        "accounting": {"state": "RUNNING", "jobs": []},
        "detail": None,
    }
    responses = iter([running, result])
    monkeypatch.setattr(core, "find_repo_root", lambda: repo)
    monkeypatch.setattr(core, "load_config", lambda found: config)
    monkeypatch.setattr(core, "status_request", lambda *args: next(responses))
    sleeps: list[float] = []
    monkeypatch.setattr(core.time, "sleep", sleeps.append)
    monkeypatch.setattr(core.sys.stdout, "isatty", lambda: False)

    assert core.main(["status", EXAMPLE_ID, "--watch", "0.25"]) == 0
    snapshots = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [snapshot["accounting"]["state"] for snapshot in snapshots] == [
        "RUNNING",
        "COMPLETED",
    ]
    assert sleeps == [0.25]


def test_cancel_records_an_audited_request_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    receipt_path = _fake_receipt(repo, EXAMPLE_ID)
    calls: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(core, "_run", fake_run)
    monkeypatch.setattr(core.getpass, "getuser", lambda: "runner")
    monkeypatch.setattr(
        core,
        "_result_collection_guard",
        lambda *args: core.contextlib.nullcontext(),
    )

    preview = core.cancel_request(
        repo, config, EXAMPLE_ID, reason="no longer needed", dry_run=True
    )
    assert preview["command"] == ["scancel", "123"]
    assert calls == []

    result = core.cancel_request(repo, config, EXAMPLE_ID, reason="no longer needed")
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))

    assert calls == [["scancel", "123"]]
    assert result["receipt_status"] == "cancel_requested"
    assert receipt["status"] == "cancel_requested"
    assert receipt["cancellation"]["requested_by"] == "runner"
    assert receipt["cancellation"]["reason"] == "no longer needed"
    with pytest.raises(ExpctlError, match="already requested"):
        core.cancel_request(repo, config, EXAMPLE_ID)


def test_local_status_and_cancel_use_the_recorded_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path, LOCAL_REQUEST)
    config = load_config(repo)
    receipt_dir = repo / "expctl" / "results" / EXAMPLE_ID
    receipt_dir.mkdir(parents=True)
    receipt_path = receipt_dir / "receipt.json"
    receipt_path.write_text(
        json.dumps(
            {
                "backend": "local",
                "experiment_id": EXAMPLE_ID,
                "job_id": "local-abc123",
                "pid": 4321,
                "process_start_token": "99",
                "hostname": core.socket.gethostname(),
                "status": "submitted",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(core, "_local_process_running", lambda *args: True)

    running = status_request(repo, config, EXAMPLE_ID)

    assert running["backend"] == "local"
    assert running["pid"] == 4321
    assert core._status_state(running) == "RUNNING"
    assert core._status_is_terminal(running) is False

    monkeypatch.setattr(
        core,
        "_local_accounting",
        lambda *args: ({"state": "RUNNING", "jobs": []}, True),
    )
    monkeypatch.setattr(core, "_process_start_token", lambda pid: "99")
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(
        core.os,
        "killpg",
        lambda pid, sig: signals.append((pid, sig)),
        raising=False,
    )
    monkeypatch.setattr(
        core, "_result_collection_guard", lambda *args: core.contextlib.nullcontext()
    )

    preview = core.cancel_request(repo, config, EXAMPLE_ID, dry_run=True)
    assert preview["command"] == ["kill", "-TERM", "--", "-4321"]
    result = core.cancel_request(repo, config, EXAMPLE_ID, reason="superseded")

    assert signals == [(4321, core.signal.SIGTERM)]
    assert result["backend"] == "local"
    assert result["pid"] == 4321
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["status"] == "cancel_requested"


def test_local_operations_do_not_interpret_a_pid_from_another_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path, LOCAL_REQUEST)
    config = load_config(repo)
    receipt_dir = repo / "expctl" / "results" / EXAMPLE_ID
    receipt_dir.mkdir(parents=True)
    (receipt_dir / "receipt.json").write_text(
        json.dumps(
            {
                "backend": "local",
                "experiment_id": EXAMPLE_ID,
                "job_id": "local-remote",
                "pid": 4321,
                "process_start_token": "99",
                "hostname": "another-compute-node",
                "status": "submitted",
            }
        ),
        encoding="utf-8",
    )

    status = status_request(repo, config, EXAMPLE_ID)

    assert core._status_state(status) == "UNKNOWN"
    assert "another-compute-node" in status["detail"]
    # `status --watch` must not poll forever for a job this host cannot see.
    assert core._status_is_terminal(status) is True
    monkeypatch.setattr(
        core, "_result_collection_guard", lambda *args: core.contextlib.nullcontext()
    )
    with pytest.raises(ExpctlError, match="another-compute-node"):
        core.cancel_request(repo, config, EXAMPLE_ID)


def test_local_completion_status_maps_exit_codes_to_terminal_states(
    tmp_path: Path,
) -> None:
    status_path = tmp_path / "local-status.json"
    receipt = {"job_id": "local-abc", "pid": 123}
    status_path.write_text(
        json.dumps(
            {
                "returncode": 7,
                "started_at": "2026-08-29T00:00:00+00:00",
                "finished_at": "2026-08-29T00:00:01+00:00",
            }
        ),
        encoding="utf-8",
    )

    accounting, running = core._local_accounting(receipt, status_path)

    assert running is False
    assert accounting["state"] == "FAILED"
    assert accounting["jobs"][0]["exit_code"] == "7:0"


def _stub_submit_preflight(
    monkeypatch: pytest.MonkeyPatch, repo: Path, request: dict[str, object]
) -> None:
    request_file = repo / "expctl" / "requests" / f"{EXAMPLE_ID}.toml"
    monkeypatch.setattr(
        core, "load_request", lambda *args, **kwargs: (request, request_file)
    )
    monkeypatch.setattr(
        core,
        "_git_text",
        lambda *args: "#!/bin/bash\n#SBATCH --nodes=1\n",
    )
    monkeypatch.setattr(core, "_ensure_worktree", lambda *args, **kwargs: None)
    monkeypatch.setattr(core, "_check_worktree_clean", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        core, "_worktree_submission_guard", lambda *args: core.contextlib.nullcontext()
    )
    monkeypatch.setattr(
        core, "_ensure_runtime_links", lambda *args, **kwargs: {"logs": "linked"}
    )
    monkeypatch.setattr(core, "_check_requirements", lambda *args, **kwargs: None)


def test_submit_writes_confirmed_receipt_and_refuses_a_second_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    request = tomllib.loads(EXAMPLE_REQUEST)
    _stub_submit_preflight(monkeypatch, repo, request)
    monkeypatch.setattr(
        core,
        "_run",
        lambda *args, **kwargs: subprocess.CompletedProcess([], 0, "123;cluster\n", ""),
    )
    worktree_root = tmp_path.parent / f"{tmp_path.name}-worktrees"

    receipt = submit_request(
        repo,
        config,
        EXAMPLE_ID,
        dry_run=False,
        skip_node_check=True,
        worktree_root=worktree_root,
    )

    assert receipt["status"] == "submitted"
    assert receipt["job_id"] == "123"
    assert receipt["verified_max_concurrent_nodes"] == 1
    with pytest.raises(ExpctlError, match="receipt already exists"):
        submit_request(
            repo,
            config,
            EXAMPLE_ID,
            dry_run=False,
            skip_node_check=True,
            worktree_root=worktree_root,
        )


def test_local_submit_records_process_identity_without_calling_slurm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path, LOCAL_REQUEST)
    config = load_config(repo)
    request = tomllib.loads(LOCAL_REQUEST)
    _stub_submit_preflight(monkeypatch, repo, request)
    started: dict[str, object] = {}

    def fake_start(
        loaded_repo: Path,
        loaded_config: Config,
        experiment_id: str,
        loaded_request: dict[str, object],
        worktree: Path,
        *,
        job_id: str,
        gpus: list[str] | None,
        gpu_locks: tuple[int, ...],
    ) -> dict[str, object]:
        started.update(
            {
                "repo": loaded_repo,
                "config": loaded_config,
                "experiment_id": experiment_id,
                "request": loaded_request,
                "worktree": worktree,
                "job_id": job_id,
                "gpus": gpus,
            }
        )
        return {
            "job_id": job_id,
            "pid": 4321,
            "process_start_token": "99",
            "local_status_file": "expctl/results/example/local-status.json",
            "log": f"logs/local-{job_id}.out",
        }

    monkeypatch.setattr(core, "_start_local_process", fake_start)
    monkeypatch.setattr(
        core,
        "_run",
        lambda *args, **kwargs: pytest.fail("local submission called SLURM"),
    )
    worktree_root = tmp_path.parent / f"{tmp_path.name}-local-worktrees"

    receipt = submit_request(
        repo,
        config,
        EXAMPLE_ID,
        dry_run=False,
        skip_node_check=False,
        worktree_root=worktree_root,
    )

    assert receipt["backend"] == "local"
    assert receipt["status"] == "submitted"
    assert receipt["job_id"].startswith("local-")
    assert receipt["pid"] == 4321
    assert receipt["command"] == [
        "./scripts/run-local.py",
        *request["local"]["args"],
    ]
    assert started["job_id"] == receipt["job_id"]
    # This host's pool is empty, so the job is told it has no GPUs.
    assert started["gpus"] == receipt["gpus"] == []


def test_preflight_failure_removes_pending_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    request = tomllib.loads(EXAMPLE_REQUEST)
    _stub_submit_preflight(monkeypatch, repo, request)
    monkeypatch.setattr(
        core,
        "_ensure_worktree",
        lambda *args, **kwargs: (_ for _ in ()).throw(ExpctlError("dirty")),
    )

    with pytest.raises(ExpctlError, match="dirty"):
        submit_request(
            repo,
            config,
            EXAMPLE_ID,
            dry_run=False,
            skip_node_check=True,
            worktree_root=tmp_path.parent / f"{tmp_path.name}-worktrees",
        )

    assert not (repo / "expctl" / "results" / EXAMPLE_ID / "receipt.json").exists()


def test_sbatch_failure_preserves_an_unknown_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    request = tomllib.loads(EXAMPLE_REQUEST)
    _stub_submit_preflight(monkeypatch, repo, request)
    monkeypatch.setattr(
        core,
        "_run",
        lambda *args, **kwargs: (_ for _ in ()).throw(ExpctlError("connection lost")),
    )

    with pytest.raises(ExpctlError, match="outcome is unknown"):
        submit_request(
            repo,
            config,
            EXAMPLE_ID,
            dry_run=False,
            skip_node_check=True,
            worktree_root=tmp_path.parent / f"{tmp_path.name}-worktrees",
        )

    receipt = json.loads(
        (repo / "expctl" / "results" / EXAMPLE_ID / "receipt.json").read_text(
            encoding="utf-8"
        )
    )
    assert receipt["status"] == "submission_unknown"
    assert "connection lost" in receipt["submission_error"]
    status = status_request(repo, config, EXAMPLE_ID)
    assert status["job_id"] is None
    assert status["receipt_status"] == "submission_unknown"
    with pytest.raises(ExpctlError, match="no confirmed job ID"):
        rerun_request(repo, config, EXAMPLE_ID, check_git=False)


def _fake_receipt(repo: Path, experiment_id: str) -> Path:
    directory = repo / "expctl" / "results" / experiment_id
    directory.mkdir(parents=True)
    receipt = directory / "receipt.json"
    receipt.write_text(
        json.dumps(
            {
                "job_id": "123",
                "status": "submitted",
                "submitted_at": "2026-08-28T00:26:08+00:00",
                "submitted_by": "peng",
            }
        ),
        encoding="utf-8",
    )
    return receipt


def test_status_wraps_a_corrupt_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    receipt = _fake_receipt(repo, EXAMPLE_ID)
    receipt.write_text("{not json", encoding="utf-8")

    with pytest.raises(ExpctlError, match="unreadable submission receipt"):
        status_request(repo, config, EXAMPLE_ID)


def test_list_titles_unreadable_receipts_briefly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    receipt = _fake_receipt(repo, EXAMPLE_ID)
    receipt.write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(core, "_validate_request_git", lambda *args, **kwargs: None)

    assert core.list_requests(repo, config) == [
        {
            "id": EXAMPLE_ID,
            "status": "invalid",
            "title": "unreadable receipt: not valid JSON",
        }
    ]


@pytest.mark.skipif(
    os.name != "posix" or getattr(os, "geteuid", lambda: 0)() == 0,
    reason="needs POSIX file modes enforced against a non-root user",
)
def test_list_titles_permission_denied_receipts_briefly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    receipt = _fake_receipt(repo, EXAMPLE_ID)
    receipt.chmod(0)
    monkeypatch.setattr(core, "_validate_request_git", lambda *args, **kwargs: None)

    try:
        rows = core.list_requests(repo, config)
    finally:
        receipt.chmod(0o644)
    assert rows == [
        {
            "id": EXAMPLE_ID,
            "status": "invalid",
            "title": "unreadable receipt: permission denied",
        }
    ]


@pytest.mark.skipif(os.name != "posix", reason="needs POSIX file modes")
def test_atomic_writes_follow_the_umask_instead_of_mkstemp(tmp_path: Path) -> None:
    previous = os.umask(0o022)
    try:
        receipt = tmp_path / "receipt.json"
        receipt.write_text("{}", encoding="utf-8")
        receipt.chmod(0o600)
        core._atomic_write_json(receipt, {"status": "collected"})
        assert stat.S_IMODE(receipt.stat().st_mode) == 0o644

        os.umask(0o077)
        private = tmp_path / "private.json"
        core._atomic_write_json(private, {"status": "collected"})
        assert stat.S_IMODE(private.stat().st_mode) == 0o600
    finally:
        os.umask(previous)


@pytest.mark.skipif(os.name != "posix", reason="needs POSIX file modes")
def test_local_runner_status_file_follows_the_umask(tmp_path: Path) -> None:
    status_path = tmp_path / "local-status.json"
    previous = os.umask(0o022)
    try:
        subprocess.run(
            [sys.executable, "-c", core._LOCAL_RUNNER_CODE, str(status_path), "true"],
            check=False,
        )
    finally:
        os.umask(previous)

    assert stat.S_IMODE(status_path.stat().st_mode) == 0o644
    assert json.loads(status_path.read_text(encoding="utf-8"))["returncode"] == 0


def _collectable_receipt(repo: Path, worktree: Path) -> Path:
    request = repo / "expctl" / "requests" / f"{EXAMPLE_ID}.toml"
    directory = repo / "expctl" / "results" / EXAMPLE_ID
    directory.mkdir(parents=True)
    receipt = directory / "receipt.json"
    receipt.write_text(
        json.dumps(
            {
                "job_id": "123",
                "status": "submitted",
                "request_sha256": core._request_hash(request),
                "worktree": str(worktree),
            }
        ),
        encoding="utf-8",
    )
    return receipt


def _collect_worktree(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path.parent / f"{tmp_path.name}-worktrees"
    return root, root / "myproject-example"


def _disable_collection_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        core,
        "_result_collection_guard",
        lambda *args: core.contextlib.nullcontext(),
    )


def test_logs_tail_reads_the_verified_submission_worktree(tmp_path: Path) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    worktree_root, worktree = _collect_worktree(tmp_path)
    log_dir = worktree / "logs"
    log_dir.mkdir(parents=True)
    (log_dir / "example-123_0.out").write_text(
        "first\nsecond\nthird\n", encoding="utf-8"
    )
    _collectable_receipt(repo, worktree)

    result = core.logs_request(
        repo,
        config,
        EXAMPLE_ID,
        tail=2,
        worktree_root=worktree_root,
    )

    assert result["pattern"] == "logs/example-123_*.out"
    assert result["logs"] == [
        {
            "path": "logs/example-123_0.out",
            "content": "second\nthird\n",
        }
    ]
    assert core._render_logs(result) == "second\nthird\n"

    collected_dir = repo / "expctl" / "results" / EXAMPLE_ID / "logs"
    collected_dir.mkdir()
    (collected_dir / "saved.out").write_text("saved\n", encoding="utf-8")
    receipt_path = repo / "expctl" / "results" / EXAMPLE_ID / "receipt.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt["status"] = "collected"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")

    collected = core.logs_request(repo, config, EXAMPLE_ID, tail=10)
    assert collected["collected"] is True
    assert collected["logs"] == [{"path": "saved.out", "content": "saved\n"}]


def test_parser_exposes_cancel_logs_clean_and_status_watch() -> None:
    parser = core._parser()

    cancel = parser.parse_args(
        ["cancel", EXAMPLE_ID, "--reason", "obsolete", "--dry-run"]
    )
    logs = parser.parse_args(["logs", EXAMPLE_ID, "--tail", "25", "--follow"])
    clean = parser.parse_args(["clean", EXAMPLE_ID, "--dry-run"])
    status = parser.parse_args(["status", EXAMPLE_ID, "--watch"])

    assert cancel.reason == "obsolete" and cancel.dry_run is True
    assert logs.tail == 25 and logs.follow is True
    assert clean.dry_run is True
    assert status.watch == 5.0


def test_log_cursor_never_skips_appends_and_detects_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "job.out"
    initial = b"first\nsecond\n"
    path.write_bytes(initial)

    content, cursor, reset = core._read_log_update(path, None, tail=1)
    assert content == "second\n"
    assert reset is True
    assert cursor[2] == len(initial)

    real_fstat = core.os.fstat
    appended = False

    def fstat_then_append(file_descriptor: int) -> object:
        nonlocal appended
        stat = real_fstat(file_descriptor)
        if not appended:
            with path.open("ab") as handle:
                handle.write(b"third\n")
            appended = True
        return stat

    monkeypatch.setattr(core.os, "fstat", fstat_then_append)
    content, unchanged_cursor, reset = core._read_log_update(path, cursor, tail=1)
    assert content == ""
    assert unchanged_cursor == cursor
    assert reset is False
    assert cursor[2] < path.stat().st_size

    monkeypatch.setattr(core.os, "fstat", real_fstat)
    content, cursor, reset = core._read_log_update(path, cursor, tail=1)
    assert content == "third\n"
    assert reset is False
    assert cursor[2] == path.stat().st_size

    path.write_bytes(b"new\n")
    content, cursor, reset = core._read_log_update(path, cursor, tail=1)
    assert content == "new\n"
    assert reset is True
    assert cursor[2] == path.stat().st_size


def test_follow_logs_stops_when_a_terminal_job_produced_no_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    worktree_root, worktree = _collect_worktree(tmp_path)
    worktree.mkdir(parents=True)
    _collectable_receipt(repo, worktree)
    monkeypatch.setattr(
        core,
        "status_request",
        lambda *args: {
            "experiment_id": EXAMPLE_ID,
            "job_id": "123",
            "receipt_status": "submitted",
            "in_queue": False,
            "accounting": {"state": "FAILED", "jobs": []},
        },
    )

    with pytest.raises(ExpctlError, match="reached FAILED"):
        core._follow_logs(
            repo,
            config,
            EXAMPLE_ID,
            tail=100,
            worktree_root=worktree_root,
            poll_interval=0.01,
        )


def test_clean_only_removes_a_collected_verified_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "tracked.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "tracked.py")
    _git(
        repo,
        "-c",
        "user.name=expctl tests",
        "-c",
        "user.email=expctl@example.invalid",
        "commit",
        "-q",
        "-m",
        "initial",
    )
    commit = _git(repo, "rev-parse", "HEAD")
    request_text = EXAMPLE_REQUEST.replace(ZERO_COMMIT, commit)
    _example_repo(repo, request_text)
    config = load_config(repo)
    worktree_root = tmp_path / "worktrees"
    worktree = worktree_root / "myproject-example"
    _ensure_worktree(repo, worktree, commit)
    receipt_path = _collectable_receipt(repo, worktree)
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    monkeypatch.setattr(
        core,
        "_result_collection_guard",
        lambda *args: core.contextlib.nullcontext(),
    )

    with pytest.raises(ExpctlError, match="before results are collected"):
        core.clean_request(repo, config, EXAMPLE_ID, worktree_root=worktree_root)

    receipt["status"] = "collected"
    receipt_path.write_text(json.dumps(receipt), encoding="utf-8")
    monkeypatch.setattr(
        core,
        "_worktree_submission_guard",
        lambda *args: core.contextlib.nullcontext(),
    )
    other_receipt = repo / "expctl" / "results" / "20260102-rerun" / "receipt.json"
    other_receipt.parent.mkdir()
    other_receipt.write_text(
        json.dumps({"status": "submitted", "worktree": str(worktree)}),
        encoding="utf-8",
    )
    with pytest.raises(ExpctlError, match="still claimed"):
        core.clean_request(
            repo,
            config,
            EXAMPLE_ID,
            dry_run=True,
            worktree_root=worktree_root,
        )
    other_receipt.unlink()

    preview = core.clean_request(
        repo,
        config,
        EXAMPLE_ID,
        dry_run=True,
        worktree_root=worktree_root,
    )
    assert preview["worktree_exists"] is True
    assert preview["removed"] is False
    assert worktree.is_dir()

    before = receipt_path.read_bytes()
    result = core.clean_request(repo, config, EXAMPLE_ID, worktree_root=worktree_root)

    assert result["removed"] is True
    assert not worktree.exists()
    # Nothing to commit, as the receipt has been pushed already.
    assert receipt_path.read_bytes() == before
    assert (
        core.clean_request(repo, config, EXAMPLE_ID, worktree_root=worktree_root)[
            "removed"
        ]
        is False
    )


def test_clean_keeps_a_worktree_with_files_that_are_nowhere_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.name", "expctl tests")
    _git(repo, "config", "user.email", "expctl@example.invalid")
    (repo / "train.py").write_text("value = 1\n", encoding="utf-8")
    (repo / ".gitignore").write_text("__pycache__/\nruns/\n", encoding="utf-8")
    commit = _commit_all(repo, "initial")
    # The logs are not in a shared directory, and the checkout has no `runs`.
    text = EXAMPLE_REQUEST.replace(ZERO_COMMIT, commit)
    _example_repo(repo, text.replace("logs/example-", "out/example-"))
    config = load_config(repo)
    worktree = tmp_path / "myproject-example"
    _ensure_worktree(repo, worktree, commit)
    receipt_path = _collectable_receipt(repo, worktree)
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    receipt_path.write_text(json.dumps({**receipt, "status": "collected"}))
    for guard in ("_result_collection_guard", "_worktree_submission_guard"):
        monkeypatch.setattr(core, guard, lambda *args: core.contextlib.nullcontext())
    for name in ("out/example-123.out", "__pycache__/train.pyc", "runs/模型.pt"):
        (worktree / name).parent.mkdir()
        (worktree / name).write_text(f"{name}\n", encoding="utf-8")
    log = receipt_path.parent / "logs" / "example-123.out"
    log.parent.mkdir()
    log.write_text("not all of it", encoding="utf-8")

    def refused() -> str:
        with pytest.raises(ExpctlError, match="files that are nowhere else") as error:
            core.clean_request(repo, config, EXAMPLE_ID)
        return str(error.value).rpartition(": ")[2]

    assert refused() == "out/example-123.out, runs/模型.pt"
    shutil.copy(worktree / "out" / "example-123.out", log)
    assert refused() == "runs/模型.pt"
    (worktree / "runs" / "模型.pt").unlink()
    (worktree / "train.py").write_text("value = 2\n", encoding="utf-8")
    assert refused() == "train.py"
    _git(worktree, "checkout", "-q", "train.py")

    assert core.clean_request(repo, config, EXAMPLE_ID)["removed"] is True
    assert not worktree.exists()


def test_an_active_job_blocks_reuse_of_its_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    worktree = tmp_path.parent / f"{tmp_path.name}-worktree"
    receipt = _collectable_receipt(repo, worktree)
    payload = json.loads(receipt.read_text(encoding="utf-8"))
    payload["experiment_id"] = EXAMPLE_ID
    receipt.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setattr(
        core,
        "_queue_status",
        lambda *args: [{"job": "123", "state": "RUNNING", "reason": "None"}],
    )

    with pytest.raises(ExpctlError, match="still used"):
        core._check_worktree_available(repo, config, worktree, "20260102-another")


def test_unreadable_receipts_conservatively_block_worktree_operations(
    tmp_path: Path,
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    worktree = tmp_path.parent / f"{tmp_path.name}-worktree"
    corrupt = repo / "expctl" / "results" / "20260102-corrupt" / "receipt.json"
    corrupt.parent.mkdir(parents=True)
    corrupt.write_text("{not json", encoding="utf-8")

    with pytest.raises(ExpctlError, match="receipt is unreadable"):
        core._check_worktree_available(repo, config, worktree, "20260103-another")
    with pytest.raises(ExpctlError, match="receipt is unreadable"):
        core._other_uncollected_worktree_claims(repo, config, worktree, EXAMPLE_ID)

    corrupt.write_text(
        json.dumps({"status": "submitted", "job_id": "999"}), encoding="utf-8"
    )
    with pytest.raises(ExpctlError, match="no valid absolute worktree"):
        core._check_worktree_available(repo, config, worktree, "20260103-another")
    with pytest.raises(ExpctlError, match="no valid absolute worktree"):
        core._other_uncollected_worktree_claims(repo, config, worktree, EXAMPLE_ID)


def test_collect_refuses_a_job_that_is_still_queued(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    worktree_root, worktree = _collect_worktree(tmp_path)
    worktree.mkdir(parents=True)
    _collectable_receipt(repo, worktree)
    _disable_collection_lock(monkeypatch)
    monkeypatch.setattr(
        core,
        "_queue_status",
        lambda *args: [{"job": "123", "state": "RUNNING", "reason": "None"}],
    )

    with pytest.raises(core.ExpctlNotReady, match="still in the queue"):
        core.collect_request(repo, config, EXAMPLE_ID, worktree_root=worktree_root)


def _submitted_receipt(
    repo: Path, experiment_id: str, *, worktree: Path, job_id: str | None
) -> Path:
    request = repo / "expctl" / "requests" / f"{experiment_id}.toml"
    directory = repo / "expctl" / "results" / experiment_id
    directory.mkdir(parents=True)
    receipt = directory / "receipt.json"
    payload: dict[str, Any] = {
        "status": "submitted" if job_id else "submission_unknown",
        "request_sha256": core._request_hash(request),
        "worktree": str(worktree),
    }
    if job_id:
        payload["job_id"] = job_id
    receipt.write_text(json.dumps(payload), encoding="utf-8")
    return receipt


def test_collect_all_collects_finished_jobs_and_reports_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    worktree_root, worktree = _collect_worktree(tmp_path)
    logs = worktree / "logs"
    logs.mkdir(parents=True)
    (logs / "example-123_0.out").write_text("gen_ppl: 1\n", encoding="utf-8")
    finished = _collectable_receipt(repo, worktree)
    _write_pinned_request(repo, "20251231-done", ZERO_COMMIT)
    _collected_receipt(repo, "20251231-done")
    _write_pinned_request(repo, "20260102-running", ZERO_COMMIT)
    running = _submitted_receipt(
        repo, "20260102-running", worktree=worktree, job_id="124"
    )
    _write_pinned_request(repo, "20260103-broken", ZERO_COMMIT)
    _submitted_receipt(repo, "20260103-broken", worktree=worktree, job_id=None)
    _write_pinned_request(repo, "20260104-requested", ZERO_COMMIT)
    _disable_collection_lock(monkeypatch)
    monkeypatch.setattr(
        core,
        "_queue_status",
        lambda _repo, job_id: (
            [{"job": job_id, "state": "RUNNING", "reason": "None"}]
            if job_id == "124"
            else []
        ),
    )
    monkeypatch.setattr(
        core, "_scheduler_status", lambda *args: {"state": "COMPLETED", "jobs": []}
    )

    assert core.uncollected_experiment_ids(repo, config) == [
        EXAMPLE_ID,
        "20260102-running",
        "20260103-broken",
    ]
    result = core.collect_submitted(repo, config, worktree_root=worktree_root)

    assert result["uncollected"] == [EXAMPLE_ID, "20260102-running", "20260103-broken"]
    assert [item["experiment_id"] for item in result["results"]] == [EXAMPLE_ID]
    assert result["results"][0]["logs"] == [
        f"expctl/results/{EXAMPLE_ID}/logs/example-123_0.out"
    ]
    assert result["pending"] == [
        {
            "experiment_id": "20260102-running",
            "detail": "job 124 is still in the queue (RUNNING=1); "
            "collect after it leaves",
        }
    ]
    assert [item["experiment_id"] for item in result["failed"]] == ["20260103-broken"]
    assert "no confirmed job ID" in result["failed"][0]["error"]
    assert json.loads(finished.read_text(encoding="utf-8"))["status"] == "collected"
    assert json.loads(running.read_text(encoding="utf-8"))["status"] == "submitted"

    text = core._render_collect_batch_result(result, worktree_root=worktree_root)
    assert "RESULTS COLLECTED" in text
    assert "COLLECTED 1 OF 3 SUBMITTED" in text
    assert "NOT FINISHED" in text and "20260102-running" in text
    assert "ERROR" in text and "20260103-broken" in text
    assert "expctl collect --all --worktree-root" in text
    assert "expctl list" in text
    assert core._render_collect_batch_result(
        {"uncollected": [], "results": [], "pending": [], "failed": []},
        worktree_root=None,
    ).startswith("No submitted experiments")

    again = core.collect_submitted(repo, config, worktree_root=worktree_root)
    assert again["uncollected"] == ["20260102-running", "20260103-broken"]
    assert again["results"] == []
    assert again["pending"] == result["pending"]


def test_collect_all_cli_reports_failures_with_a_nonzero_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _example_repo(tmp_path)
    monkeypatch.setattr(core, "find_repo_root", lambda: repo)
    _write_pinned_request(repo, "20260102-running", ZERO_COMMIT)
    _write_pinned_request(repo, "20260103-broken", ZERO_COMMIT)
    for experiment_id in (EXAMPLE_ID, "20260102-running", "20260103-broken"):
        _fake_receipt(repo, experiment_id)
    attempted: list[tuple[str, Path | None]] = []

    def fake_collect(
        _repo: Path, _config: Config, experiment_id: str, **kwargs: Any
    ) -> dict[str, Any]:
        attempted.append((experiment_id, kwargs["worktree_root"]))
        if experiment_id == "20260102-running":
            raise core.ExpctlNotReady("local job 7 is still running")
        if experiment_id == "20260103-broken":
            raise ExpctlError("no log files match logs/example-123_*.out")
        return {"backend": "slurm", "logs": [], "missing_metrics": []}

    monkeypatch.setattr(core, "collect_request", fake_collect)

    assert core.main(["collect", "--all", "--worktree-root", "wt", "--json"]) == 2
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert attempted == [
        (EXAMPLE_ID, Path("wt")),
        ("20260102-running", Path("wt")),
        ("20260103-broken", Path("wt")),
    ]
    assert payload["uncollected"] == [
        EXAMPLE_ID,
        "20260102-running",
        "20260103-broken",
    ]
    assert [item["experiment_id"] for item in payload["results"]] == [EXAMPLE_ID]
    assert payload["pending"] == [
        {"experiment_id": "20260102-running", "detail": "local job 7 is still running"}
    ]
    assert payload["failed"][0]["experiment_id"] == "20260103-broken"
    assert "1 of 3 submitted experiments failed" in captured.err

    (repo / "expctl" / "requests" / "20260103-broken.toml").unlink()
    assert core.main(["collect", "--all", "--json"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["failed"] == []
    assert [item["experiment_id"] for item in payload["pending"]] == [
        "20260102-running"
    ]
    assert captured.err == ""

    assert core.main(["collect", "--json"]) == 2
    assert "exactly one of" in capsys.readouterr().err
    assert core.main(["collect", EXAMPLE_ID, "--all", "--json"]) == 2
    assert "exactly one of" in capsys.readouterr().err


def test_collect_rejects_colliding_log_basenames(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request_text = EXAMPLE_REQUEST.replace(
        'log_glob = "logs/example-{job_id}_*.out"',
        'log_glob = "logs/**/job-{job_id}.out"',
    )
    repo = _example_repo(tmp_path, request_text)
    config = load_config(repo)
    worktree_root, worktree = _collect_worktree(tmp_path)
    for subdir in ("first", "second"):
        directory = worktree / "logs" / subdir
        directory.mkdir(parents=True)
        (directory / "job-123.out").write_text("gen_ppl: 2\n", encoding="utf-8")
    _collectable_receipt(repo, worktree)
    _disable_collection_lock(monkeypatch)
    monkeypatch.setattr(core, "_queue_status", lambda *args: [])

    with pytest.raises(ExpctlError, match="colliding basenames"):
        core.collect_request(repo, config, EXAMPLE_ID, worktree_root=worktree_root)


def test_collect_records_missing_metrics_from_the_copied_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    worktree_root, worktree = _collect_worktree(tmp_path)
    logs = worktree / "logs"
    logs.mkdir(parents=True)
    (logs / "example-123_0.out").write_text("loss: 1.5\n", encoding="utf-8")
    receipt_path = _collectable_receipt(repo, worktree)
    _disable_collection_lock(monkeypatch)
    monkeypatch.setattr(core, "_queue_status", lambda *args: [])
    monkeypatch.setattr(
        core, "_scheduler_status", lambda *args: {"state": "FAILED", "jobs": []}
    )

    collection = core.collect_request(
        repo, config, EXAMPLE_ID, worktree_root=worktree_root
    )

    assert collection["missing_metrics"] == ["gen_ppl"]
    assert collection["scheduler"]["state"] == "FAILED"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    assert receipt["status"] == "collected"


def test_collect_never_overwrites_collected_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    worktree_root, worktree = _collect_worktree(tmp_path)
    source = worktree / "logs" / "example-123_0.out"
    source.parent.mkdir(parents=True)
    source.write_text("gen_ppl: 1\n", encoding="utf-8")
    _collectable_receipt(repo, worktree)
    _disable_collection_lock(monkeypatch)
    monkeypatch.setattr(core, "_queue_status", lambda *args: [])
    monkeypatch.setattr(
        core, "_scheduler_status", lambda *args: {"state": "COMPLETED", "jobs": []}
    )

    core.collect_request(repo, config, EXAMPLE_ID, worktree_root=worktree_root)
    collected_log = (
        repo / "expctl" / "results" / EXAMPLE_ID / "logs" / "example-123_0.out"
    )
    source.write_text("gen_ppl: 2\n", encoding="utf-8")

    with pytest.raises(ExpctlError, match="already been collected"):
        core.collect_request(repo, config, EXAMPLE_ID, worktree_root=worktree_root)
    assert collected_log.read_text(encoding="utf-8") == "gen_ppl: 1\n"


def test_collect_refuses_partial_existing_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    _, worktree = _collect_worktree(tmp_path)
    _collectable_receipt(repo, worktree)
    existing_log = repo / "expctl" / "results" / EXAMPLE_ID / "logs" / "existing.out"
    existing_log.parent.mkdir()
    existing_log.write_text("keep me\n", encoding="utf-8")
    _disable_collection_lock(monkeypatch)

    with pytest.raises(ExpctlError, match="artifacts already exist"):
        core.collect_request(repo, config, EXAMPLE_ID)
    assert existing_log.read_text(encoding="utf-8") == "keep me\n"


def test_collect_rolls_back_published_artifacts_if_receipt_update_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    worktree_root, worktree = _collect_worktree(tmp_path)
    source = worktree / "logs" / "example-123_0.out"
    source.parent.mkdir(parents=True)
    source.write_text("gen_ppl: 1\n", encoding="utf-8")
    receipt_path = _collectable_receipt(repo, worktree)
    _disable_collection_lock(monkeypatch)
    monkeypatch.setattr(core, "_queue_status", lambda *args: [])
    monkeypatch.setattr(
        core, "_scheduler_status", lambda *args: {"state": "COMPLETED", "jobs": []}
    )
    atomic_write_json = core._atomic_write_json

    def fail_receipt_update(path: Path, payload: dict[str, object]) -> None:
        if path == receipt_path:
            raise ExpctlError("forced receipt failure")
        atomic_write_json(path, payload)

    monkeypatch.setattr(core, "_atomic_write_json", fail_receipt_update)

    with pytest.raises(ExpctlError, match="forced receipt failure"):
        core.collect_request(repo, config, EXAMPLE_ID, worktree_root=worktree_root)

    destination = repo / "expctl" / "results" / EXAMPLE_ID
    assert not (destination / "logs").exists()
    assert not (destination / "metrics.json").exists()
    assert not list(destination.glob(".collect-*"))
    assert json.loads(receipt_path.read_text(encoding="utf-8"))["status"] == "submitted"


def test_collect_rejects_a_receipt_worktree_outside_the_expected_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    worktree_root, _ = _collect_worktree(tmp_path)
    recorded_worktree = tmp_path.parent / f"{tmp_path.name}-untrusted-worktree"
    recorded_worktree.mkdir()
    _collectable_receipt(repo, recorded_worktree)
    _disable_collection_lock(monkeypatch)
    monkeypatch.setattr(core, "_queue_status", lambda *args: [])

    with pytest.raises(ExpctlError, match="does not match expected worktree"):
        core.collect_request(repo, config, EXAMPLE_ID, worktree_root=worktree_root)


def test_receipt_worktree_is_used_without_repeating_the_worktree_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    worktree_root, worktree = _collect_worktree(tmp_path)
    (worktree / "logs").mkdir(parents=True)
    (worktree / "logs" / "example-123_0.out").write_text(
        "gen_ppl: 9.5\n", encoding="utf-8"
    )
    receipt_path = _collectable_receipt(repo, worktree)
    _disable_collection_lock(monkeypatch)
    monkeypatch.setattr(core, "_queue_status", lambda *args: [])
    monkeypatch.setattr(
        core, "_scheduler_status", lambda *args: {"state": "COMPLETED", "jobs": []}
    )

    # worktree.root is "..", but submit put the worktree somewhere else.
    logs = core.logs_request(repo, config, EXAMPLE_ID, tail=5)
    assert logs["logs"][0]["content"] == "gen_ppl: 9.5\n"
    with pytest.raises(ExpctlError, match="omit --worktree-root"):
        core.logs_request(repo, config, EXAMPLE_ID, tail=5, worktree_root=repo.parent)
    collected = core.collect_request(repo, config, EXAMPLE_ID)
    assert collected["missing_metrics"] == []
    assert collected["logs"] == [f"expctl/results/{EXAMPLE_ID}/logs/example-123_0.out"]

    # The recorded path must still name the request's worktree outside the repo.
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    for recorded, message in (
        (worktree_root / "someone-else", "does not match code.worktree"),
        (repo / "myproject-example", "overlaps the main repository"),
    ):
        receipt["worktree"] = str(recorded)
        with pytest.raises(ExpctlError, match=message):
            core._verified_receipt_worktree(
                repo,
                config,
                load_request(repo, config, EXAMPLE_ID, check_git=False)[0],
                receipt,
                worktree_root=None,
            )


def test_worktree_root_environment_overrides_the_shared_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    monkeypatch.setenv("EXPCTL_WORKTREE_ROOT", "")
    assert load_config(repo).worktree_root == ".."

    monkeypatch.setenv("EXPCTL_WORKTREE_ROOT", "~/expctl-worktrees")
    config = load_config(repo)
    assert config.worktree_root == os.path.expanduser("~/expctl-worktrees")
    request, _ = load_request(repo, config, EXAMPLE_ID, check_git=False)
    assert (
        core._worktree_path(repo, config, request)
        == (
            Path(os.path.expanduser("~/expctl-worktrees")) / "myproject-example"
        ).resolve()
    )
    checks = {check["name"]: check for check in core.doctor_repo(repo)["checks"]}
    assert checks["Worktree root"]["detail"].endswith("(from EXPCTL_WORKTREE_ROOT)")


def test_rerun_needs_a_receipt(tmp_path: Path) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)

    with pytest.raises(ExpctlError, match="no receipt"):
        rerun_request(repo, config, EXAMPLE_ID, check_git=False)


def test_rerun_copies_the_request_under_the_next_id(tmp_path: Path) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    _fake_receipt(repo, EXAMPLE_ID)
    original, original_path = load_request(repo, config, EXAMPLE_ID, check_git=False)

    result = rerun_request(
        repo, config, EXAMPLE_ID, reason="preempted", check_git=False
    )

    assert result == {
        "experiment_id": f"{EXAMPLE_ID}-r2",
        "rerun_of": EXAMPLE_ID,
        "backend": "slurm",
        "path": f"expctl/requests/{EXAMPLE_ID}-r2.toml",
        "commit": "0" * 40,
        "worktree": "myproject-example",
    }
    copy, copy_path = load_request(repo, config, f"{EXAMPLE_ID}-r2", check_git=False)
    assert copy["rerun_of"] == EXAMPLE_ID
    assert copy["rerun_reason"] == "preempted"
    assert copy["code"] == original["code"]
    assert copy["slurm"] == original["slurm"]
    # Byte-for-byte the same file apart from the header lines.
    copy_lines = copy_path.read_text(encoding="utf-8").splitlines()
    original_lines = original_path.read_text(encoding="utf-8").splitlines()
    assert copy_lines[:4] == [
        "version = 1",
        f'id = "{EXAMPLE_ID}-r2"',
        f'rerun_of = "{EXAMPLE_ID}"',
        'rerun_reason = "preempted"',
    ]
    assert copy_lines[4:] == original_lines[2:]
    # The original request and its receipt are untouched.
    assert original_path.read_text(encoding="utf-8") == EXAMPLE_REQUEST
    assert (repo / "expctl" / "results" / EXAMPLE_ID / "receipt.json").is_file()

    # Rerunning the rerun points at its immediate predecessor and drops the
    # old reason.
    _fake_receipt(repo, f"{EXAMPLE_ID}-r2")
    again = rerun_request(repo, config, f"{EXAMPLE_ID}-r2", check_git=False)

    assert again["experiment_id"] == f"{EXAMPLE_ID}-r3"
    third, _ = load_request(repo, config, f"{EXAMPLE_ID}-r3", check_git=False)
    assert third["rerun_of"] == f"{EXAMPLE_ID}-r2"
    assert "rerun_reason" not in third


def test_rerun_keeps_crlf_and_honours_an_explicit_id(tmp_path: Path) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    request = repo / "expctl" / "requests" / f"{EXAMPLE_ID}.toml"
    request.write_bytes(EXAMPLE_REQUEST.replace("\n", "\r\n").encode("utf-8"))
    _fake_receipt(repo, EXAMPLE_ID)

    result = rerun_request(
        repo, config, EXAMPLE_ID, new_id="20260102-example", check_git=False
    )

    copy = repo / "expctl" / "requests" / "20260102-example.toml"
    assert result["experiment_id"] == "20260102-example"
    assert b"\n" not in copy.read_bytes().replace(b"\r\n", b"")
    with pytest.raises(ExpctlError, match="already exists"):
        rerun_request(repo, config, EXAMPLE_ID, new_id=EXAMPLE_ID, check_git=False)


def test_rerun_of_must_be_an_experiment_id(tmp_path: Path) -> None:
    text = EXAMPLE_REQUEST.replace("title = ", 'rerun_of = "nope"\ntitle = ')
    repo = _example_repo(tmp_path, text)
    config = load_config(repo)

    with pytest.raises(ExpctlError, match="rerun_of"):
        load_request(repo, config, EXAMPLE_ID, check_git=False)


def test_receipt_summary_names_job_submitter_and_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    receipt = _fake_receipt(tmp_path, EXAMPLE_ID)
    monkeypatch.setattr(
        core, "_scheduler_status", lambda repo, job_id: {"state": "FAILED"}
    )

    assert _receipt_summary(tmp_path, receipt) == (
        "slurm job 123, submitted 2026-08-28T00:26:08+00:00 by peng, "
        "receipt status submitted, sacct FAILED"
    )

    receipt.write_text("{not json", encoding="utf-8")
    assert _receipt_summary(tmp_path, receipt) == "unreadable receipt"


def test_validate_rejects_template_placeholders(tmp_path: Path) -> None:
    filled = core._with_fields(
        core.STARTER_TEMPLATE,
        {("id",): EXAMPLE_ID, ("code", "commit"): ZERO_COMMIT},
        name="request.toml",
    )
    repo = _example_repo(tmp_path, filled)
    config = load_config(repo)

    with pytest.raises(ExpctlError, match="placeholder") as excinfo:
        load_request(repo, config, EXAMPLE_ID, check_git=False)
    message = str(excinfo.value)
    for field in ("title", "question", "decision_rule", "outputs.metrics"):
        assert field in message
    load_request(repo, config, EXAMPLE_ID, check_git=False, check_placeholders=False)

    # A request that merely shares one plausible value with the template but
    # has real content elsewhere is fine.
    real = filled.replace("Short experiment title", "LR sweep")
    real = real.replace(
        "What uncertainty does this experiment resolve?", "Is 1e-4 too high?"
    )
    real = real.replace("What result changes the next decision?", "Loss below 2.0.")
    real = real.replace('"logs/example-{job_id}.out"', '"logs/lr-{job_id}.out"')
    real = real.replace('["metric_name"]', '["loss"]')
    real = real.replace('["runs/example/ckpt.pt"]', "[]")
    real = real.replace('"scripts/example.slurm"', '"scripts/lr.slurm"')
    request_file = repo / "expctl" / "requests" / f"{EXAMPLE_ID}.toml"
    request_file.write_text(real, encoding="utf-8")
    load_request(repo, config, EXAMPLE_ID, check_git=False)


def test_git_validation_explains_missing_commits_and_scripts(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "expctl.toml").write_text(EXAMPLE_CONFIG, encoding="utf-8")
    (repo / "scripts").mkdir()
    (repo / "scripts" / "sweep.slurm").write_text(
        "#!/bin/bash\n#SBATCH -p example-partition\n#SBATCH --nodes=1\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(
        repo,
        "-c",
        "user.name=expctl tests",
        "-c",
        "user.email=expctl@example.invalid",
        "commit",
        "-q",
        "-m",
        "initial",
    )
    commit = _git(repo, "rev-parse", "HEAD")
    requests = repo / "expctl" / "requests"
    requests.mkdir(parents=True)
    config = load_config(repo)

    (requests / f"{EXAMPLE_ID}.toml").write_text(EXAMPLE_REQUEST, encoding="utf-8")
    with pytest.raises(ExpctlError, match="not in this clone.*git fetch origin main"):
        load_request(repo, config, EXAMPLE_ID)

    pinned = EXAMPLE_REQUEST.replace(ZERO_COMMIT, commit)
    (requests / f"{EXAMPLE_ID}.toml").write_text(pinned, encoding="utf-8")
    request, _ = load_request(repo, config, EXAMPLE_ID)
    assert core._validate_request_git(repo, config, request) == 1

    missing = pinned.replace("scripts/sweep.slurm", "scripts/missing.slurm")
    (requests / f"{EXAMPLE_ID}.toml").write_text(missing, encoding="utf-8")
    with pytest.raises(ExpctlError, match="does not exist at commit .*commit and push"):
        load_request(repo, config, EXAMPLE_ID)

    with pytest.raises(ExpctlError, match="not inside a Git repository"):
        core.find_repo_root(tmp_path)


def test_validate_cli_prints_a_summary_on_a_terminal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _example_repo(tmp_path)
    monkeypatch.setattr(core, "find_repo_root", lambda: repo)
    monkeypatch.setattr(core, "_validate_request_git", lambda *args, **kwargs: 2)

    monkeypatch.setattr(core.sys.stdout, "isatty", lambda: False)
    assert core.main(["validate", EXAMPLE_ID]) == 0
    assert capsys.readouterr().out == f"valid: {EXAMPLE_ID}\n"

    monkeypatch.setattr(core.sys.stdout, "isatty", lambda: True)
    assert core.main(["validate", EXAMPLE_ID]) == 0
    human = capsys.readouterr().out
    assert human.startswith("REQUEST VALID\n")
    assert EXAMPLE_ID in human
    assert "2 verified / 4 declared" in human
    assert "scripts/sweep.slurm" in human and "NUM_SAMPLES=256" in human
    assert "Metrics" in human and "gen_ppl" in human


def test_id_references_expand_to_exactly_one_existing_request(
    tmp_path: Path,
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    requests = repo / "expctl" / "requests"
    for experiment_id in (
        "20260102-cross-probe",
        "20260102-cross-probe-r2",
        "20260103-decoder",
    ):
        (requests / f"{experiment_id}.toml").write_text("", encoding="utf-8")

    def resolve(reference: str) -> str:
        return core.resolve_experiment_id(repo, config, reference)

    assert resolve(EXAMPLE_ID) == EXAMPLE_ID
    assert resolve("cross-probe") == "20260102-cross-probe"
    assert resolve("probe-r2") == "20260102-cross-probe-r2"
    assert resolve("DECODER") == "20260103-decoder"
    assert resolve("@") == "20260103-decoder"
    with pytest.raises(ExpctlError, match="matches 2 requests: 20260102-cross-probe,"):
        resolve("probe")
    with pytest.raises(ExpctlError, match="no experiment request matches 'nothing'"):
        resolve("nothing")
    # A well-formed ID without a file is left for the command to report.
    assert resolve("20260104-missing") == "20260104-missing"


def test_cli_resolves_shortened_ids_and_says_so(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _example_repo(tmp_path)
    monkeypatch.setattr(core, "find_repo_root", lambda: repo)
    monkeypatch.setattr(core, "_validate_request_git", lambda *args, **kwargs: 2)
    monkeypatch.setattr(core.sys.stdout, "isatty", lambda: False)

    assert core.main(["validate", "example"]) == 0
    captured = capsys.readouterr()
    assert captured.out == f"valid: {EXAMPLE_ID}\n"
    assert captured.err == f"expctl: example -> {EXAMPLE_ID}\n"

    assert core.main(["validate", EXAMPLE_ID]) == 0
    assert capsys.readouterr().err == ""

    assert core.main(["show", "nothing"]) == 2
    assert "no experiment request matches 'nothing'" in capsys.readouterr().err


def test_show_describes_a_request_on_a_terminal_and_keeps_json_otherwise(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _example_repo(tmp_path)
    monkeypatch.setattr(core, "find_repo_root", lambda: repo)
    monkeypatch.setattr(core, "_validate_request_git", lambda *args, **kwargs: 4)

    monkeypatch.setattr(core.sys.stdout, "isatty", lambda: False)
    assert core.main(["show", EXAMPLE_ID]) == 0
    assert json.loads(capsys.readouterr().out)["title"] == "Example sweep"

    monkeypatch.setattr(core.sys.stdout, "isatty", lambda: True)
    assert core.main(["show", EXAMPLE_ID, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["id"] == EXAMPLE_ID

    assert core.main(["show", EXAMPLE_ID]) == 0
    human = capsys.readouterr().out
    assert human.startswith("REQUEST\n")
    assert "Does the framework parse a well-formed request?" in human
    assert "Status" in human and "requested" in human
    assert "Max nodes" in human and "NUM_SAMPLES=256" in human
    assert f"expctl submit {EXAMPLE_ID} --dry-run" in human

    _fake_receipt(repo, EXAMPLE_ID)
    assert core.main(["show", EXAMPLE_ID]) == 0
    human = capsys.readouterr().out
    assert "submitted (slurm job 123)" in human
    assert f"expctl status {EXAMPLE_ID}" in human


def test_validate_all_reports_every_invalid_request_and_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _pinned_repo(tmp_path)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "sweep.slurm").write_text(
        "#!/bin/bash\n#SBATCH -p example-partition\n#SBATCH --nodes=2\n",
        encoding="utf-8",
    )
    commit = _commit_all(repo, "add sweep script")
    _write_pinned_request(repo, "20260101-good", commit)
    _write_pinned_request(repo, "20260102-missing-script", commit, script="nope.slurm")
    _write_pinned_request(
        repo,
        "20260103-placeholder",
        commit,
        template=EXAMPLE_REQUEST.replace("Example sweep", "Short experiment title"),
    )
    (repo / "expctl" / "requests" / "notes.toml").write_text("", encoding="utf-8")
    config = load_config(repo)

    result = core.validate_requests(repo, config)

    assert result["checked"] == [
        "20260101-good",
        "20260102-missing-script",
        "20260103-placeholder",
        "notes",
    ]
    assert result["valid"] == [
        {
            "experiment_id": "20260101-good",
            "backend": "slurm",
            "verified_max_concurrent_nodes": 2,
        }
    ]
    errors = {item["experiment_id"]: item["error"] for item in result["invalid"]}
    assert "nope.slurm" in errors["20260102-missing-script"]
    assert "placeholder" in errors["20260103-placeholder"]
    assert "must look like YYYYMMDD" in errors["notes"]
    rendered = core._render_validate_batch_result(result)
    assert rendered.startswith("VALIDATED 4 REQUESTS: 1 VALID, 3 INVALID\n")

    monkeypatch.setattr(core, "find_repo_root", lambda: repo)
    assert core.main(["validate", "--all", "--json"]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == result
    assert captured.err == "error: 3 of 4 requests are invalid\n"
    assert core.main(["validate", "good", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["verified_max_concurrent_nodes"] == 2
    assert core.main(["validate"]) == 2
    assert "exactly one of experiment IDs or --all" in capsys.readouterr().err


def _collected_receipt(repo: Path, experiment_id: str) -> Path:
    directory = repo / "expctl" / "results" / experiment_id
    directory.mkdir(parents=True)
    receipt = directory / "receipt.json"
    receipt.write_text(
        json.dumps(
            {
                "job_id": "123",
                "status": "collected",
                "submitted_at": "2026-08-28T00:26:08+00:00",
                "submitted_by": "peng",
                "collection": {
                    "collected_at": "2026-08-28T09:00:00+00:00",
                    "logs": [f"expctl/results/{experiment_id}/logs/job-123.out"],
                    "missing_metrics": ["gen_ppl_full"],
                    "scheduler": {
                        "state": "COMPLETED",
                        "jobs": [
                            {"job_id": "123", "state": "COMPLETED", "exit_code": "0:0"}
                        ],
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    (directory / "metrics.json").write_text(
        json.dumps({"job-123.out": {"gen_ppl": 24.65}}), encoding="utf-8"
    )
    return receipt


def test_report_scaffolds_from_collected_results_and_marks_reviewed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request_text = EXAMPLE_REQUEST.replace(
        'metrics = ["gen_ppl"]', 'metrics = ["gen_ppl", "gen_ppl_full"]'
    )
    repo = _example_repo(tmp_path, request_text)
    config = load_config(repo)
    monkeypatch.setattr(core, "_validate_request_git", lambda *args, **kwargs: 1)

    with pytest.raises(ExpctlError, match="not submitted yet"):
        core.report_request(repo, config, EXAMPLE_ID)
    _fake_receipt(repo, EXAMPLE_ID)
    with pytest.raises(ExpctlError, match="not collected yet.*expctl collect"):
        core.report_request(repo, config, EXAMPLE_ID)
    (repo / "expctl" / "results" / EXAMPLE_ID / "receipt.json").unlink()
    (repo / "expctl" / "results" / EXAMPLE_ID).rmdir()
    _collected_receipt(repo, EXAMPLE_ID)
    assert core.list_requests(repo, config)[0]["status"] == "collected"

    result = core.report_request(repo, config, EXAMPLE_ID)

    report = repo / "expctl" / "results" / EXAMPLE_ID / "report.md"
    assert result["path"] == f"expctl/results/{EXAMPLE_ID}/report.md"
    assert result["metrics"] == ["gen_ppl"]
    assert result["missing_metrics"] == ["gen_ppl_full"]
    text = report.read_text(encoding="utf-8")
    assert text.startswith("# Example sweep\n")
    assert f"- Request: `expctl/requests/{EXAMPLE_ID}.toml`" in text
    assert "- Job: 123 submitted 2026-08-28T00:26:08+00:00 by peng" in text
    assert "- Backend: slurm" in text
    assert "- Execution: COMPLETED (exit 0:0)" in text
    assert "## Question\n\nDoes the framework parse a well-formed request?" in text
    assert "## Decision rule\n\nValidation passes." in text
    assert "| metric | `job-123.out` |" in text
    assert "| gen_ppl | 24.65 |" in text
    assert "| gen_ppl_full | n/a |" in text
    assert "Missing from every log: `gen_ppl_full`" in text
    assert "## Observations" in text and "## Conclusion" in text
    rendered = core._render_report_result(result)
    assert "REPORT CREATED" in rendered and "git add" in rendered

    with pytest.raises(ExpctlError, match="already exists"):
        core.report_request(repo, config, EXAMPLE_ID)
    assert report.read_text(encoding="utf-8") == text
    assert core.list_requests(repo, config)[0]["status"] == "reviewed"
    status = {
        "experiment_id": EXAMPLE_ID,
        "job_id": "123",
        "receipt_status": "collected",
        "report": result["path"],
    }
    assert core._status_state(status) == "REVIEWED"
    assert f"Review {result['path']}" in core._render_status_result(
        status, result_path=f"expctl/results/{EXAMPLE_ID}"
    )
    del status["report"]
    assert f"expctl report {EXAMPLE_ID}" in core._render_status_result(
        status, result_path=f"expctl/results/{EXAMPLE_ID}"
    )


def test_report_takes_the_conclusion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _example_repo(tmp_path)
    _git(repo, "init", "-q")
    monkeypatch.chdir(repo)
    _collected_receipt(repo, EXAMPLE_ID)
    report = repo / "expctl" / "results" / EXAMPLE_ID / "report.md"

    assert core.main(["report", EXAMPLE_ID, "--conclusion", " \n"]) != 0
    assert "conclusion is empty" in capsys.readouterr().err
    assert not report.exists()

    text = "It passes.\r\n\r\n- Next: a longer run"
    assert core.main(["report", EXAMPLE_ID, "--conclusion", text]) == 0
    assert json.loads(capsys.readouterr().out)["path"].endswith("/report.md")
    written = report.read_text(encoding="utf-8")
    assert "| gen_ppl | 24.65 |" in written
    assert written.endswith("\n\n## Conclusion\n\nIt passes.\n\n- Next: a longer run\n")
    assert "<!--" not in written and "## Observations" not in written


def _local_e2e_repo(tmp_path: Path, script_body: str) -> tuple[Path, Config]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    config_text = EXAMPLE_CONFIG.replace(
        'required_script_lines = ["#SBATCH -p example-partition"]',
        "required_script_lines = []",
    ).replace('root = ".."', 'root = "../worktrees"')
    (repo / "expctl.toml").write_text(config_text, encoding="utf-8")
    script = repo / "scripts" / "run-local.py"
    script.parent.mkdir()
    script.write_text(script_body, encoding="utf-8")
    script.chmod(0o755)
    _git(repo, "add", "expctl.toml", "scripts/run-local.py")
    _git(
        repo,
        "-c",
        "user.name=expctl tests",
        "-c",
        "user.email=expctl@example.invalid",
        "commit",
        "-q",
        "-m",
        "local fixture",
    )
    commit = _git(repo, "rev-parse", "HEAD")
    request_text = LOCAL_REQUEST.replace(ZERO_COMMIT, commit).replace(
        "myproject-local-example", "local-e2e-worktree"
    )
    requests = repo / "expctl" / "requests"
    requests.mkdir(parents=True)
    (requests / f"{EXAMPLE_ID}.toml").write_text(request_text, encoding="utf-8")
    return repo, load_config(repo)


@pytest.mark.skipif(os.name != "posix", reason="local execution is Linux-only")
def test_local_backend_runs_collects_reports_and_cleans_end_to_end(
    tmp_path: Path,
) -> None:
    repo, config = _local_e2e_repo(
        tmp_path,
        "#!/usr/bin/env python3\n"
        "import os\n"
        "print(f\"score: {os.environ['LOCAL_VALUE']}\", flush=True)\n",
    )

    preview = submit_request(
        repo,
        config,
        EXAMPLE_ID,
        dry_run=True,
        skip_node_check=False,
        worktree_root=None,
    )
    assert preview["backend"] == "local"
    assert preview["command"][0] == "./scripts/run-local.py"

    receipt = submit_request(
        repo,
        config,
        EXAMPLE_ID,
        dry_run=False,
        skip_node_check=False,
        worktree_root=None,
    )
    assert receipt["backend"] == "local"
    assert receipt["job_id"].startswith("local-")
    assert receipt["pid"] > 0

    deadline = time.monotonic() + 10
    while True:
        status = status_request(repo, config, EXAMPLE_ID)
        if core._status_is_terminal(status):
            break
        if time.monotonic() >= deadline:
            pytest.fail("local experiment did not finish")
        time.sleep(0.05)
    assert core._status_state(status) == "COMPLETED"
    assert (
        "score: 3.5"
        in core.logs_request(repo, config, EXAMPLE_ID)["logs"][0]["content"]
    )

    collection = core.collect_request(repo, config, EXAMPLE_ID)
    assert collection["backend"] == "local"
    assert collection["scheduler"]["state"] == "COMPLETED"
    assert collection["missing_metrics"] == []
    report = core.report_request(repo, config, EXAMPLE_ID)
    assert report["backend"] == "local"
    assert core.list_requests(repo, config)[0]["status"] == "reviewed"
    cleaned = core.clean_request(repo, config, EXAMPLE_ID)
    assert cleaned["removed"] is True


@pytest.mark.skipif(os.name != "posix", reason="local execution is Linux-only")
def test_local_backend_cancels_and_collects_an_actual_process_group(
    tmp_path: Path,
) -> None:
    repo, config = _local_e2e_repo(
        tmp_path,
        "#!/usr/bin/env python3\n"
        "import time\n"
        "print('started', flush=True)\n"
        "time.sleep(30)\n",
    )
    receipt = submit_request(
        repo,
        config,
        EXAMPLE_ID,
        dry_run=False,
        skip_node_check=False,
        worktree_root=None,
    )

    deadline = time.monotonic() + 5
    while True:
        try:
            log = core.logs_request(repo, config, EXAMPLE_ID)["logs"][0]["content"]
        except ExpctlError:
            log = ""
        if log:
            break
        if time.monotonic() >= deadline:
            pytest.fail("local experiment did not start")
        time.sleep(0.05)
    cancelled = core.cancel_request(repo, config, EXAMPLE_ID, reason="test")
    assert cancelled["pid"] == receipt["pid"]

    deadline = time.monotonic() + 5
    while True:
        status = status_request(repo, config, EXAMPLE_ID)
        if core._status_is_terminal(status):
            break
        if time.monotonic() >= deadline:
            pytest.fail("cancelled local experiment did not stop")
        time.sleep(0.05)
    assert core._status_state(status) == "CANCELLED"
    collection = core.collect_request(repo, config, EXAMPLE_ID)
    assert collection["scheduler"]["state"] == "CANCELLED"
    assert collection["missing_metrics"] == ["score"]


def test_parser_exposes_the_submit_backend_override() -> None:
    parser = core._parser()

    assert parser.parse_args(["submit", EXAMPLE_ID, "--backend", "local"]).backend == (
        "local"
    )
    assert parser.parse_args(["submit", "--all"]).backend is None


def test_backend_local_previews_a_slurm_request_without_calling_sbatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    _stub_submit_preflight(monkeypatch, repo, tomllib.loads(EXAMPLE_REQUEST))
    monkeypatch.setattr(core, "_git_text", lambda *args: SLURM_ARRAY_SCRIPT)
    monkeypatch.setattr(
        core,
        "_run",
        lambda *args, **kwargs: pytest.fail("submit must not shell out to SLURM"),
    )

    preview = submit_request(
        repo,
        config,
        EXAMPLE_ID,
        dry_run=True,
        skip_node_check=False,
        worktree_root=None,
        backend="local",
    )

    assert preview["backend"] == "local"
    assert preview["emulated_backend"] == "slurm"
    assert preview["command"] == ["bash", "scripts/sweep.slurm"]
    assert preview["array"] == "0-2"
    assert preview["verified_max_concurrent_nodes"] == 3
    assert preview["logs"] == [
        f"logs/example-{preview['job_id']}_{index}.out" for index in range(3)
    ]
    assert "sbatch_command" not in preview
    rendered = core._render_submit_result(
        preview,
        dry_run=True,
        worktree_root=None,
        skip_node_check=False,
        backend="local",
    )
    assert "local (slurm script)" in rendered
    assert f"expctl submit {EXAMPLE_ID} --backend local" in rendered


def test_backend_overrides_reject_impossible_combinations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    _stub_submit_preflight(monkeypatch, repo, tomllib.loads(EXAMPLE_REQUEST))

    with pytest.raises(ExpctlError, match="only to SLURM submissions"):
        submit_request(
            repo,
            config,
            EXAMPLE_ID,
            dry_run=True,
            skip_node_check=True,
            worktree_root=None,
            backend="local",
        )


def test_backend_slurm_cannot_run_a_local_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path, LOCAL_REQUEST)
    config = load_config(repo)
    _stub_submit_preflight(monkeypatch, repo, tomllib.loads(LOCAL_REQUEST))

    with pytest.raises(ExpctlError, match=r"request that declares \[local\]"):
        submit_request(
            repo,
            config,
            EXAMPLE_ID,
            dry_run=True,
            skip_node_check=False,
            worktree_root=None,
            backend="slurm",
        )


def _local_slurm_e2e_repo(tmp_path: Path, script_body: str) -> tuple[Path, Config]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "expctl.toml").write_text(
        EXAMPLE_CONFIG.replace('root = ".."', 'root = "../worktrees"'),
        encoding="utf-8",
    )
    script = repo / "scripts" / "sweep.slurm"
    script.parent.mkdir()
    script.write_text(script_body, encoding="utf-8")
    commit = _commit_all(repo, "slurm fixture")
    (repo / "expctl" / "requests").mkdir(parents=True)
    _write_pinned_request(repo, EXAMPLE_ID, commit)
    return repo, load_config(repo)


def _await_terminal_status(
    repo: Path, config: Config, timeout: float
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        status = status_request(repo, config, EXAMPLE_ID)
        if core._status_is_terminal(status):
            return status
        if time.monotonic() >= deadline:
            pytest.fail(f"local experiment did not finish: {status}")
        time.sleep(0.05)


@pytest.mark.skipif(os.name != "posix", reason="local execution is Linux-only")
def test_backend_local_runs_a_pinned_slurm_array_end_to_end(tmp_path: Path) -> None:
    repo, config = _local_slurm_e2e_repo(
        tmp_path,
        "#!/bin/bash\n"
        "#SBATCH -p example-partition\n"
        "#SBATCH --job-name=sweep\n"
        "#SBATCH --nodes=1\n"
        "#SBATCH --array=0-2\n"
        "#SBATCH --output=logs/example-%A_%a.out\n"
        "set -eu\n"
        'echo "submit_dir $SLURM_SUBMIT_DIR"\n'
        'echo "job $SLURM_JOB_ID of $SLURM_ARRAY_TASK_COUNT"\n'
        'echo "samples $NUM_SAMPLES"\n'
        'echo "gen_ppl: 1${SLURM_ARRAY_TASK_ID}.5"\n',
    )

    receipt = submit_request(
        repo,
        config,
        EXAMPLE_ID,
        dry_run=False,
        skip_node_check=False,
        worktree_root=None,
        backend="local",
    )

    assert receipt["backend"] == "local"
    assert receipt["emulated_backend"] == "slurm"
    assert receipt["job_id"].isdigit()
    assert receipt["array"] == "0-2"
    assert receipt["command"] == ["bash", "scripts/sweep.slurm"]
    assert receipt["warnings"] == [
        (
            "the script can occupy 3 concurrent nodes under SLURM; "
            "this host runs it one task at a time"
        )
    ]

    status = _await_terminal_status(repo, config, timeout=30)
    assert core._status_state(status) == "COMPLETED"

    collection = core.collect_request(repo, config, EXAMPLE_ID)
    assert collection["scheduler"]["state"] == "COMPLETED"
    assert [row["job_id"] for row in collection["scheduler"]["jobs"]] == [
        f"{receipt['job_id']}_{index}" for index in range(3)
    ]
    assert collection["missing_metrics"] == []

    results = repo / "expctl" / "results" / EXAMPLE_ID
    metrics = json.loads((results / "metrics.json").read_text(encoding="utf-8"))
    assert sorted(value["gen_ppl"] for value in metrics.values()) == [10.5, 11.5, 12.5]
    first = (results / "logs" / f"example-{receipt['job_id']}_0.out").read_text(
        encoding="utf-8"
    )
    assert f"submit_dir {receipt['worktree']}" in first
    assert f"job {receipt['job_id']}_0 of 3" in first
    assert "samples 256" in first

    completion = json.loads((results / "local-status.json").read_text(encoding="utf-8"))
    boundaries = [
        (task["started_at"], task["finished_at"]) for task in completion["tasks"]
    ]
    assert all(
        finished <= boundaries[index + 1][0]
        for index, (_, finished) in enumerate(boundaries[:-1])
    ), f"array tasks overlapped: {boundaries}"

    assert core.report_request(repo, config, EXAMPLE_ID)["backend"] == "local"
    assert core.list_requests(repo, config)[0]["status"] == "reviewed"


@pytest.mark.skipif(os.name != "posix", reason="local execution is Linux-only")
def test_cancelling_a_local_slurm_array_stops_its_remaining_tasks(
    tmp_path: Path,
) -> None:
    repo, config = _local_slurm_e2e_repo(
        tmp_path,
        "#!/bin/bash\n"
        "#SBATCH -p example-partition\n"
        "#SBATCH --nodes=1\n"
        "#SBATCH --array=0-1\n"
        "#SBATCH --output=logs/example-%A_%a.out\n"
        'echo "started $SLURM_ARRAY_TASK_ID"\n'
        "sleep 30\n",
    )
    receipt = submit_request(
        repo,
        config,
        EXAMPLE_ID,
        dry_run=False,
        skip_node_check=False,
        worktree_root=None,
        backend="local",
    )
    worktree = Path(receipt["worktree"])
    logs = [
        worktree / "logs" / f"example-{receipt['job_id']}_{index}.out"
        for index in range(2)
    ]

    deadline = time.monotonic() + 10
    while not logs[0].read_text(encoding="utf-8"):
        if time.monotonic() >= deadline:
            pytest.fail("the first array task never started")
        time.sleep(0.05)

    core.cancel_request(repo, config, EXAMPLE_ID, reason="test")
    status = _await_terminal_status(repo, config, timeout=10)

    assert core._status_state(status) == "CANCELLED"
    assert logs[0].read_text(encoding="utf-8") == "started 0\n"
    assert logs[1].read_text(encoding="utf-8") == ""
    collection = core.collect_request(repo, config, EXAMPLE_ID)
    assert collection["scheduler"]["state"] == "CANCELLED"
    assert len(collection["logs"]) == 2


def test_sbatch_gpu_count_reads_each_way_a_script_asks_for_gpus() -> None:
    def count(*directives: str) -> int:
        return core._sbatch_gpu_count(
            ["#!/bin/bash", *(f"#SBATCH {line}" for line in directives), "echo run"]
        )

    assert count("--nodes=1") == 0
    assert count("--gpus-per-node=2") == 2
    assert count("--gpus-per-node=a100:2") == 2
    assert count("--gres=gpu:a100:2,tmpfs:10G") == 2
    assert count("--gres=gpu") == 1
    assert count("--gres=gpu:4") == 4
    assert count("-G 3") == 3
    assert count("--gpus=a100:1,v100:1") == 2
    assert count("--gpus-per-task=1", "--ntasks=4") == 4
    with pytest.raises(ExpctlError, match="cannot read a GPU count"):
        count("--gpus-per-node=all")


def test_local_host_role_tells_compute_nodes_from_login_nodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proc = tmp_path / "proc"
    for pid, name in (("1", "systemd"), ("812", "slurmd"), ("self", "slurmd")):
        (proc / pid).mkdir(parents=True)
        (proc / pid / "comm").write_text(f"{name}\n", encoding="utf-8")
    assert core._slurmd_running(proc) is True
    (proc / "812" / "comm").write_text("slurmstepd\n", encoding="utf-8")
    assert core._slurmd_running(proc) is False

    monkeypatch.delenv("SLURMD_NODENAME")
    monkeypatch.setattr(core.shutil, "which", lambda command: None)
    assert core._local_host_role() == (True, "no SLURM client tools on PATH")
    monkeypatch.setattr(core.shutil, "which", lambda command: f"/usr/bin/{command}")
    monkeypatch.setattr(core, "_slurmd_running", lambda: True)
    assert core._local_host_role() == (True, "slurmd runs on this host")
    monkeypatch.setattr(core, "_slurmd_running", lambda: False)
    ok, detail = core._local_host_role()
    assert not ok and detail.startswith("SLURM login node")
    monkeypatch.setenv("SLURMD_NODENAME", "gpu07")
    assert core._local_host_role() == (True, "inside a SLURM allocation on gpu07")


def test_local_submission_refuses_a_slurm_login_node(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SLURMD_NODENAME")
    monkeypatch.setattr(core.shutil, "which", lambda command: f"/usr/bin/{command}")
    monkeypatch.setattr(core, "_slurmd_running", lambda: False)
    repo = _example_repo(tmp_path, LOCAL_REQUEST)
    config = load_config(repo)
    _stub_submit_preflight(monkeypatch, repo, tomllib.loads(LOCAL_REQUEST))

    with pytest.raises(ExpctlError, match="SLURM login node") as refused:
        submit_request(
            repo,
            config,
            EXAMPLE_ID,
            dry_run=True,
            skip_node_check=False,
            worktree_root=None,
        )
    assert "inside a SLURM allocation" in str(refused.value)
    preview = submit_request(
        repo,
        config,
        EXAMPLE_ID,
        dry_run=True,
        skip_node_check=False,
        worktree_root=None,
        allow_login_node=True,
    )
    assert preview["backend"] == "local"
    rendered = core._render_submit_result(
        preview,
        dry_run=True,
        worktree_root=None,
        skip_node_check=False,
        allow_login_node=True,
    )
    assert f"expctl submit {EXAMPLE_ID} --allow-login-node" in rendered
    assert "GPUs" in rendered
    parsed = core._parser().parse_args(["submit", "--all", "--allow-login-node"])
    assert parsed.allow_login_node is True

    cluster = tmp_path / "cluster"
    cluster.mkdir()
    repo = _example_repo(cluster)
    config = load_config(repo)
    _stub_submit_preflight(monkeypatch, repo, tomllib.loads(EXAMPLE_REQUEST))
    with pytest.raises(ExpctlError, match="without --backend local"):
        submit_request(
            repo,
            config,
            EXAMPLE_ID,
            dry_run=True,
            skip_node_check=False,
            worktree_root=None,
            backend="local",
        )
    sbatch_preview = submit_request(
        repo,
        config,
        EXAMPLE_ID,
        dry_run=True,
        skip_node_check=False,
        worktree_root=None,
    )
    assert sbatch_preview["backend"] == "slurm"
    assert "gpus" not in sbatch_preview


def test_local_env_cannot_set_cuda_visible_devices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = LOCAL_REQUEST.replace(
        'LOCAL_VALUE = "3.5"', 'LOCAL_VALUE = "3.5"\nCUDA_VISIBLE_DEVICES = "1"'
    )
    repo = _example_repo(tmp_path, text)
    config = load_config(repo)
    _stub_submit_preflight(monkeypatch, repo, tomllib.loads(text))

    with pytest.raises(ExpctlError, match=r"set \[local\] gpus instead"):
        submit_request(
            repo,
            config,
            EXAMPLE_ID,
            dry_run=True,
            skip_node_check=False,
            worktree_root=None,
        )


def test_host_gpus_come_from_cuda_visible_devices_or_nvidia_smi(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "2, 3")
    assert core._host_gpus(tmp_path) == (["2", "3"], "CUDA_VISIBLE_DEVICES")

    monkeypatch.delenv("CUDA_VISIBLE_DEVICES")
    monkeypatch.setattr(core.shutil, "which", lambda command: None)
    assert core._host_gpus(tmp_path) == (None, "nvidia-smi is not on PATH")
    assert core._claim_gpus(tmp_path, EXAMPLE_ID, None) == (None, ())
    assert core._claim_gpus(tmp_path, EXAMPLE_ID, 0) == ([], ())
    with pytest.raises(ExpctlError, match="set CUDA_VISIBLE_DEVICES"):
        core._claim_gpus(tmp_path, EXAMPLE_ID, 1)

    monkeypatch.setattr(core.shutil, "which", lambda command: f"/usr/bin/{command}")
    answers = iter(
        [
            subprocess.CompletedProcess([], 0, "0\n1\n", ""),
            subprocess.CompletedProcess([], 6, "No devices were found\n", ""),
        ]
    )
    monkeypatch.setattr(core, "_run", lambda *args, **kwargs: next(answers))
    assert core._host_gpus(tmp_path) == (["0", "1"], "nvidia-smi")
    assert core._host_gpus(tmp_path) == (
        None,
        "nvidia-smi failed: No devices were found",
    )

    assert core._gpu_environment(None, {}) == {}
    assert core._gpu_environment([], {}) == {"CUDA_VISIBLE_DEVICES": ""}
    assert core._gpu_environment(["2"], {}) == {
        "CUDA_VISIBLE_DEVICES": "2",
        "CUDA_DEVICE_ORDER": "PCI_BUS_ID",
    }
    assert core._gpu_environment(["2"], {"CUDA_DEVICE_ORDER": "FASTEST_FIRST"}) == {
        "CUDA_VISIBLE_DEVICES": "2"
    }


@pytest.mark.skipif(core.fcntl is None, reason="GPU claims are flocks")
def test_gpu_claims_hand_out_free_gpus_and_name_who_holds_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0,1,2")
    first, first_locks = core._claim_gpus(tmp_path, "20260101-first", 2)
    assert first == ["0", "1"]
    with pytest.raises(ExpctlError, match="only 1 of 3 are free") as refused:
        core._claim_gpus(tmp_path, "20260101-second", 2)
    assert "GPU 0,1 by 20260101-first" in str(refused.value)
    assert "submit it again once they are free" in str(refused.value)
    with pytest.raises(ExpctlError, match="claims every GPU"):
        core._claim_gpus(tmp_path, "20260101-whole", None)
    with pytest.raises(ExpctlError, match="this host has 3"):
        core._claim_gpus(tmp_path, "20260101-big", 4)
    assert core._claim_gpus(tmp_path, "20260101-cpu", 0) == ([], ())

    # GPU numbers inside an allocation are the allocation's own.
    monkeypatch.setenv("SLURM_JOB_ID", "777")
    allocated, allocated_locks = core._claim_gpus(tmp_path, "20260101-alloc", 2)
    assert allocated == ["0", "1"]
    monkeypatch.delenv("SLURM_JOB_ID")

    second, second_locks = core._claim_gpus(tmp_path, "20260101-second", 1)
    assert second == ["2"]
    assert set(core._gpu_usage(["0", "1", "2"])) == {"0", "1", "2"}
    for descriptor in first_locks + second_locks + allocated_locks:
        os.close(descriptor)
    assert core._gpu_usage(["0", "1", "2"]) == {}
    whole, whole_locks = core._claim_gpus(tmp_path, "20260101-whole", None)
    assert whole == ["0", "1", "2"]
    for descriptor in whole_locks:
        os.close(descriptor)


@pytest.mark.skipif(os.name != "posix", reason="local execution is Linux-only")
def test_a_running_local_job_holds_its_gpus_until_it_exits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = tmp_path / "release"
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0,1")
    monkeypatch.setenv("RELEASE_FILE", str(release))
    repo, config = _local_e2e_repo(
        tmp_path,
        "#!/usr/bin/env python3\n"
        "import os, pathlib, time\n"
        "env = os.environ\n"
        "print('devices', env['CUDA_VISIBLE_DEVICES'], env['CUDA_DEVICE_ORDER'])\n"
        "deadline = time.monotonic() + 20\n"
        "while not pathlib.Path(env['RELEASE_FILE']).exists():\n"
        "    if time.monotonic() > deadline:\n"
        "        raise SystemExit(1)\n"
        "    time.sleep(0.05)\n"
        "print('score: 1')\n",
    )
    request_file = repo / "expctl" / "requests" / f"{EXAMPLE_ID}.toml"
    request_file.write_text(
        request_file.read_text(encoding="utf-8").replace(
            "[local.env]", "gpus = 1\n\n[local.env]"
        ),
        encoding="utf-8",
    )

    receipt = submit_request(
        repo,
        config,
        EXAMPLE_ID,
        dry_run=False,
        skip_node_check=False,
        worktree_root=None,
    )
    assert receipt["gpus"] == ["0"]
    with pytest.raises(ExpctlError, match=f"GPU 0 by {EXAMPLE_ID}"):
        core._claim_gpus(repo, "20260101-other", 2)

    release.touch()
    status = _await_terminal_status(repo, config, timeout=20)
    assert core._status_state(status) == "COMPLETED"
    assert status["gpus"] == ["0"]
    log = core.logs_request(repo, config, EXAMPLE_ID)["logs"][0]["content"]
    assert "devices 0 PCI_BUS_ID" in log
    deadline = time.monotonic() + 10
    while core._gpu_usage(["0", "1"]):
        if time.monotonic() >= deadline:
            pytest.fail("the finished job kept its GPU")
        time.sleep(0.05)
    claimed, locks = core._claim_gpus(repo, "20260101-other", 2)
    assert claimed == ["0", "1"]
    for descriptor in locks:
        os.close(descriptor)


@pytest.mark.skipif(os.name != "posix", reason="local execution is Linux-only")
def test_backend_local_gives_a_slurm_script_the_gpus_it_asks_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "4,5,6")
    repo, config = _local_slurm_e2e_repo(
        tmp_path,
        "#!/bin/bash\n"
        "#SBATCH -p example-partition\n"
        "#SBATCH --nodes=1\n"
        "#SBATCH --gres=gpu:2\n"
        "#SBATCH --array=0\n"
        "#SBATCH --output=logs/example-%A_%a.out\n"
        'echo "devices $CUDA_VISIBLE_DEVICES, $SLURM_GPUS_ON_NODE: $SLURM_JOB_GPUS"\n'
        'echo "gen_ppl: 1.5"\n',
    )

    preview = submit_request(
        repo,
        config,
        EXAMPLE_ID,
        dry_run=True,
        skip_node_check=False,
        worktree_root=None,
        backend="local",
    )
    assert preview["gpus"] == ["4", "5"]
    receipt = submit_request(
        repo,
        config,
        EXAMPLE_ID,
        dry_run=False,
        skip_node_check=False,
        worktree_root=None,
        backend="local",
    )
    assert receipt["gpus"] == ["4", "5"]
    status = _await_terminal_status(repo, config, timeout=30)
    assert core._status_state(status) == "COMPLETED"
    log = Path(receipt["worktree"]) / "logs" / f"example-{receipt['job_id']}_0.out"
    assert "devices 4,5, 2: 4,5" in log.read_text(encoding="utf-8")


def test_version_matches_pyproject() -> None:
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    with pyproject.open("rb") as handle:
        declared = tomllib.load(handle)["project"]["version"]

    assert __version__ == declared


def _symlinks_allowed(tmp_path: Path) -> bool:
    probe = tmp_path / "symlink-probe"
    try:
        probe.symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        return False
    probe.unlink()
    return True


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        text=True,
        capture_output=True,
    ).stdout.strip()


def test_reused_worktree_must_be_clean_and_from_the_same_repository(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "tracked.py").write_text("value = 1\n", encoding="utf-8")
    _git(repo, "add", "tracked.py")
    _git(
        repo,
        "-c",
        "user.name=expctl tests",
        "-c",
        "user.email=expctl@example.invalid",
        "commit",
        "-q",
        "-m",
        "initial",
    )
    commit = _git(repo, "rev-parse", "HEAD")
    worktree = tmp_path / "worktree"

    _ensure_worktree(repo, worktree, commit, allowed_untracked=("logs",))
    (worktree / "logs").mkdir()
    (worktree / "logs" / "job.out").write_text("ok", encoding="utf-8")
    _ensure_worktree(repo, worktree, commit, allowed_untracked=("logs",))

    (worktree / "tracked.py").write_text("value = 2\n", encoding="utf-8")
    with pytest.raises(ExpctlError, match="not clean"):
        _ensure_worktree(repo, worktree, commit, allowed_untracked=("logs",))


def test_output_dir_materialised_by_the_checkout_is_kept(tmp_path: Path) -> None:
    if not _symlinks_allowed(tmp_path):
        pytest.skip("symlinks not permitted here")
    repo, worktree = tmp_path / "repo", tmp_path / "wt"
    (repo / "data").mkdir(parents=True)
    (repo / "logs").mkdir()
    # Tracked log files put a real logs/ directory into every checkout.
    (worktree / "logs").mkdir(parents=True)
    (worktree / "logs" / "old-job.out").write_text("tracked", encoding="utf-8")
    config = Config(
        root="expctl",
        required_script_lines=(),
        max_total_nodes=0,
        shared_dirs=("data", "logs", "runs"),
        create_missing=("runs", "logs"),
        worktree_root="..",
    )

    status = _ensure_runtime_links(repo, config, worktree)

    assert status == {"data": "linked", "logs": "kept-checkout-dir", "runs": "linked"}
    assert (worktree / "data").is_symlink() and (worktree / "runs").is_symlink()
    assert (worktree / "logs" / "old-job.out").is_file()
    # Re-running is idempotent.
    assert _ensure_runtime_links(repo, config, worktree)["data"] == "already-linked"

    # An INPUT directory the checkout materialised is still an error: the job
    # would read the checkout's copy instead of the shared data.
    (worktree / "data").unlink()
    (worktree / "data").mkdir()
    with pytest.raises(ExpctlError, match="already exists"):
        _ensure_runtime_links(repo, config, worktree)


def _overview_config() -> Config:
    return Config(
        root="expctl",
        required_script_lines=(),
        max_total_nodes=0,
        shared_dirs=(),
        create_missing=(),
        worktree_root="..",
    )


def test_short_references_fall_back_to_the_full_id_when_ambiguous() -> None:
    assert core._short_references(
        [
            "20261001-lr-sweep",
            "20261002-lr-sweep",
            "20261003-lr-sweep-r2",
            "20261004-20261001-probe",
            "not-an-id",
        ]
    ) == {
        "20261001-lr-sweep": "20261001-lr-sweep",
        "20261002-lr-sweep": "20261002-lr-sweep",
        "20261003-lr-sweep-r2": "lr-sweep-r2",
        # A short name shaped like an ID would be read as that ID.
        "20261004-20261001-probe": "20261004-20261001-probe",
        "not-an-id": "not-an-id",
    }


def test_overview_orders_open_experiments_by_stage_with_their_next_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        {"id": "20261001-broken-receipt", "status": "invalid", "title": "bad"},
        {"id": "20261002-bad-commit", "status": "invalid", "title": "bad"},
        {"id": "20261003-done", "status": "reviewed", "title": "done"},
        {"id": "20261004-metric", "status": "collected", "title": "metric"},
        {"id": "20261005-stagger", "status": "COMPLETED", "title": "stagger"},
        {"id": "20261006-cancelled", "status": "CANCELLED by 42", "title": "c"},
        {"id": "20261007-array", "status": "MIXED", "title": "array"},
        {"id": "20261008-decoder", "status": "RUNNING", "title": "decoder"},
        {"id": "20261009-quiet", "status": "submitted", "title": "no squeue"},
        {"id": "20261010-elsewhere", "status": "UNKNOWN", "title": "other host"},
        {"id": "20261011-lost", "status": "submission_unknown", "title": "lost"},
        {"id": "20261012-probe", "status": "requested", "title": "probe"},
        {"id": "20261013-sweep", "status": "requested", "title": "sweep"},
    ]
    broken = tmp_path / "expctl" / "results" / "20261001-broken-receipt"
    broken.mkdir(parents=True)
    (broken / "receipt.json").write_text("{not json", encoding="utf-8")
    receipts = {
        "20261008-decoder": {"backend": "local", "hostname": "workstation"},
        "20261009-quiet": {"backend": "slurm"},
        "20261010-elsewhere": {
            "backend": "local",
            "hostname": "gpu-server",
            "submitted_by": "george",
            "submitted_at": "2026-10-10T08:00:00+00:00",
        },
    }
    for experiment_id, receipt in receipts.items():
        receipt_dir = tmp_path / "expctl" / "results" / experiment_id
        receipt_dir.mkdir(parents=True)
        (receipt_dir / "receipt.json").write_text(
            json.dumps({**receipt, "status": "submitted", "job_id": "42"}),
            encoding="utf-8",
        )
    seen: dict[str, Any] = {}

    def fake_list_requests(repo: Path, config: Config, **options: Any) -> list:
        seen.update(options)
        return rows

    monkeypatch.setattr(core, "list_requests", fake_list_requests)
    monkeypatch.setattr(core.socket, "gethostname", lambda: "workstation")
    monkeypatch.setattr(core.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(core, "_submission_place", lambda *args: None)
    monkeypatch.setattr(core, "_elapsed", lambda since: f"since {since:%H:%M}")

    result = core.overview(tmp_path, _overview_config())

    assert seen == {"sort_order": "oldest"}
    assert [
        (row["id"], row["stage"], row["next"]) for row in result["experiments"]
    ] == [
        ("20261012-probe", "submit", "expctl submit probe"),
        ("20261013-sweep", "submit", "expctl submit sweep"),
        ("20261007-array", "running", "expctl status array --watch"),
        ("20261008-decoder", "running", "expctl status decoder --watch"),
        ("20261009-quiet", "running", "expctl status quiet"),
        ("20261005-stagger", "collect", "expctl collect stagger"),
        ("20261006-cancelled", "collect", "expctl collect cancelled"),
        (
            "20261010-elsewhere",
            "elsewhere",
            "george submitted job 42 since 08:00 ago; check it on gpu-server",
        ),
        ("20261004-metric", "report", "expctl report metric"),
        (
            "20261001-broken-receipt",
            "attention",
            "Inspect expctl/results/20261001-broken-receipt/receipt.json",
        ),
        ("20261002-bad-commit", "attention", "expctl validate bad-commit"),
        ("20261011-lost", "attention", "expctl status lost"),
    ]
    assert result["experiments"][0]["title"] == "probe"
    assert result["batch"] == ["expctl run"]
    assert result["reviewed"] == 1 and result["total"] == len(rows)

    human = core._render_overview(result)
    assert human.startswith("OPEN EXPERIMENTS\n")
    assert "EXPERIMENT ID" in human and "NEXT" in human
    assert "Submit, wait, collect, and push, all at once: expctl run" in human
    assert "1 reviewed experiment not shown" in human
    assert human.endswith("expctl --help")


def test_overview_sends_slurm_jobs_to_the_cluster_from_a_host_without_slurm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rows = [
        {"id": "20261001-sweep", "status": "submitted", "title": "sweep"},
        {"id": "20261002-probe", "status": "cancel_requested", "title": "probe"},
        {"id": "20261003-lost", "status": "submission_unknown", "title": "lost"},
    ]
    for row in rows:
        receipt_dir = tmp_path / "expctl" / "results" / row["id"]
        receipt_dir.mkdir(parents=True)
        # Receipts written before the local backend existed carry no backend.
        (receipt_dir / "receipt.json").write_text(
            json.dumps({"status": row["status"], "job_id": "42"}), encoding="utf-8"
        )
    monkeypatch.setattr(core, "list_requests", lambda *args, **options: rows)
    monkeypatch.setattr(core.shutil, "which", lambda name: None)

    result = core.overview(tmp_path, _overview_config())

    assert [
        (row["id"], row["stage"], row["next"]) for row in result["experiments"]
    ] == [
        (
            "20261001-sweep",
            "elsewhere",
            "Submitted as job 42; check it on the cluster",
        ),
        (
            "20261002-probe",
            "elsewhere",
            "Submitted as job 42; check it on the cluster",
        ),
        # A submission without a job ID needs a person wherever it is.
        ("20261003-lost", "attention", "expctl status lost"),
    ]


def test_overview_points_to_new_when_nothing_is_open() -> None:
    empty = {"experiments": [], "batch": [], "reviewed": 0, "total": 0}
    assert "No experiment requests yet." in core._render_overview(empty)
    assert "expctl new <name>" in core._render_overview(empty)

    done = {"experiments": [], "batch": [], "reviewed": 3, "total": 3}
    assert "every experiment is reviewed" in core._render_overview(done)
    assert "Start another with: expctl new" in core._render_overview(done)


def test_bare_expctl_prints_the_overview_on_a_tty_and_json_otherwise(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rows = [{"id": EXAMPLE_ID, "status": "requested", "title": "Example sweep"}]
    monkeypatch.setattr(core, "find_repo_root", lambda: tmp_path)
    monkeypatch.setattr(core, "load_config", lambda repo: _overview_config())
    monkeypatch.setattr(core, "list_requests", lambda *args, **options: rows)
    monkeypatch.setattr(core, "_submission_place", lambda *args: None)

    monkeypatch.setattr(core.sys.stdout, "isatty", lambda: True)
    assert core.main([]) == 0
    human = capsys.readouterr().out
    assert "OPEN EXPERIMENTS" in human
    assert "expctl submit example" in human

    monkeypatch.setattr(core.sys.stdout, "isatty", lambda: False)
    assert core.main([]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["experiments"][0]["next"] == "expctl submit example"


def test_bare_expctl_outside_a_repository_shows_the_grouped_help(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(core, "find_repo_root", lambda: tmp_path)

    assert core.main([]) == 2
    captured = capsys.readouterr()
    assert "Everyday, in order:" in captured.out
    assert "expctl init" in captured.err


def test_help_groups_every_command_by_workflow_stage(
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = core._parser()
    grouped = [name for _, names in core.COMMAND_GROUPS for name in names]
    subcommands = next(
        action
        for action in parser._actions
        if isinstance(action, core.argparse._SubParsersAction)
    ).choices
    assert sorted(grouped) == sorted(subcommands)
    assert grouped[:3] == ["new", "run", "report"]

    with pytest.raises(SystemExit):
        parser.parse_args(["--help"])
    help_text = capsys.readouterr().out
    assert "usage: expctl [-h] [--version] [COMMAND ...]" in help_text
    assert "Other:" not in help_text
    for title, names in core.COMMAND_GROUPS:
        assert f"{title}:" in help_text
        assert all(f"\n  {name} " in help_text for name in names)
    assert "expctl COMMAND --help" in help_text
    assert "@ names the newest" in help_text

    with pytest.raises(SystemExit):
        parser.parse_args(["submit", "--help"])
    assert "Start one request, or every request without a receipt." in (
        capsys.readouterr().out
    )


def test_command_listing_keeps_an_ungrouped_command_visible() -> None:
    listing = core._command_listing(
        {"new": "create a request", "frobnicate": "something new"}, 79
    )
    assert "Everyday, in order:\n  new" in listing
    assert "Other:\n  frobnicate" in listing


def _write_report(repo: Path, experiment_id: str) -> None:
    directory = repo / "expctl" / "results" / experiment_id
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "report.md").write_text("# Conclusion\n", encoding="utf-8")


def test_patterns_select_the_requests_a_command_can_act_on(tmp_path: Path) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    for name in ("e86-prep", "e86-eval-s0", "e86-eval-s1", "e87-prep"):
        _write_pinned_request(repo, f"20261127-{name}", ZERO_COMMIT)
    _collected_receipt(repo, "20261127-e86-prep")
    _fake_receipt(repo, "20261127-e86-eval-s0")

    def select(command: str, *references: str) -> tuple[list[str], list[str]]:
        return core.select_experiment_ids(
            repo, config, list(references), command=command
        )

    # A pattern matches the short name or the whole ID, in any case.
    everything = [
        "20261127-e86-eval-s0",
        "20261127-e86-eval-s1",
        "20261127-e86-prep",
    ]
    assert select("status", "e86-*")[0] == everything
    assert select("validate", "20261127-E86*")[0] == everything
    skipped = (
        "skipped 2 not waiting to be submitted: 20261127-e86-eval-s0, 20261127-e86-prep"
    )
    assert select("submit", "e86-*") == (
        ["20261127-e86-eval-s1"],
        [f"e86-* -> 1 request; {skipped}"],
    )
    assert select("collect", "e86-*")[0] == ["20261127-e86-eval-s0"]
    assert select("close", "e86-*")[0] == everything
    assert select("reopen", "e86-*")[0] == []

    # Named requests are never left out, keep their order, and count once.
    assert select("submit", "e87-prep", "e86-prep", "e8*") == (
        ["20261127-e87-prep", "20261127-e86-prep", "20261127-e86-eval-s1"],
        [
            "e87-prep -> 20261127-e87-prep",
            "e86-prep -> 20261127-e86-prep",
            f"e8* -> 2 requests; {skipped}",
        ],
    )
    with pytest.raises(ExpctlError, match="no experiment request matches 'e99-"):
        select("submit", "e99-*")
    with pytest.raises(ExpctlError, match=r"'\*e86-eval\*' to take them all"):
        select("submit", "e86-eval")


def test_submit_and_collect_take_several_requests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _example_repo(tmp_path)
    monkeypatch.setattr(core, "find_repo_root", lambda: repo)
    for name in ("sweep-a", "sweep-b", "probe"):
        _write_pinned_request(repo, f"20260102-{name}", ZERO_COMMIT)
    submitted: list[str] = []

    def fake_submit(
        _repo: Path, _config: Config, experiment_id: str, **kwargs: Any
    ) -> dict[str, Any]:
        submitted.append(experiment_id)
        return {"experiment_id": experiment_id, "command": ["sbatch"]}

    monkeypatch.setattr(core, "submit_request", fake_submit)
    assert core.main(["submit", "probe", "sweep-*", "--json"]) == 0
    captured = capsys.readouterr()
    assert submitted == ["20260102-probe", "20260102-sweep-a", "20260102-sweep-b"]
    assert json.loads(captured.out)["requested"] == submitted
    assert "expctl: sweep-* -> 2 requests\n" in captured.err

    # The suggested command repeats the selection instead of widening it.
    monkeypatch.setattr(core.sys.stdout, "isatty", lambda: True)
    assert core.main(["submit", "sweep-*", "--dry-run"]) == 0
    assert "expctl submit 'sweep-*'" in capsys.readouterr().out
    monkeypatch.setattr(core.sys.stdout, "isatty", lambda: False)

    _fake_receipt(repo, "20260102-sweep-a")
    _collected_receipt(repo, "20260102-sweep-b")
    collected: list[str] = []

    def fake_collect(
        _repo: Path, _config: Config, experiment_id: str, **kwargs: Any
    ) -> dict[str, Any]:
        collected.append(experiment_id)
        raise core.ExpctlNotReady("job 123 is still in the queue")

    monkeypatch.setattr(core, "collect_request", fake_collect)
    assert core.main(["collect", "sweep-*"]) == 0
    assert collected == ["20260102-sweep-a"]
    assert json.loads(capsys.readouterr().out)["pending"][0]["experiment_id"] == (
        "20260102-sweep-a"
    )

    # A pattern that leaves nothing to do is not an error.
    assert core.main(["submit", "sweep-*"]) == 0
    assert json.loads(capsys.readouterr().out)["requested"] == []


def test_validate_takes_several_requests(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _pinned_repo(tmp_path)
    (repo / "scripts").mkdir()
    (repo / "scripts" / "sweep.slurm").write_text(
        "#!/bin/bash\n#SBATCH -p example-partition\n#SBATCH --nodes=2\n",
        encoding="utf-8",
    )
    commit = _commit_all(repo, "add sweep script")
    _write_pinned_request(repo, "20260101-good", commit)
    _write_pinned_request(repo, "20260102-bad", commit, script="nope.slurm")
    _write_pinned_request(repo, "20260103-other", commit, script="nope.slurm")
    monkeypatch.setattr(core, "find_repo_root", lambda: repo)

    assert core.main(["validate", "good", "bad"]) == 2
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["checked"] == ["20260101-good", "20260102-bad"]
    assert [item["experiment_id"] for item in payload["invalid"]] == ["20260102-bad"]
    assert "error: 1 of 2 requests are invalid" in captured.err
    assert core.main(["validate", "g*"]) == 0
    assert json.loads(capsys.readouterr().out)["checked"] == ["20260101-good"]


def test_status_of_several_requests_uses_one_scheduler_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _example_repo(tmp_path)
    monkeypatch.setattr(core, "find_repo_root", lambda: repo)
    monkeypatch.setattr(core.shutil, "which", lambda name: f"/usr/bin/{name}")
    for number, name in enumerate(("sweep-a", "sweep-b", "sweep-c"), start=1):
        experiment_id = f"20260102-{name}"
        _write_pinned_request(repo, experiment_id, ZERO_COMMIT)
        receipt = _fake_receipt(repo, experiment_id)
        payload = json.loads(receipt.read_text(encoding="utf-8"))
        receipt.write_text(
            json.dumps({**payload, "job_id": str(number)}), encoding="utf-8"
        )
    _collected_receipt(repo, EXAMPLE_ID)
    _write_report(repo, EXAMPLE_ID)
    answers = iter(
        [
            {"1": "RUNNING", "2": "COMPLETED", "3": "PENDING"},
            {"1": "COMPLETED", "2": "COMPLETED", "3": "RUNNING"},
            {"1": "COMPLETED", "2": "COMPLETED", "3": "FAILED"},
        ]
    )
    queries: list[list[str]] = []

    def fake_statuses(_repo: Path, job_ids: list[str]) -> tuple[dict[str, str], None]:
        queries.append(job_ids)
        return next(answers), None

    monkeypatch.setattr(core, "_live_scheduler_statuses", fake_statuses)
    sleeps: list[float] = []
    monkeypatch.setattr(core.time, "sleep", sleeps.append)

    assert core.main(["status", "sweep-*", "example", "--watch", "30"]) == 0
    snapshots = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert queries == [["1", "2", "3"]] * 3
    assert sleeps == [30.0, 30.0]
    assert [
        (row["id"], row["stage"], row["next"]) for row in snapshots[0]["experiments"]
    ] == [
        ("20260102-sweep-a", "running", "expctl status sweep-a --watch"),
        ("20260102-sweep-b", "collect", "expctl collect sweep-b"),
        ("20260102-sweep-c", "running", "expctl status sweep-c --watch"),
        (EXAMPLE_ID, "done", ""),
    ]
    assert snapshots[-1]["experiments"][2]["status"] == "FAILED"
    human = core._render_status_rows(snapshots[-1])
    assert "JOB ID" in human and "expctl collect sweep-c" in human

    assert core.main(["status", EXAMPLE_ID, "20260109-missing"]) == 2
    assert "request not found" in capsys.readouterr().err


def test_pin_moves_only_unsubmitted_requests_to_head(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = _pinned_repo(tmp_path)
    monkeypatch.setattr(core, "find_repo_root", lambda: repo)
    old = _commit_all(repo, "add the policy")
    for name in ("a", "b", "sent"):
        _write_pinned_request(repo, f"20260102-sweep-{name}", old)
    requests = repo / "expctl" / "requests"
    # A pin placeholder, CRLF, a comment, and look-alike lines in a string.
    odd = requests / "20260102-sweep-b.toml"
    odd_text = (
        odd.read_text(encoding="utf-8")
        .replace(f'commit = "{old}"', "commit = 'HEAD'  # locked before the run")
        .replace('"Validation passes."', '"""\ncommit = "kept"\n"""')
        .replace("\n", "\r\n")
    )
    odd.write_bytes(odd_text.encode("utf-8"))
    _fake_receipt(repo, "20260102-sweep-sent")
    _commit_all(repo, "add the requests")
    (repo / "train.py").write_text("print(1)\n", encoding="utf-8")

    # Uncommitted code is refused, edited requests are not.
    odd.write_bytes(odd_text.replace("Example sweep", "New title").encode("utf-8"))
    assert core.main(["pin", "sweep-*"]) == 2
    error = capsys.readouterr().err
    assert "train.py" in error and "sweep-b" not in error
    head = _commit_all(repo, "add training code")
    odd.write_bytes(odd_text.encode("utf-8"))

    assert core.main(["pin", "sweep-*"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["commit"] == head and payload["failed"] == []
    assert [item["previous_commit"] for item in payload["pinned"]] == [old, "HEAD"]
    assert "skipped 1 not waiting to be submitted: 20260102-sweep-sent" in captured.err
    branch = _git(repo, "symbolic-ref", "--short", "HEAD")
    assert odd.read_bytes().decode("utf-8") == odd_text.replace(
        "commit = 'HEAD'", f'commit = "{head}"'
    ).replace('branch = "main"', f'branch = "{branch}"')
    assert old in (requests / "20260102-sweep-sent.toml").read_text(encoding="utf-8")

    # Naming a submitted request is an error, and pinning again changes nothing.
    assert core.main(["pin", "sweep-sent"]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "already submitted" in captured.err
    assert "expctl new <name> --from 20260102-sweep-sent" in captured.err
    config = load_config(repo)
    again = core.pin_requests(repo, config, ["20260102-sweep-a"])
    assert again["pinned"][0]["changed"] is False
    assert "unchanged" in core._render_pin_result(again, selection=["sweep-a"])


def test_pin_leaves_a_request_it_cannot_edit_safely(tmp_path: Path) -> None:
    repo = _pinned_repo(tmp_path)
    commit = _commit_all(repo, "add the policy")
    config = load_config(repo)
    path = repo / "expctl" / "requests" / "20260102-inline.toml"
    text = EXAMPLE_REQUEST.replace(EXAMPLE_ID, "20260102-inline")
    code = text[text.index("[code]") : text.index("[slurm]")]
    inline = f'code = {{branch = "main", commit = "{ZERO_COMMIT}", worktree = "w"}}\n'
    path.write_text(inline + text.replace(code, ""), encoding="utf-8")

    result = core.pin_requests(repo, config, ["20260102-inline"])

    assert result["pinned"] == []
    assert "edit it by hand" in result["failed"][0]["error"]
    assert commit not in path.read_text(encoding="utf-8")


def test_close_ends_an_experiment_and_undo_reopens_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # `commit = "HEAD"` never was a valid request, so it can only be closed.
    repo = _example_repo(tmp_path, EXAMPLE_REQUEST.replace(ZERO_COMMIT, "HEAD"))
    config = load_config(repo)
    monkeypatch.setattr(core, "find_repo_root", lambda: repo)
    _write_pinned_request(repo, "20260102-metric", ZERO_COMMIT)
    _collected_receipt(repo, "20260102-metric")
    assert core.main(["validate", "--all"]) == 2
    capsys.readouterr()

    with pytest.raises(SystemExit):
        core.main(["close", "example"])
    capsys.readouterr()
    assert core.main(["close", "example", "--reason", "  "]) == 2
    assert "non-empty --reason" in capsys.readouterr().err
    assert core.main(["close", "*", "--reason", "换成新的方案"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [(item["experiment_id"], item["status"]) for item in payload["closed"]] == [
        (EXAMPLE_ID, "requested"),
        ("20260102-metric", "collected"),
    ]
    record_text = core.closure_path(repo, config, EXAMPLE_ID).read_text("utf-8")
    assert "换成新的方案" in record_text
    assert json.loads(record_text)["closed_by"]

    rows = core.list_requests(repo, config)
    assert [(row["status"], row["title"]) for row in rows] == [
        ("closed", "Example sweep"),
        ("closed", "Example sweep"),
    ]
    validation = core.validate_requests(repo, config)
    assert validation["invalid"] == []
    assert validation["closed"] == [EXAMPLE_ID, "20260102-metric"]
    assert core._render_validate_batch_result(validation).startswith(
        "VALIDATED 2 REQUESTS: 0 VALID, 0 INVALID, 2 CLOSED\n"
    )
    result = core.overview(repo, config)
    assert result["experiments"] == [] and result["closed"] == 2
    assert "every experiment is closed." in core._render_overview(result)
    assert core.requested_experiment_ids(repo, config) == []

    assert core.main(["close", "example", "--reason", "again"]) == 2
    captured = capsys.readouterr()
    assert captured.out == "" and "already closed" in captured.err
    state = core._stored_request_state(repo, config, "20260102-metric")
    assert state["closed_reason"] == "换成新的方案"
    assert core._status_state(status_request(repo, config, "20260102-metric")) == (
        "CLOSED"
    )

    assert core.main(["close", "*", "--undo"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert [item["status"] for item in payload["reopened"]] == [
        "requested",
        "collected",
    ]
    assert not core.result_dir(repo, config, EXAMPLE_ID).exists()
    assert core.main(["close", "example", "--undo"]) == 2
    assert "is not closed" in capsys.readouterr().err


def test_closed_requests_are_neither_submitted_nor_collected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    _disable_collection_lock(monkeypatch)
    monkeypatch.setattr(core, "_validate_request_git", lambda *args, **kwargs: 4)
    core.close_requests(repo, config, [EXAMPLE_ID], reason="superseded")

    with pytest.raises(ExpctlError, match=r"closed \(superseded\).*--undo"):
        submit_request(
            repo,
            config,
            EXAMPLE_ID,
            dry_run=True,
            skip_node_check=False,
            worktree_root=None,
        )
    with pytest.raises(ExpctlError, match="closed"):
        status_request(repo, config, EXAMPLE_ID)
    pinned = core._pattern_applies(repo, config, "pin", EXAMPLE_ID)
    assert pinned is False

    core.reopen_requests(repo, config, [EXAMPLE_ID])
    _collectable_receipt(repo, tmp_path / "worktree")
    monkeypatch.setattr(core, "_queue_status", lambda *args: [])
    monkeypatch.setattr(
        core, "_scheduler_status", lambda *args: {"state": "FAILED", "jobs": []}
    )
    closed = core.close_requests(repo, config, [EXAMPLE_ID], reason="lost cause")
    assert closed["closed"][0]["status"] == "FAILED"
    assert "results were not collected" in closed["closed"][0]["warning"]
    assert core.uncollected_experiment_ids(repo, config) == []
    with pytest.raises(ExpctlError, match=r"closed \(lost cause\)"):
        core.collect_request(repo, config, EXAMPLE_ID)


def test_close_refuses_a_running_job_and_warns_about_one_it_cannot_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    for name in ("elsewhere", "lost", "broken"):
        _write_pinned_request(repo, f"20260102-{name}", ZERO_COMMIT)
    _fake_receipt(repo, EXAMPLE_ID)
    _fake_receipt(repo, "20260102-elsewhere").write_text(
        json.dumps(
            {
                "backend": "local",
                "hostname": "retired-vm",
                "job_id": "local-1",
                "status": "submitted",
            }
        ),
        encoding="utf-8",
    )
    _submitted_receipt(repo, "20260102-lost", worktree=tmp_path, job_id=None)
    _fake_receipt(repo, "20260102-broken").write_text("{", encoding="utf-8")
    monkeypatch.setattr(
        core,
        "_queue_status",
        lambda *args: [{"job": "123", "state": "RUNNING", "reason": "None"}],
    )

    result = core.close_requests(
        repo,
        config,
        [EXAMPLE_ID, "20260102-elsewhere", "20260102-lost", "20260102-broken"],
        reason="machine is gone",
    )

    assert [item["experiment_id"] for item in result["failed"]] == [EXAMPLE_ID]
    assert f"expctl cancel {EXAMPLE_ID}" in result["failed"][0]["error"]
    warnings = {item["experiment_id"]: item["warning"] for item in result["closed"]}
    assert "retired-vm" in warnings["20260102-elsewhere"]
    assert "no job ID" in warnings["20260102-lost"]
    assert "cannot be read" in warnings["20260102-broken"]
    human = core._render_close_result(result, selection=["*"])
    assert human.startswith("CLOSED 3 OF 4 EXPERIMENTS\n")
    assert "expctl close '*' --undo" in human
    # The scheduler could not be asked, which is not the same as running.
    monkeypatch.setattr(
        core,
        "_queue_status",
        lambda *args: (_ for _ in ()).throw(ExpctlError("no squeue")),
    )
    monkeypatch.setattr(
        core,
        "_scheduler_status",
        lambda *args: (_ for _ in ()).throw(ExpctlError("no sacct")),
    )
    result = core.close_requests(repo, config, [EXAMPLE_ID], reason="account expired")
    assert "could not be checked" in result["closed"][0]["warning"]


def test_a_closed_experiment_releases_a_worktree_it_cannot_be_checked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    worktree = tmp_path / "shared-worktree"
    receipt = _submitted_receipt(
        repo, EXAMPLE_ID, worktree=worktree.resolve(), job_id="local-1"
    )
    payload = json.loads(receipt.read_text(encoding="utf-8"))
    payload.update(backend="local", hostname="retired-vm")
    receipt.write_text(json.dumps(payload), encoding="utf-8")

    def check() -> None:
        core._check_worktree_available(repo, config, worktree, "20260102-rerun")

    def claims() -> list[str]:
        return core._other_uncollected_worktree_claims(
            repo, config, worktree, "20260102-rerun"
        )

    with pytest.raises(ExpctlError, match="retired-vm"):
        check()
    assert claims() == [EXAMPLE_ID]

    core.close_requests(repo, config, [EXAMPLE_ID], reason="machine is gone")
    check()
    assert claims() == []

    # A job that can be checked from here still holds it while it runs.
    monkeypatch.setattr(core, "_local_host_error", lambda receipt: None)
    monkeypatch.setattr(core, "_local_process_running", lambda *args: True)
    with pytest.raises(ExpctlError, match="still used by"):
        check()


def test_a_report_without_a_receipt_marks_a_run_outside_expctl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path)
    config = load_config(repo)
    monkeypatch.setattr(core, "_validate_request_git", lambda *args, **kwargs: 4)
    _write_report(repo, EXAMPLE_ID)

    assert [row["status"] for row in core.list_requests(repo, config)] == ["reviewed"]
    assert core.overview(repo, config)["experiments"] == []
    assert core.requested_experiment_ids(repo, config) == []
    assert core.validate_requests(repo, config)["submitted"] == [EXAMPLE_ID]
    for dry_run in (True, False):
        with pytest.raises(ExpctlError, match="run without expctl"):
            submit_request(
                repo,
                config,
                EXAMPLE_ID,
                dry_run=dry_run,
                skip_node_check=False,
                worktree_root=None,
            )
    assert not (core.result_dir(repo, config, EXAMPLE_ID) / "receipt.json").exists()

    rerun = rerun_request(repo, config, EXAMPLE_ID)
    assert rerun["experiment_id"] == f"{EXAMPLE_ID}-r2"
    assert core.requested_experiment_ids(repo, config) == [f"{EXAMPLE_ID}-r2"]


def test_report_required_decides_whether_collected_is_finished(tmp_path: Path) -> None:
    repo = _example_repo(tmp_path)
    _collected_receipt(repo, EXAMPLE_ID)
    result = core.overview(repo, load_config(repo))
    assert [row["stage"] for row in result["experiments"]] == ["report"]

    policy = repo / "expctl.toml"
    text = policy.read_text(encoding="utf-8")
    policy.write_text(text + "\n[report]\nrequired = false\n", encoding="utf-8")
    config = load_config(repo)
    result = core.overview(repo, config)
    assert result["experiments"] == [] and result["collected"] == 1
    assert "every experiment is collected." in core._render_overview(result)
    assert "every experiment is reviewed, closed or collected." in (
        core._render_overview({**result, "reviewed": 2, "closed": 1})
    )
    assert core._pattern_applies(repo, config, "close", EXAMPLE_ID) is False
    mixed = {**result, "experiments": [{"id": "a", "status": "b", "next": "c"}]}
    assert "1 closed, 1 collected experiments not shown: expctl list --status" in (
        core._render_overview({**mixed, "closed": 1})
    )

    policy.write_text(text + '\n[report]\nrequired = "no"\n', encoding="utf-8")
    with pytest.raises(ExpctlError, match="report.required must be true or false"):
        load_config(repo)


@pytest.fixture(scope="session")
def handoff_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A remote with one request, and an author's and a runner's clone of it.

    Built once and copied by each test, because starting Git dozens of times
    per test is slow on Windows. The remote URL is relative for that reason.
    """
    template = tmp_path_factory.mktemp("handoff")
    remote = template / "remote.git"
    remote.mkdir()
    _git(remote, "init", "-q", "--bare", "-b", "main")
    for name in ("author", "runner"):
        clone = template / name
        clone.mkdir()
        _git(clone, "init", "-q", "-b", "main")
        with (clone / ".git" / "config").open("a", encoding="utf-8") as handle:
            handle.write(
                f"[user]\n\tname = {name}\n\temail = {name}@example.invalid\n"
                "[core]\n\tautocrlf = false\n"
                '[remote "origin"]\n\turl = ../remote.git\n'
                "\tfetch = +refs/heads/*:refs/remotes/origin/*\n"
            )
    author, runner = template / "author", template / "runner"
    config_text = EXAMPLE_CONFIG + "\n[git]\npush_results = true\n"
    (author / "expctl.toml").write_text(config_text, encoding="utf-8")
    (author / "train.py").write_text("value = 1\n", encoding="utf-8")
    (author / "expctl" / "requests").mkdir(parents=True)
    _write_pinned_request(author, EXAMPLE_ID, ZERO_COMMIT)
    _commit_all(author, "request")
    _git(author, "push", "-q", "-u", "origin", "main")
    _git(runner, "fetch", "-q", "origin")
    _git(runner, "checkout", "-q", "-b", "main", "--track", "origin/main")
    return template


@pytest.fixture
def handoff(tmp_path: Path, handoff_template: Path) -> tuple[Path, Path]:
    for name in ("remote.git", "author", "runner"):
        shutil.copytree(handoff_template / name, tmp_path / name)
    return tmp_path / "author", tmp_path / "runner"


def _record(repo: Path, experiment_id: str, **fields: Any) -> Path:
    directory = repo / "expctl" / "results" / experiment_id
    directory.mkdir(parents=True, exist_ok=True)
    receipt = {
        "status": "submitted",
        "job_id": "42",
        "submission_attempt_id": f"attempt-{experiment_id}",
        **fields,
    }
    (directory / "receipt.json").write_text(json.dumps(receipt), encoding="utf-8")
    return directory


def _author_pushes(author: Path, name: str, content: str) -> None:
    (author / name).write_text(content, encoding="utf-8")
    _commit_all(author, f"change {name}")
    _git(author, "push", "-q", "origin", "main")


@pytest.fixture
def push_lock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(core, "fcntl", object())
    monkeypatch.setattr(
        core, "_git_metadata_lock", lambda *args: core.contextlib.nullcontext()
    )


def _push(repo: Path, *ids: str, action: str = "submit") -> dict[str, Any] | None:
    return core.push_results(repo, load_config(repo), list(ids), action=action)


def _show_files(repo: Path, commit: str) -> list[str]:
    return _git(repo, "show", "--format=", "--name-only", "-m", commit).splitlines()


def test_push_results_sends_only_recorded_files(
    tmp_path: Path, handoff: tuple[Path, Path], push_lock: None
) -> None:
    _, runner = handoff
    directory = _record(runner, EXAMPLE_ID)
    (directory / "logs").mkdir()
    (directory / "logs" / "a.out").write_text("loss 1\n", encoding="utf-8")
    (directory / "report.md").write_text("draft", encoding="utf-8")
    _record(runner, "20260102-other")
    (runner / "train.py").write_text("value = 2\n", encoding="utf-8")
    (runner / "staged.py").write_text("x = 1\n", encoding="utf-8")
    _git(runner, "add", "staged.py")

    result = _push(runner, EXAMPLE_ID)

    assert result is not None
    assert result["pushed"] == [EXAMPLE_ID] and result["upstream"] == "origin/main"
    head = _git(runner, "rev-parse", "HEAD")
    assert head == result["commit"]
    assert head == _git(tmp_path / "remote.git", "rev-parse", "main")
    prefix = f"expctl/results/{EXAMPLE_ID}"
    assert _show_files(runner, head) == [
        f"{prefix}/logs/a.out",
        f"{prefix}/receipt.json",
    ]
    assert _git(runner, "log", "-1", "--format=%an|%B").strip() == (
        f"runner|expctl: submit {EXAMPLE_ID}"
    )
    # Everything else is as the runner left it.
    assert _git(runner, "status", "--porcelain", "-uall").splitlines() == [
        "A  staged.py",
        " M train.py",
        f"?? {prefix}/report.md",
        "?? expctl/results/20260102-other/receipt.json",
    ]
    # Nothing new, so nothing to push and no empty commit.
    assert _push(runner, EXAMPLE_ID) is None


def _pulled(runner: Path, mode: str) -> Path:
    """A copy of the runner's checkout after `git pull` in this mode."""
    copy = runner.parent / f"runner{mode}"
    shutil.copytree(runner, copy)
    _git(copy, "pull", "-q", "--no-edit", mode)
    return copy


def test_push_results_from_a_checkout_that_is_behind(
    handoff: tuple[Path, Path], push_lock: None
) -> None:
    author, runner = handoff
    _author_pushes(author, "train.py", "value = 2\n")
    _record(runner, EXAMPLE_ID)

    result = _push(runner, EXAMPLE_ID)

    assert result is not None and "checkout_error" not in result
    # The code in the runner's checkout must not change under a command.
    assert (runner / "train.py").read_text(encoding="utf-8") == "value = 1\n"
    assert _git(runner, "status", "--porcelain") == ""
    assert _git(author, "pull", "-q", "--ff-only") == ""
    assert (author / "expctl" / "results" / EXAMPLE_ID / "receipt.json").is_file()
    assert (author / "train.py").read_text(encoding="utf-8") == "value = 2\n"

    for mode in ("--ff-only", "--rebase", "--no-rebase"):
        copy = _pulled(runner, mode)
        assert (copy / "train.py").read_text(encoding="utf-8") == "value = 2\n"
        assert _git(copy, "rev-parse", "HEAD") == result["commit"]


def test_push_results_keeps_other_unpushed_commits_local(
    handoff: tuple[Path, Path], push_lock: None
) -> None:
    author, runner = handoff
    (runner / "private.txt").write_text("not yet\n", encoding="utf-8")
    _commit_all(runner, "local work")
    _author_pushes(author, "train.py", "value = 2\n")
    directory = _record(runner, EXAMPLE_ID)

    assert _push(runner, EXAMPLE_ID) is not None
    _record(runner, EXAMPLE_ID, status="collected")
    (directory / "metrics.json").write_text("{}", encoding="utf-8")
    assert _push(runner, EXAMPLE_ID, action="collect") is not None

    _git(author, "pull", "-q", "--ff-only")
    assert not (author / "private.txt").exists()
    shared = author / "expctl" / "results" / EXAMPLE_ID / "receipt.json"
    assert json.loads(shared.read_text(encoding="utf-8"))["status"] == "collected"
    assert _git(runner, "status", "--porcelain") == ""
    for mode in ("--rebase", "--no-rebase"):
        copy = _pulled(runner, mode)
        assert (copy / "private.txt").is_file()
        assert (copy / "train.py").read_text(encoding="utf-8") == "value = 2\n"


def test_push_results_retries_when_someone_pushes_first(
    handoff: tuple[Path, Path], push_lock: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    author, runner = handoff
    _record(runner, EXAMPLE_ID)
    fetch, fetches = core._fetch_upstream, []

    def fetch_then_lose_the_race(
        repo: Path, upstream: core.Upstream, **options: Any
    ) -> str:
        base = fetch(repo, upstream)
        if not fetches:
            _author_pushes(author, "train.py", "value = 2\n")
        fetches.append(base)
        return base

    monkeypatch.setattr(core, "_fetch_upstream", fetch_then_lose_the_race)

    result = _push(runner, EXAMPLE_ID)

    assert result is not None and len(fetches) == 2
    _git(author, "pull", "-q", "--ff-only")
    assert _git(author, "rev-parse", "HEAD") == result["commit"]
    assert (author / "train.py").read_text(encoding="utf-8") == "value = 2\n"


def test_push_results_never_replaces_the_receipt_of_another_submission(
    handoff: tuple[Path, Path], push_lock: None, capsys: pytest.CaptureFixture[str]
) -> None:
    author, runner = handoff
    _record(
        author,
        EXAMPLE_ID,
        submission_attempt_id="theirs",
        submitted_by="george",
        job_id="7",
    )
    _commit_all(author, "Submit by hand")
    _git(author, "push", "-q", "origin", "main")
    _record(runner, EXAMPLE_ID)
    _record(runner, "20260102-other")

    core._report_push(
        runner,
        load_config(runner),
        [EXAMPLE_ID, "20260102-other"],
        action="submit",
    )

    err = capsys.readouterr().err
    assert "pushed the results of 20260102-other to origin/main" in err
    assert (
        f"warning: {EXAMPLE_ID} was not pushed: origin/main already has a receipt "
        "for another submission by george (job 7)"
    ) in err
    _git(author, "pull", "-q", "--ff-only")
    kept = author / "expctl" / "results" / EXAMPLE_ID / "receipt.json"
    assert json.loads(kept.read_text(encoding="utf-8"))["job_id"] == "7"
    assert (author / "expctl" / "results" / "20260102-other").is_dir()


def test_a_failed_push_is_included_in_the_next_one(
    tmp_path: Path,
    handoff: tuple[Path, Path],
    push_lock: None,
    capsys: pytest.CaptureFixture[str],
) -> None:
    author, runner = handoff
    config = load_config(runner)
    url = _git(runner, "remote", "get-url", "origin")
    head = _git(runner, "rev-parse", "HEAD")
    _record(runner, EXAMPLE_ID)
    _git(runner, "remote", "set-url", "origin", "../gone.git")

    core._report_push(runner, config, [EXAMPLE_ID], action="submit")

    err = capsys.readouterr().err
    assert "warning: results were recorded here but not pushed" in err
    assert "Do not submit an experiment again" in err
    assert _git(runner, "rev-parse", "HEAD") == head

    _git(runner, "remote", "set-url", "origin", url)
    _record(runner, "20260102-other")
    core._report_push(runner, config, ["20260102-other"], action="collect")

    assert "pushed the results of 2 experiments" in capsys.readouterr().err
    message = _git(runner, "log", "-1", "--format=%B").splitlines()
    assert message[0] == "expctl: collect 2 experiments"
    assert message[2:] == [EXAMPLE_ID, "20260102-other"]
    _git(author, "pull", "-q", "--ff-only")
    assert (author / "expctl" / "results" / EXAMPLE_ID / "receipt.json").is_file()
    assert _push(runner) is None


def test_a_push_the_remote_refuses_is_not_repeated(
    tmp_path: Path,
    handoff: tuple[Path, Path],
    push_lock: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, runner = handoff
    hook = tmp_path / "remote.git" / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho protected branch >&2\nexit 1\n", newline="\n")
    hook.chmod(0o755)
    _record(runner, EXAMPLE_ID)
    fetch, fetches = core._fetch_upstream, []
    monkeypatch.setattr(
        core,
        "_fetch_upstream",
        lambda *args, **options: fetches.append(1) or fetch(*args),
    )

    with pytest.raises(ExpctlError, match="protected branch"):
        _push(runner, EXAMPLE_ID)

    assert len(fetches) == 2


def test_push_results_needs_an_upstream_and_respects_gitignore(
    handoff: tuple[Path, Path], push_lock: None, capsys: pytest.CaptureFixture[str]
) -> None:
    author, runner = handoff
    _author_pushes(author, ".gitignore", "*.out\n")
    _git(runner, "pull", "-q", "--ff-only")
    directory = _record(runner, EXAMPLE_ID)
    (directory / "logs").mkdir()
    (directory / "logs" / "a.out").write_text("loss 1\n", encoding="utf-8")

    _git(runner, "checkout", "-q", "-b", "side")
    with pytest.raises(ExpctlError, match="git push -u origin side"):
        _push(runner, EXAMPLE_ID)
    _git(runner, "checkout", "-q", "--detach")
    with pytest.raises(ExpctlError, match="no branch is checked out"):
        _push(runner, EXAMPLE_ID)

    _git(runner, "checkout", "-q", "main")
    core._report_push(runner, load_config(runner), [EXAMPLE_ID], action="collect")

    err = capsys.readouterr().err
    assert ".gitignore kept these results from being pushed" in err
    assert f"expctl/results/{EXAMPLE_ID}/logs/a.out" in err
    assert _show_files(runner, "HEAD") == [f"expctl/results/{EXAMPLE_ID}/receipt.json"]


def test_submit_cancel_and_collect_push_what_they_record(
    handoff: tuple[Path, Path], push_lock: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, runner = handoff
    monkeypatch.chdir(runner)
    pushes: list[tuple[list[str], str]] = []
    monkeypatch.setattr(
        core,
        "push_results",
        lambda repo, config, ids, *, action: pushes.append((ids, action)),
    )
    monkeypatch.setattr(
        core,
        "submit_request",
        lambda repo, config, experiment_id, **options: {
            "experiment_id": experiment_id,
            "command": [],
        },
    )

    assert core.main(["submit", "example", "--dry-run"]) == 0
    assert core.main(["submit", "example", "--no-push"]) == 0
    assert pushes == []
    assert core.main(["submit", "example"]) == 0
    assert core.main(["submit", "--all"]) == 0
    assert core.main(["submit", "ex*"]) == 0
    assert pushes == [([EXAMPLE_ID], "submit")] * 3
    pushes.clear()

    def fail(*args: Any, **options: Any) -> None:
        raise ExpctlError("outcome is unknown")

    # A submission with an unknown outcome leaves a receipt worth sharing.
    monkeypatch.setattr(core, "submit_request", fail)
    assert core.main(["submit", "example"]) == 2
    _record(runner, EXAMPLE_ID)
    monkeypatch.setattr(core, "cancel_request", fail)
    assert core.main(["cancel", "example"]) == 2
    assert core.main(["collect", "--all"]) == 2
    assert pushes == [
        ([EXAMPLE_ID], "submit"),
        ([EXAMPLE_ID], "cancel"),
        ([EXAMPLE_ID], "collect"),
    ]


def test_a_failed_push_does_not_fail_the_submission(
    tmp_path: Path,
    handoff: tuple[Path, Path],
    push_lock: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, runner = handoff
    _git(runner, "remote", "set-url", "origin", "../gone.git")
    monkeypatch.chdir(runner)

    def submit(repo: Path, config: Config, experiment_id: str, **options: Any) -> dict:
        _record(repo, experiment_id)
        return {"experiment_id": experiment_id, "job_id": "42"}

    monkeypatch.setattr(core, "submit_request", submit)

    assert core.main(["submit", "example"]) == 0

    captured = capsys.readouterr()
    assert json.loads(captured.out)["job_id"] == "42"
    assert "not pushed" in captured.err


def test_results_are_not_pushed_unless_the_repository_asks(
    tmp_path: Path,
    handoff: tuple[Path, Path],
    push_lock: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, runner = handoff
    (runner / "expctl.toml").write_text(EXAMPLE_CONFIG, encoding="utf-8")
    assert not load_config(runner).push_results
    monkeypatch.chdir(runner)
    monkeypatch.setattr(
        core,
        "submit_request",
        lambda repo, config, experiment_id, **options: (
            _record(repo, experiment_id) and {"experiment_id": experiment_id}
        ),
    )

    assert core.main(["submit", "example"]) == 0
    assert _git(runner, "rev-parse", "HEAD") == _git(runner, "rev-parse", "@{u}")
    assert "?? expctl/results/" in _git(runner, "status", "--porcelain")

    config = runner / "expctl.toml"
    config.write_text(EXAMPLE_CONFIG + '\n[git]\npush_results = "yes"\n')
    with pytest.raises(ExpctlError, match="git.push_results must be true or false"):
        load_config(runner)


def test_doctor_checks_where_results_are_pushed(
    handoff: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, runner = handoff

    def entry() -> dict[str, Any]:
        checks = core.doctor_repo(runner)["checks"]
        return next(check for check in checks if check["name"] == "Result push")

    assert entry()["ok"] and entry()["detail"] == "to origin/main"
    _git(runner, "branch", "--unset-upstream")
    assert not entry()["ok"] and "git push -u origin main" in entry()["detail"]
    assert not entry()["required"]
    _git(runner, "branch", "-q", "--set-upstream-to=origin/main")
    _git(runner, "config", "user.useConfigOnly", "true")
    _git(runner, "config", "--unset", "user.email")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    for name in ("GIT_COMMITTER_EMAIL", "EMAIL"):
        monkeypatch.delenv(name, raising=False)
    assert not entry()["ok"] and "git config user.email" in entry()["detail"]


def test_run_gives_up_after_its_timeout(tmp_path: Path) -> None:
    with pytest.raises(ExpctlError, match="no answer within 0.2 s"):
        core._run(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            cwd=tmp_path,
            timeout=0.2,
        )


def test_overview_tells_the_author_what_the_runner_can_see(
    handoff: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    author, runner = handoff
    commit = _git(author, "rev-parse", "HEAD")
    monkeypatch.setattr(core, "_validate_request_git", lambda *args, **options: None)
    monkeypatch.setattr(core, "_elapsed", lambda since: "14 h")
    tools: set[str] = set()
    which = core.shutil.which
    monkeypatch.setattr(
        core.shutil,
        "which",
        lambda name: name if name in tools else which(name) if name == "git" else None,
    )
    _write_pinned_request(author, "20260102-pushed", commit)
    _commit_all(author, "second request")
    _git(author, "push", "-q", "origin", "main")
    _write_pinned_request(author, "20260103-committed", commit)
    _commit_all(author, "third request")
    _write_pinned_request(author, "20260104-draft", commit)

    def steps() -> dict[str, tuple[str, str]]:
        result = core.overview(author, load_config(author))
        return {
            row["id"][9:]: (row["stage"], row["next"]) for row in result["experiments"]
        }

    waiting = ("waiting", "Waiting to be submitted on the cluster, 14 h so far")
    assert steps() == {
        "draft": ("share", "Commit and push it; others cannot see this version yet"),
        "committed": ("share", "git push; others cannot see this version yet"),
        "example": waiting,
        "pushed": waiting,
    }

    # The runner's receipt is upstream but not pulled: do not wait any longer.
    _record(runner, EXAMPLE_ID, submitted_by="george")
    _commit_all(runner, "Submit example")
    _git(runner, "pull", "-q", "--rebase")
    _git(runner, "push", "-q", "origin", "main")
    _git(author, "fetch", "-q")
    assert steps()["example"] == ("pull", "git pull; origin/main has its receipt")
    human = core._render_overview(core.overview(author, load_config(author)))
    assert "origin/main has 1 commit that this checkout lacks: git pull" in human

    _git(author, "stash", "-q", "-u")
    _git(author, "pull", "-q", "--rebase")
    assert steps()["example"] == (
        "elsewhere",
        "george submitted job 42; check it on the cluster",
    )

    # Where the scheduler is, the same request is there to be submitted.
    tools.update({"sbatch", "squeue"})
    monkeypatch.setattr(core, "fcntl", object())
    assert steps()["pushed"] == ("submit", "expctl submit pushed")


def test_overview_rows_carry_the_facts_of_the_handoff(
    handoff: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    author, _ = handoff
    monkeypatch.setattr(core, "_validate_request_git", lambda *args, **options: None)
    config = load_config(author)

    result = core.overview(author, config)
    (waiting,) = result["experiments"]
    created = int(_git(author, "log", "-1", "--format=%ct"))
    assert dt.datetime.fromisoformat(waiting["requested_at"]).timestamp() == created
    assert result["root"] == "expctl"

    _record(
        author,
        EXAMPLE_ID,
        status="collected",
        submitted_by="george",
        submitted_at="2026-01-01T08:00:00+00:00",
        collection={
            "collected_at": "2026-01-02T08:00:00+00:00",
            "scheduler": {"state": "FAILED"},
        },
    )
    (collected,) = core.overview(author, config)["experiments"]
    assert collected["stage"] == "report"
    assert {
        key: collected[key]
        for key in collected.keys() - {"id", "title", "status", "stage", "next"}
    } == {
        "job_id": "42",
        "submitted_by": "george",
        "submitted_at": "2026-01-01T08:00:00+00:00",
        "collected_at": "2026-01-02T08:00:00+00:00",
        "execution": "FAILED",
    }


def test_overview_knows_results_that_were_not_pulled(
    handoff: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    author, runner = handoff
    monkeypatch.setattr(core, "_validate_request_git", lambda *args, **options: None)
    results = _record(
        runner,
        EXAMPLE_ID,
        status="collected",
        submitted_by="george",
        collection={
            "collected_at": "2026-01-02T08:00:00+00:00",
            "scheduler": {"state": "COMPLETED"},
        },
    )
    _commit_all(runner, "Results")
    _git(runner, "push", "-q", "origin", "main")
    _git(author, "fetch", "-q")

    def pulled() -> dict[str, Any]:
        (row,) = core.overview(author, load_config(author))["experiments"]
        assert row["stage"] == "pull"
        return row

    row = pulled()
    assert row["next"] == "git pull; origin/main has its results"
    assert (row["submitted_by"], row["execution"]) == ("george", "COMPLETED")
    assert row["collected_at"] == "2026-01-02T08:00:00+00:00"
    assert "requested_at" not in row

    # What cannot be read is still news.
    (results / "receipt.json").write_text("{broken", encoding="utf-8")
    _commit_all(runner, "Break it")
    _git(runner, "push", "-q", "origin", "main")
    _git(author, "fetch", "-q")
    assert "execution" not in pulled()
    assert pulled()["next"] == "git pull; origin/main has its receipt"


def test_local_requests_wait_for_a_linux_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _example_repo(tmp_path, LOCAL_REQUEST)
    config = load_config(repo)
    monkeypatch.setattr(core, "fcntl", None)
    assert core._submission_place(repo, config, EXAMPLE_ID) == "a Linux host"
    monkeypatch.setattr(core, "fcntl", object())
    monkeypatch.setattr(core, "_process_start_token", lambda pid: "123")
    assert core._submission_place(repo, config, EXAMPLE_ID) is None


def test_elapsed_time_is_rounded_for_reading() -> None:
    now = dt.datetime.now(dt.UTC)
    for spent, shown in (
        ({"seconds": -5}, "0 min"),
        ({"minutes": 59}, "59 min"),
        ({"hours": 14}, "14 h"),
        ({"hours": 47}, "47 h"),
        ({"days": 3}, "3 days"),
    ):
        assert core._elapsed(now - dt.timedelta(**spent)) == shown


FAKE_SLURM = """\
#!/usr/bin/env python3
# Enough of sbatch, squeue, and sacct to run one script per job on this host.
import json, os, subprocess, sys, time
from pathlib import Path

jobs = Path(os.environ["FAKE_SLURM"])
name, args = Path(sys.argv[0]).name, sys.argv[1:]
if name == "sbatch":
    job = str(100 + len(list(jobs.glob("*.json"))))
    record = jobs / f"{job}.json"
    record.write_text(json.dumps({"start": int(time.time())}))
    exports = next(a for a in args if a.startswith("--export=")).split("=", 1)[1]
    env = {**os.environ, **dict(e.split("=", 1) for e in exports.split(",")[1:])}
    Path("logs").mkdir(exist_ok=True)
    runner = (
        "import json, subprocess, sys, time\\n"
        "code = subprocess.run(['bash', sys.argv[2]]).returncode\\n"
        "record = json.load(open(sys.argv[1]))\\n"
        "record.update(end=int(time.time()) + 95 * 60, code=code)\\n"
        "open(sys.argv[1], 'w').write(json.dumps(record))\\n"
    )
    with open(f"logs/example-{job}_0.out", "w") as log:
        subprocess.Popen(
            [sys.executable, "-c", runner, str(record), args[-1]],
            env=env, stdout=log, stderr=log, stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
    print(job)
elif "-u" not in args:
    for job in args[args.index("-j") + 1].split(","):
        try:
            record = json.loads((jobs / f"{job}.json").read_text())
        except ValueError:  # being written
            record = {}
        if name == "squeue" and "end" not in record:
            print(f"{job}|RUNNING|None")
        if name == "sacct" and "end" in record:
            state = "FAILED" if record["code"] else "COMPLETED"
            times = f"{record['start']}|{record['end']}"
            assert os.environ["SLURM_TIME_FORMAT"] == "%s"
            print(f"{job}|{state}|{record['code']}:0|{times}")
            print(f"{job}.batch|{state}|{record['code']}:0|{times}")
"""


@pytest.fixture
def fake_slurm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    tools, jobs = tmp_path / "slurm-bin", tmp_path / "slurm-jobs"
    tools.mkdir()
    jobs.mkdir()
    for name in ("sbatch", "squeue", "sacct"):
        (tools / name).write_text(FAKE_SLURM, encoding="utf-8")
        (tools / name).chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SLURM", str(jobs))
    return jobs


def _author_requests(author: Path, script: str, *names: str) -> None:
    """Commit a job script and push one request for each name."""
    path = author / "scripts" / "sweep.slurm"
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        "#!/bin/bash\n#SBATCH -p example-partition\n#SBATCH --nodes=1\n"
        "#SBATCH -o logs/example-%j_0.out\n" + script,
        encoding="utf-8",
        newline="\n",
    )
    commit = _commit_all(author, "job script")
    for name in names:
        text = EXAMPLE_REQUEST.replace(EXAMPLE_ID, f"20260102-{name}")
        text = text.replace(ZERO_COMMIT, commit).replace("myproject-example", name)
        text = text.replace('NUM_SAMPLES = "256"', f'NAME = "{name}"')
        text += '\n[notes]\ninstructions = "Needs the big nodes."\n'
        (author / "expctl" / "requests" / f"20260102-{name}.toml").write_text(
            text, encoding="utf-8"
        )
    _commit_all(author, "requests")
    _git(author, "push", "-q", "origin", "main")


@pytest.mark.skipif(os.name != "posix", reason="jobs run on Linux only")
def test_run_takes_requests_from_the_author_and_returns_their_results(
    handoff: tuple[Path, Path],
    fake_slurm: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    author, runner = handoff
    script = (
        'echo "gen_ppl: 3.5"\n[ "$NAME" != bad ] || { echo oops; exit 3; }\n'
        '[ "$NAME" != extra ] || echo weights > model.pt\n'
    )
    _author_requests(author, script, "good", "bad", "extra")
    monkeypatch.chdir(runner)
    monkeypatch.setattr(core, "RUN_POLL_SECONDS", (0.1, 0.1))

    # Neither the new requests nor their names are known here before the pull.
    assert core.main(["run", "good", "bad", "extra", "--yes"]) == 0

    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["submitted"] == ["20260102-good", "20260102-bad", "20260102-extra"]
    assert {row["experiment_id"]: row["state"] for row in result["collected"]} == {
        "20260102-good": "COMPLETED",
        "20260102-bad": "FAILED",
        "20260102-extra": "COMPLETED",
    }
    assert (result["failed"], result["pushed"]) == ([], True)
    assert "instructions: Needs the big nodes." in captured.err
    assert "20260102-good is COMPLETED after 1 h 35 min" in captured.err

    # Worktrees that nobody needs any more are gone, and nothing else is.
    place = runner.parent
    assert "removed the worktree of 20260102-good" in captured.err
    assert f"20260102-bad keeps its worktree {place / 'bad'}, as the" in captured.err
    assert "move or delete them first: model.pt\n" in captured.err
    assert [(place / name).exists() for name in ("good", "bad", "extra")] == [
        False,
        True,
        True,
    ]
    assert (runner / "logs" / "example-100_0.out").is_file()  # a shared directory
    assert _git(runner, "status", "--porcelain", "expctl") == ""

    # The author knows of the submission before the results, and of a failure
    # as much as of a success.
    _git(author, "pull", "-q", "--ff-only")
    subjects = _git(author, "log", "--format=%s", "--reverse", "-4").splitlines()
    assert subjects[0] == "expctl: submit 3 experiments"
    assert sorted(subjects[1:]) == [
        "expctl: collect 20260102-bad",
        "expctl: collect 20260102-extra",
        "expctl: collect 20260102-good",
    ]
    config = load_config(author)
    rows = {row["id"]: row for row in core.overview(author, config)["experiments"]}
    assert rows["20260102-bad"]["execution"] == "FAILED"
    assert core._ran(rows["20260102-good"]) == "1 h 35 min"
    log = author / "expctl/results/20260102-bad/logs/example-101_0.out"
    assert "oops" in log.read_text(encoding="utf-8")

    # Nothing is left, and the checkout keeps following the author's.
    assert core.main(["run", "good"]) == 0
    assert "20260102-good is collected; nothing to run" in capsys.readouterr().err
    _author_requests(author, "true\n", "next")
    assert core.main(["run", "--yes"]) == 2  # the first request is not valid
    captured = capsys.readouterr()
    assert json.loads(captured.out)["submitted"] == ["20260102-next"]
    assert f"{EXAMPLE_ID}  " in captured.err


@pytest.mark.skipif(os.name != "posix", reason="jobs run on Linux only")
def test_run_continues_after_an_interruption_and_waits_for_gpus(
    handoff: tuple[Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    author, runner = handoff
    done = tmp_path / "done"
    script = f"for _ in $(seq 600); do [ -e '{done}' ] && break; sleep 0.1; done\n"
    _author_requests(author, f"#SBATCH --gres=gpu:1\n{script}", "one", "two")
    _git(runner, "pull", "-q", "--ff-only")
    monkeypatch.chdir(runner)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "7")
    monkeypatch.setattr(core, "RUN_POLL_SECONDS", (0.1, 0.1))
    assert core.main(["submit", "one", "--backend", "local", "--no-push"]) == 0
    capsys.readouterr()
    submit_request, attempts = core.submit_request, []

    def submit(*args: Any, **options: Any) -> dict[str, Any]:
        if not options["dry_run"]:
            attempts.append(args[2])
            if len(attempts) == 3:
                done.touch()  # the first job ends, and its GPU is free again
        return submit_request(*args, **options)

    monkeypatch.setattr(core, "submit_request", submit)

    assert core.main(["run", "one", "two", "--backend", "local", "--yes"]) == 0

    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["submitted"] == ["20260102-two"]
    assert "SUBMITTED BEFORE, TO COLLECT" in captured.err
    assert set(attempts) == {"20260102-two"}
    assert captured.err.count("20260102-two waits: the job needs 1 GPU(s)") == 1
    # The receipt of the first job was not pushed when it was submitted.
    assert "expctl: submit 20260102-one" in _git(runner, "log", "--format=%s")


class _Clock:
    """Time that passes only while `run` sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert len(self.slept) < 500, "expctl run does not end"
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def running(
    handoff: tuple[Path, Path], push_lock: None, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, _Clock]:
    """A runner's checkout with job 42 submitted for the example request."""
    _, runner = handoff
    clock = _Clock()
    monkeypatch.setattr(core, "time", clock)
    monkeypatch.chdir(runner)
    monkeypatch.setattr(core.shutil, "which", lambda name: f"/usr/bin/{name}")
    _record(runner, EXAMPLE_ID)
    return runner, clock


def _slurm_answers(
    monkeypatch: pytest.MonkeyPatch, *answers: tuple[str | None, str]
) -> None:
    """Let each look at job 42 find the next (queue, accounting) state."""
    left = list(answers)
    current = [left[0]]

    def queue(repo: Path, job_ids: list[str]) -> list[dict[str, str]]:
        if job_ids:
            current[0] = left.pop(0) if len(left) > 1 else left[0]
        state = current[0][0]
        if state == "ERROR":
            raise core.ExpctlTryLater("squeue: timed out")
        return [{"job": "42", "state": state, "reason": ""}] if state else []

    monkeypatch.setattr(core, "_queue_statuses", queue)
    monkeypatch.setattr(core, "_queue_status", lambda *args: [])
    monkeypatch.setattr(
        core,
        "_scheduler_status",
        lambda *args: {"state": current[0][1], "jobs": []},
    )


def _collects(
    monkeypatch: pytest.MonkeyPatch, clock: _Clock, **fields: Any
) -> list[float]:
    """Collect without a worktree; returns when that happened."""
    times: list[float] = []

    def collect(repo: Path, config: Config, experiment_id: str) -> dict[str, Any]:
        times.append(clock.now - 1000)
        scheduler = core._scheduler_status(repo, "42")
        collection = {"scheduler": scheduler, "missing_metrics": []}
        _record(
            repo, experiment_id, status="collected", collection=collection, **fields
        )
        return collection

    monkeypatch.setattr(core, "collect_request", collect)
    return times


def _cleans(monkeypatch: pytest.MonkeyPatch, clock: _Clock) -> list[float]:
    """Only note when a worktree would have been removed."""
    times: list[float] = []

    def clean(*args: Any) -> None:
        times.append(clock.now - 1000)

    monkeypatch.setattr(core, "clean_request", clean)
    return times


def test_run_does_not_mistake_a_requeued_job_for_a_finished_one(
    running: tuple[Path, _Clock],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, clock = running
    _slurm_answers(
        monkeypatch,
        ("RUNNING", ""),
        (None, "PREEMPTED"),  # on its way back into the queue
        ("ERROR", "COMPLETED"),  # nobody knows
        ("PENDING", ""),
        ("RUNNING", ""),
        (None, "RUNNING"),  # accounting lags behind
        (None, "COMPLETED"),
    )
    times = _collects(monkeypatch, clock)

    assert core.main(["run"]) == 0

    captured = capsys.readouterr()
    assert times == [60.0]
    assert json.loads(captured.out)["collected"][0]["state"] == "COMPLETED"
    diary = [line[13:] for line in captured.err.splitlines() if EXAMPLE_ID in line]
    assert [line for line in diary if " is " in line] == [
        f"{EXAMPLE_ID} is RUNNING",
        f"{EXAMPLE_ID} is PENDING",
        f"{EXAMPLE_ID} is RUNNING",
        f"{EXAMPLE_ID} is COMPLETED; results collected",
    ]
    assert "SLURM does not answer, still waiting: squeue: timed out" in captured.err


@pytest.mark.parametrize("state", ["PREEMPTED", "UNKNOWN"])
def test_run_collects_a_job_that_stays_away(
    running: tuple[Path, _Clock], monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    _, clock = running
    _slurm_answers(monkeypatch, (None, state))
    times = _collects(monkeypatch, clock)

    assert core.main(["run"]) == 0

    assert times == [pytest.approx(core.RUN_SETTLE_SECONDS, abs=60)]


def test_run_tells_the_author_about_results_it_cannot_collect(
    running: tuple[Path, _Clock],
    handoff: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    author, _ = handoff
    _slurm_answers(monkeypatch, (None, "FAILED"))
    attempts: list[str] = []

    def fail(repo: Path, config: Config, experiment_id: str) -> None:
        attempts.append(experiment_id)
        raise ExpctlError("no log files match logs/x")

    monkeypatch.setattr(core, "collect_request", fail)

    assert core.main(["run"]) == 2

    captured = capsys.readouterr()
    assert json.loads(captured.out)["failed"] == [
        {"experiment_id": EXAMPLE_ID, "error": "no log files match logs/x"}
    ]
    assert len(attempts) > 5  # the files may only be late
    assert captured.err.count("cannot be collected yet") == 1
    _git(author, "pull", "-q", "--ff-only")
    monkeypatch.setattr(core.shutil, "which", lambda name: None)
    row = core.overview(author, load_config(author))["experiments"][0]
    assert (row["stage"], row["problem"]) == ("elsewhere", "no log files match logs/x")
    assert row["next"].startswith("Job 42 ended, but its results could not be coll")


def test_run_keeps_trying_to_push(
    running: tuple[Path, _Clock],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner, clock = running
    _slurm_answers(monkeypatch, ("RUNNING", ""), (None, "COMPLETED"))
    _collects(monkeypatch, clock, worktree=str(runner))
    cleaned = _cleans(monkeypatch, clock)
    push = core.push_results
    tried: list[float] = []

    def flaky(*args: Any, **options: Any) -> dict[str, Any] | None:
        tried.append(clock.now - 1000)
        if len(tried) < 5:
            raise ExpctlError("no route to host")
        return push(*args, **options)

    monkeypatch.setattr(core, "push_results", flaky)

    assert core.main(["run"]) == 0

    captured = capsys.readouterr()
    assert json.loads(captured.out)["pushed"] is True
    assert captured.err.count("no route to host") == 1
    waits = [later - earlier for earlier, later in itertools.pairwise(tried)]
    assert waits[-1] > waits[-2] > 60
    assert _git(runner, "status", "--porcelain") == ""
    assert cleaned == [tried[-1]]  # not before the results were pushed

    # A push that can never work does not keep the command running forever.
    _record(runner, EXAMPLE_ID)

    def never(*args: Any, **options: Any) -> None:
        raise ExpctlError("permission denied")

    monkeypatch.setattr(core, "push_results", never)
    monkeypatch.setattr(core, "RUN_PUSH_PATIENCE", 3600.0)
    assert core.main(["run"]) == 2
    assert len(cleaned) == 1


@pytest.mark.parametrize(
    ("state", "options", "submitted_by", "kept"),
    [
        ("FAILED", [], None, ", as the job is FAILED"),
        ("COMPLETED", ["--no-push"], None, None),
        ("COMPLETED", [EXAMPLE_ID], "somebody-else", None),
        ("COMPLETED", ["refused"], None, ", as its results were not pushed"),
    ],
)
def test_run_keeps_worktrees_that_somebody_may_need(
    running: tuple[Path, _Clock],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    state: str,
    options: list[str],
    submitted_by: str | None,
    kept: str | None,
) -> None:
    runner, clock = running
    _slurm_answers(monkeypatch, (None, state))
    _collects(monkeypatch, clock, worktree=str(runner), submitted_by=submitted_by)
    cleaned = _cleans(monkeypatch, clock)
    if options == ["refused"]:
        options = []
        answer = {"pushed": [], "refused": {EXAMPLE_ID: "job 41"}, "ignored": []}
        answer["upstream"] = "origin/main"
        monkeypatch.setattr(core, "push_results", lambda *args, **more: answer)

    assert core.main(["run", *options]) == 0

    assert cleaned == []
    told = capsys.readouterr().err
    assert ("keeps its worktree" in told) is (kept is not None)
    assert kept is None or f"keeps its worktree {runner}{kept}" in told


def test_run_asks_before_it_submits(
    handoff: tuple[Path, Path],
    push_lock: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    author, runner = handoff
    _author_requests(author, "true\n", "ready", "a", "b")
    monkeypatch.chdir(runner)
    monkeypatch.setattr(core.shutil, "which", lambda name: f"/usr/bin/{name}")
    asked: list[str] = []

    class Terminal:
        def __init__(self, answer: str) -> None:
            self.answer = answer

        def isatty(self) -> bool:
            return bool(self.answer)

        def readline(self) -> str:
            asked.append(self.answer)
            return self.answer

    started: list[dict[str, Any]] = []

    class Started:
        def __init__(self, repo: Path, config: Config, **options: Any) -> None:
            started.append(options)

        def finish(self) -> dict[str, Any]:
            return {"submitted": [], "collected": [], "failed": [], "pushed": True}

    monkeypatch.setattr(core, "ExperimentRun", Started)

    monkeypatch.setattr(core.sys, "stdin", Terminal(""))
    assert core.main(["run", "ready"]) == 2
    captured = capsys.readouterr()
    assert "confirm with expctl run --yes" in captured.err
    assert "20260102-ready  Example sweep" in captured.err
    assert "scripts/sweep.slurm (slurm), up to 4 nodes, code main @" in captured.err
    assert "are pushed to origin/main" in captured.err

    monkeypatch.setattr(core.sys, "stdin", Terminal("\n"))
    assert core.main(["run", "ready"]) == 1
    assert started == []
    monkeypatch.setattr(core.sys, "stdin", Terminal("y\n"))
    assert core.main(["run", "ready"]) == 0
    assert core.main(["run", "ready", "--yes", "--no-push"]) == 0
    assert asked == ["\n", "y\n"]
    assert [options["push"] for options in started] == [True, False]
    assert started[0]["waiting"] == ["20260102-ready"]

    # Several are numbered, so that one of them can be picked.
    capsys.readouterr()
    for answer, chosen in [
        ("2", ["b"]),
        ("3, 1", ["a", "ready"]),
        ("yes", ["a", "b", "ready"]),
        ("4", []),
        ("1 b", []),
        ("0", []),
        ("n", []),
    ]:
        started.clear()
        monkeypatch.setattr(core.sys, "stdin", Terminal(f"{answer}\n"))
        assert core.main(["run", "20260102-*"]) == (0 if chosen else 1)
        waiting = [name for options in started for name in options["waiting"]]
        assert waiting == [f"20260102-{name}" for name in chosen]
        captured = capsys.readouterr()
        assert "2. 20260102-b  Example sweep" in captured.err
        assert "Submit all 3 experiments? [y/N, or numbers" in captured.err
        hint = not chosen and answer != "n"
        assert ("numbers from 1 to 3" in captured.err) == hint


def test_run_leaves_alone_what_belongs_to_another_machine(
    handoff: tuple[Path, Path],
    push_lock: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    author, runner = handoff
    _author_requests(author, "true\n", "ready")
    monkeypatch.chdir(runner)
    monkeypatch.setattr(core.shutil, "which", lambda name: None)

    assert core.main(["run", "ready"]) == 2
    assert "it has to be handled on the cluster" in capsys.readouterr().err
    assert core.main(["run", "2026*-ready"]) == 2
    assert core.main(["run"]) == 2  # because of the example, which is not valid
    assert "1 experiment to be handled on the cluster" in capsys.readouterr().err
    _git(runner, "checkout", "-q", "--detach")
    assert core.main(["run"]) == 2
    assert "no branch is checked out" in capsys.readouterr().err
    monkeypatch.setattr(core, "fcntl", None)
    assert core.main(["run"]) == 2
    assert "works on the Linux host" in capsys.readouterr().err


def test_run_leaves_the_jobs_of_others_to_them(
    running: tuple[Path, _Clock],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner, clock = running
    _slurm_answers(monkeypatch, (None, "COMPLETED"))
    times = _collects(monkeypatch, clock)
    monkeypatch.setattr(core.getpass, "getuser", lambda: "runner")

    _record(runner, EXAMPLE_ID, submitted_by="george", worktree=str(runner))
    assert core.main(["run", "--no-push"]) == 0
    err = capsys.readouterr().err
    assert "1 experiment to be handled where george submitted it" in err
    assert "No request to submit here, and no job to collect." in err
    # On another cluster, not even somebody with the same name can collect it.
    _record(runner, EXAMPLE_ID, submitted_by="runner", worktree="/no/such/place")
    assert core.main(["run", "--no-push"]) == 0
    assert core.main(["run", "example", "--no-push"]) == 2
    assert "has to be handled where runner submitted it" in capsys.readouterr().err
    assert times == []

    _record(runner, EXAMPLE_ID, submitted_by="george", worktree=str(runner))
    assert core.main(["run", "example", "--no-push"]) == 0
    assert len(times) == 1


def test_run_checks_that_it_can_push_before_it_submits(
    running: tuple[Path, _Clock],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner, clock = running
    times = _collects(monkeypatch, clock)
    _slurm_answers(monkeypatch, (None, "COMPLETED"))
    _git(runner, "config", "remote.origin.pushurl", "../read-only.git")

    assert core.main(["run", "--yes"]) == 2

    err = capsys.readouterr().err
    assert "results could not be pushed to origin/main" in err
    assert "without a password" in err
    assert "--no-push" in err
    assert times == []


def test_run_notices_what_others_did_in_the_meantime(
    running: tuple[Path, _Clock],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runner, _ = running
    config = load_config(runner)
    _slurm_answers(monkeypatch, (None, "COMPLETED"))

    def collected_first(repo: Path, config: Config, experiment_id: str) -> None:
        _record(repo, experiment_id, status="collected")
        raise ExpctlError("results have already been collected")

    monkeypatch.setattr(core, "collect_request", collected_first)
    run = core.ExperimentRun(
        runner, config, waiting=[EXAMPLE_ID], following=[EXAMPLE_ID], push=False
    )

    result = run.finish()

    assert (result["submitted"], result["failed"]) == ([], [])
    err = capsys.readouterr().err
    assert err.count("was taken care of by another command") >= 1
    assert "cannot be collected" not in err


def test_run_does_not_merge_into_other_work(
    handoff: tuple[Path, Path],
    push_lock: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    author, runner = handoff
    _author_pushes(author, "train.py", "value = 2\n")
    (runner / "local.txt").write_text("mine\n", encoding="utf-8")
    head = _commit_all(runner, "local work")
    monkeypatch.chdir(runner)

    assert core.main(["run"]) == 2

    assert "cannot be updated to origin/main" in capsys.readouterr().err
    assert _git(runner, "rev-parse", "HEAD") == head


def test_accounting_tells_when_a_job_started_and_ended(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    answers: list[str] = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs["env"]["SLURM_TIME_FORMAT"] == "%s"
        return subprocess.CompletedProcess(args, 0, "\n".join(answers), "")

    monkeypatch.setattr(core, "_run", fake_run)

    def status(*lines: str) -> dict[str, Any]:
        answers[:] = lines
        return core._scheduler_status(tmp_path, "7")

    done = status(
        "7_0|COMPLETED|0:0|1000|4600",
        "7_0.batch|COMPLETED|0:0|1|99999",
        "7_1|FAILED|1:0|1600|7300",
    )
    assert done["started_at"] == "1970-01-01T00:16:40+00:00"
    assert core._ran(done) == "1 h 45 min"
    unfinished = status("7_0|COMPLETED|0:0|1000|4600", "7_1|RUNNING|0:0|1600|Unknown")
    assert "started_at" in unfinished and "finished_at" not in unfinished
    assert core._ran(unfinished) is None
    # Older versions print local time whatever the format, or nothing at all.
    local = status("7|COMPLETED|0:0|2026-01-02T03:04:05|2026-01-02T03:04:45")
    assert core._ran(local) == "40 s"
    assert "started_at" not in status("7|CANCELLED|0:0|None|2026-01-02T03:04:45")
    assert status("7|COMPLETED|0:0") == {
        "state": "COMPLETED",
        "jobs": [{"job_id": "7", "state": "COMPLETED", "exit_code": "0:0"}],
    }


def test_durations_are_rounded_for_reading() -> None:
    shown = [core._duration(value) for value in (0, 59, 60, 3599, 3600, 56160, 266400)]
    assert shown == [
        "0 s",
        "59 s",
        "1 min",
        "59 min",
        "1 h",
        "15 h 36 min",
        "3 days 2 h",
    ]
