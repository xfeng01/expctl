"""expctl: repository-backed asynchronous experiment handoff.

The whole tool lives in this one file on purpose: on a machine where nothing
can be installed, copy `core.py` anywhere and run `python core.py <command>`
(Python 3.11+, stdlib only).

Protocol: an immutable request file (`<root>/requests/<id>.toml`) pins the
exact commit, execution backend, and entrypoint of a run. Submitting writes a
receipt (`<root>/results/<id>/receipt.json`); collecting copies logs and
scrapes metrics next to it. State is defined by which files exist — requests
are never edited after submission; running one again is a new request
(`expctl rerun` copies it under a fresh ID), and `expctl close` ends one that
will not go further by writing `closed.json`. `<root>` is `expctl/` unless
`expctl.toml` says otherwise; that file also holds the per-repository policy
(SLURM constraints, shared runtime directories, and worktree location).
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import filecmp
import fnmatch
import getpass
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import string
import subprocess
import sys
import tempfile
import textwrap
import time
import tomllib
import unicodedata
import uuid
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any

try:  # Execution lifecycle writes need POSIX locks; authoring supports Windows.
    import fcntl
except ImportError:  # pragma: no cover - exercised by Windows users, not POSIX CI
    fcntl = None  # type: ignore[assignment]


# Kept in sync with pyproject.toml by tests; duplicated here so the single-file
# copy still knows its version.
__version__ = "0.18.0"

CONFIG_NAME = "expctl.toml"
# Overrides worktree.root on one machine without editing the shared policy.
WORKTREE_ROOT_ENV = "EXPCTL_WORKTREE_ROOT"
DEFAULT_ROOT = "expctl"
DEFAULT_SHARED_DIRS = (".venv", "data", "runs", "logs")
DEFAULT_CREATE_MISSING = ("runs", "logs")
# Host-wide GPU claims for local jobs, shared by every user and repository on
# the host. A claim is an flock that the job's supervisor holds, so it ends
# with the job and never needs cleaning up.
GPU_LOCK_DIR = Path("/tmp/expctl-gpu-locks")

ID_RE = re.compile(r"^\d{8}-[a-z0-9][a-z0-9-]*$")
SHORT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}$")
ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
METRIC_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9.][A-Za-z0-9._-]*$")
RERUN_SUFFIX_RE = re.compile(r"-r\d+$")
# The top-level `id = "..."` line of a request file, as `rerun` rewrites it.
ID_LINE_RE = re.compile(r"""^(\s*)id\s*=\s*(['"])[^'"]*\2\s*(#.*)?$""")
# Just enough of TOML to find where a valid document assigns a key.
_TOML_NAME = r"""(?:[A-Za-z0-9_-]+|"(?:\\.|[^"\\\n])*"|'[^'\n]*')"""
_TOML_PATH = rf"({_TOML_NAME}(?:[ \t]*\.[ \t]*{_TOML_NAME})*)"
TOML_HEADER_RE = re.compile(rf"[ \t]*\[\[?[ \t]*{_TOML_PATH}[ \t]*\][^\n]*\n?")
TOML_ASSIGNMENT_RE = re.compile(rf"[ \t]*{_TOML_PATH}[ \t]*=[ \t]*")
TOML_TOKEN_RE = re.compile(
    r"""
    \"""(?:\\.|[^\\])*?"{3,5} | \'''.*?'{3,5}   # multi-line strings
    | "(?:\\.|[^"\\\n])*" | '[^'\n]*'           # strings
    | \#[^\n]* | \r?\n | [ \t]+                 # comments and space
    | [\[\]{}]                                  # nesting
    | [^\s\[\]{}"'\#]+                          # numbers, booleans, commas
    """,
    re.DOTALL | re.VERBOSE,
)
# Matches "name: value", "name = value", and column-aligned "name   value"
# lines, so both dedicated machine-readable blocks and plain metric dumps work.
METRIC_LINE_RE = re.compile(
    r"^\s*([A-Za-z_][A-Za-z0-9_.-]*)(?:\s*[:=]\s*|\s+)"
    r"(-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*$",
    re.MULTILINE,
)

STARTER_CONFIG = """\
# expctl repository policy. Commit this next to the code it governs.
version = 1

[paths]
# Directory (relative to the repo root) holding requests/, results/, templates/.
root = "expctl"

[display]
# Default number of rows shown by `expctl list`. Use `list --all` to override.
list_limit = 20

[scheduler]
# Verbatim lines that must appear in the job script at the pinned commit.
# #SBATCH options here are also passed on the command line so the script cannot
# override approved partitions, accounts, or QOS flags later.
required_script_lines = []
# Cross-job node ceiling, counted via squeue across everything you have
# queued or running. 0 disables the check.
max_total_nodes = 0

[runtime]
# Repository-root entries symlinked into each experiment worktree.
shared_dirs = [".venv", "data", "runs", "logs"]
# Subset of shared_dirs created in the main repository if missing.
create_missing = ["runs", "logs"]

[worktree]
# Where detached experiment worktrees are created, relative to the repo root.
root = ".."

[report]
# Whether a collected experiment still needs results/<id>/report.md. Set this
# to false when conclusions are recorded elsewhere, so that a bare `expctl`
# counts a collected experiment as finished.
required = true

[git]
# Whether submit, cancel, and collect also commit and push the receipt, logs,
# and metrics they record, to the upstream of the checked-out branch, as
# `expctl run` always does. Nothing else is pushed. Logs then leave the machine
# without anyone reading them first.
push_results = false
"""

STARTER_TEMPLATE = """\
version = 1
id = "YYYYMMDD-short-name"
title = "Short experiment title"
question = "What uncertainty does this experiment resolve?"
decision_rule = "What result changes the next decision?"

[code]
branch = "ablation/short-name"
commit = "FULL_40_CHARACTER_GIT_COMMIT"
worktree = "myproject-short-name"

[slurm]
script = "scripts/example.slurm"
# Optional audited upper bound. When set, the script must declare a numeric
# #SBATCH --nodes; numeric array ranges and their %N throttle are included in
# this bound. Remove the line to leave the node envelope unlimited (a non-zero
# scheduler.max_total_nodes still needs a derivable count).
max_concurrent_nodes = 1

[slurm.env]
EXAMPLE_OPTION = "value"

# To run directly on the current compute node, delete the [slurm] tables above
# and uncomment this block instead. A local script must be executable in Git;
# `args` is optional. `gpus` is how many of this host's GPUs the job claims;
# without it the job claims every GPU on the host.
# [local]
# script = "scripts/example.sh"
# args = ["--example"]
# gpus = 1
#
# [local.env]
# EXAMPLE_OPTION = "value"

[outputs]
log_glob = "logs/example-{job_id}.out"
metrics = ["metric_name"]

[notes]
requirements = ["runs/example/ckpt.pt"]
instructions = "Any non-obvious recovery or rerun instructions."
"""
# Both runners end by publishing `payload` to `status_path`, which is the only
# record `status`, `cancel`, and `collect` read back from a finished local job.
_LOCAL_STATUS_WRITER_CODE = r"""
temporary = None
try:
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        newline="",
        dir=status_path.parent,
        prefix=f".{status_path.name}.",
        suffix=".tmp",
        delete=False,
    ) as handle:
        temporary = Path(handle.name)
        json.dump(payload, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    mask = os.umask(0)
    os.umask(mask)
    os.chmod(temporary, 0o666 & ~mask)
    os.replace(temporary, status_path)
finally:
    if temporary is not None:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
raise SystemExit(returncode)
"""

# Supervises one `[local]` request: a single command, logged by the parent.
_LOCAL_RUNNER_CODE = (
    r"""
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

status_path = Path(sys.argv[1])
command = sys.argv[2:]
started_at = dt.datetime.now(dt.timezone.utc).isoformat()
try:
    completed = subprocess.run(command, check=False)
    returncode = completed.returncode
    error = None
except BaseException as exc:
    returncode = 127
    error = f"{type(exc).__name__}: {exc}"
payload = {
    "command": command,
    "started_at": started_at,
    "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    "returncode": returncode,
}
if error is not None:
    payload["error"] = error
"""
    + _LOCAL_STATUS_WRITER_CODE
)

# Supervises a [slurm] request submitted with --backend local: the pinned
# script runs under bash once per array task, one task at a time, each with
# its own SLURM identity and its own #SBATCH --output/--error files.
_LOCAL_SLURM_RUNNER_CODE = (
    r"""
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

status_path = Path(sys.argv[1])
plan = json.loads(sys.argv[2])
started_at = dt.datetime.now(dt.timezone.utc).isoformat()
tasks = []
returncode = 0
error = None
try:
    for task in plan["tasks"]:
        environment = dict(os.environ)
        environment.update(plan["env"])
        environment.update(task["env"])
        record = {
            "job_id": task["job_id"],
            "task_id": task["task_id"],
            "output": task["output"],
            "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        try:
            with open(task["output"], "ab") as out:
                errors = out if task["error"] is None else open(task["error"], "ab")
                try:
                    completed = subprocess.run(
                        plan["argv"],
                        check=False,
                        cwd=plan["cwd"],
                        env=environment,
                        stdin=subprocess.DEVNULL,
                        stdout=out,
                        stderr=errors,
                    )
                    record["returncode"] = completed.returncode
                finally:
                    if errors is not out:
                        errors.close()
        except Exception as exc:
            record["returncode"] = 127
            record["error"] = f"{type(exc).__name__}: {exc}"
        record["finished_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        tasks.append(record)
        if record["returncode"] and not returncode:
            returncode = record["returncode"]
except BaseException as exc:
    returncode = 127
    error = f"{type(exc).__name__}: {exc}"
payload = {
    "command": plan["argv"],
    "job_id": plan["job_id"],
    "started_at": started_at,
    "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    "returncode": returncode,
    "tasks": tasks,
}
if error is not None:
    payload["error"] = error
"""
    + _LOCAL_STATUS_WRITER_CODE
)

_BUILTIN_TEMPLATE = tomllib.loads(STARTER_TEMPLATE)
# Fields whose starter-template defaults must be replaced before a request is
# usable; `validate` rejects a request that still carries any of them.
PLACEHOLDER_FIELDS: tuple[tuple[str, ...], ...] = (
    ("title",),
    ("question",),
    ("decision_rule",),
    ("slurm", "script"),
    ("outputs", "log_glob"),
    ("outputs", "metrics"),
    ("notes", "requirements"),
)

# The fields that `new --set` and `set` change, besides [notes] and the
# environment. The rest of a request identifies it and the code it runs.
FIELD_TYPES: dict[tuple[str, ...], str] = {
    ("title",): "text",
    ("question",): "text",
    ("decision_rule",): "text",
    ("slurm", "script"): "text",
    ("slurm", "max_concurrent_nodes"): "number",
    ("local", "script"): "text",
    ("local", "args"): "list",
    ("local", "gpus"): "number",
    ("outputs", "log_glob"): "text",
    ("outputs", "metrics"): "list",
    ("notes", "requirements"): "list",
}
# Fields may be named without their table, which for these is the backend's.
BACKEND_FIELDS = frozenset({"script", "args", "env", "gpus", "max_concurrent_nodes"})


class ExpctlError(RuntimeError):
    """A user-correctable experiment-control error."""


class ExpctlTryLater(ExpctlError):
    """Nothing is wrong with the request: the same step can work later."""


class ExpctlNotReady(ExpctlTryLater):
    """The job has not finished yet, so its results cannot be collected."""


@dataclasses.dataclass(frozen=True)
class Config:
    root: str
    required_script_lines: tuple[str, ...]
    max_total_nodes: int
    shared_dirs: tuple[str, ...]
    create_missing: tuple[str, ...]
    worktree_root: str
    list_limit: int | None = None
    report_required: bool = True
    push_results: bool = False


def _run(
    args: list[str],
    *,
    cwd: Path,
    check: bool = True,
    env: dict[str, str] | None = None,
    input: bytes | None = None,
    text: bool = True,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[Any]:
    try:
        result = subprocess.run(
            args,
            cwd=cwd,
            check=False,
            text=text,
            capture_output=True,
            env=env,
            input=input,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise ExpctlError(f"required command not found: {args[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ExpctlError(
            f"command gave no answer within {timeout:g} s ({' '.join(args)})"
        ) from exc
    if check and result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        if isinstance(detail, bytes):
            detail = os.fsdecode(detail)
        raise ExpctlError(f"command failed ({' '.join(args)}): {detail}")
    return result


def _plain_name(value: str, field: str) -> str:
    if value in {".", ".."} or not SAFE_NAME_RE.fullmatch(value):
        raise ExpctlError(f"{field} must be a plain directory name: {value}")
    return value


def _created_file_mode() -> int:
    """Permission bits a plain ``open(path, "x")`` would give a new file."""
    mask = os.umask(0)
    os.umask(mask)
    return 0o666 & ~mask


def _atomic_write_text(path: Path, content: str) -> None:
    """Replace a text file atomically after flushing its complete contents.

    ``mkstemp`` creates the temporary file owner-only, so its mode is reset to
    the umask-derived default before the rename; otherwise every receipt
    update would silently become unreadable to collaborators.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, _created_file_mode())
        os.replace(temporary, path)
    except OSError as exc:
        raise ExpctlError(f"could not atomically write {path}: {exc}") from exc
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _atomic_copy2(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
        shutil.copy2(source, temporary)
        os.replace(temporary, target)
    except OSError as exc:
        raise ExpctlError(f"could not copy {source} to {target}: {exc}") from exc
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _exclusive_copy2(source: Path, target: Path) -> None:
    """Copy a file only if the destination does not already exist."""
    created = False
    try:
        with source.open("rb") as source_handle, target.open("xb") as target_handle:
            created = True
            shutil.copyfileobj(source_handle, target_handle)
            target_handle.flush()
            os.fsync(target_handle.fileno())
        shutil.copystat(source, target)
    except FileExistsError as exc:
        raise ExpctlError(
            f"file already exists and will not be overwritten: {target}"
        ) from exc
    except OSError as exc:
        if created:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
        raise ExpctlError(f"could not copy {source} to {target}: {exc}") from exc


def _exclusive_write_text(path: Path, content: str) -> None:
    """Create a file once; concurrent callers cannot overwrite the winner."""
    path.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        handle = path.open("x", encoding="utf-8", newline="")
        created = True
        with handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as exc:
        raise ExpctlError(f"file already exists: {path}") from exc
    except OSError as exc:
        if created:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        raise ExpctlError(f"could not create {path}: {exc}") from exc


def _load_json_object(path: Path, context: str) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ExpctlError(f"unreadable {context} at {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ExpctlError(f"invalid {context} at {path}: expected a JSON object")
    return payload


def _load_receipt(path: Path) -> dict[str, Any]:
    return _load_json_object(path, "submission receipt")


def find_repo_root(start: Path | None = None) -> Path:
    here = (start or Path.cwd()).resolve()
    result = _run(["git", "rev-parse", "--show-toplevel"], cwd=here, check=False)
    if result.returncode != 0:
        raise ExpctlError(f"not inside a Git repository: {here}")
    return Path(result.stdout.strip()).resolve()


def _lookup(data: dict[str, Any], keys: tuple[str, ...]) -> Any:
    value: Any = data
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def _template_placeholders(data: dict[str, Any]) -> list[str]:
    """Names of fields still equal to their starter-template placeholder."""
    return [
        ".".join(keys)
        for keys in PLACEHOLDER_FIELDS
        if _lookup(data, keys) is not None
        and _lookup(data, keys) == _lookup(_BUILTIN_TEMPLATE, keys)
    ]


def _config_list(
    table: dict[str, Any],
    key: str,
    context: str,
    default: tuple[str, ...],
) -> tuple[str, ...]:
    value = table.get(key)
    if value is None:
        return default
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item for item in value
    ):
        raise ExpctlError(f"{context}.{key} must be an array of non-empty strings")
    return tuple(value)


def load_config(repo: Path) -> Config:
    path = repo / CONFIG_NAME
    if not path.is_file():
        raise ExpctlError(
            f"{CONFIG_NAME} not found in {repo}; run `expctl init` to create a starter"
        )
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ExpctlError(f"invalid TOML in {path}: {exc}") from exc
    if data.get("version") != 1:
        raise ExpctlError(f"{CONFIG_NAME} version must be 1")

    tables: dict[str, dict[str, Any]] = {}
    for name in (
        "paths",
        "display",
        "scheduler",
        "runtime",
        "worktree",
        "report",
        "git",
    ):
        table = data.get(name, {})
        if not isinstance(table, dict):
            raise ExpctlError(f"[{name}] in {CONFIG_NAME} must be a table")
        tables[name] = table

    data_root = tables["paths"].get("root", DEFAULT_ROOT)
    if not isinstance(data_root, str) or not data_root.strip():
        raise ExpctlError("paths.root must be a non-empty string")
    resolved_data_root = _resolved_repo_path(repo, data_root, "paths.root")
    data_root = resolved_data_root.relative_to(repo.resolve()).as_posix()

    list_limit = tables["display"].get("list_limit")
    if list_limit is not None and (
        not isinstance(list_limit, int)
        or isinstance(list_limit, bool)
        or list_limit < 1
    ):
        raise ExpctlError("display.list_limit must be an integer >= 1")

    max_total = tables["scheduler"].get("max_total_nodes", 0)
    if not isinstance(max_total, int) or isinstance(max_total, bool) or max_total < 0:
        raise ExpctlError(
            "scheduler.max_total_nodes must be an integer >= 0 (0 disables the check)"
        )

    shared = _config_list(
        tables["runtime"], "shared_dirs", "runtime", DEFAULT_SHARED_DIRS
    )
    create_missing = _config_list(
        tables["runtime"], "create_missing", "runtime", DEFAULT_CREATE_MISSING
    )
    for name in shared:
        _plain_name(name, "runtime.shared_dirs entry")
    for name in create_missing:
        if name not in shared:
            raise ExpctlError(
                f"runtime.create_missing entry must also be in shared_dirs: {name}"
            )

    root = os.environ.get(WORKTREE_ROOT_ENV) or tables["worktree"].get("root", "..")
    if not isinstance(root, str) or not root.strip():
        raise ExpctlError("worktree.root must be a non-empty string")
    root = os.path.expanduser(root)

    required_script_lines = _config_list(
        tables["scheduler"], "required_script_lines", "scheduler", ()
    )
    _required_sbatch_options(required_script_lines)

    report_required = tables["report"].get("required", True)
    if not isinstance(report_required, bool):
        raise ExpctlError("report.required must be true or false")

    push_results = tables["git"].get("push_results", False)
    if not isinstance(push_results, bool):
        raise ExpctlError("git.push_results must be true or false")

    return Config(
        root=data_root,
        required_script_lines=required_script_lines,
        max_total_nodes=max_total,
        shared_dirs=shared,
        create_missing=create_missing,
        worktree_root=root,
        list_limit=list_limit,
        report_required=report_required,
        push_results=push_results,
    )


def init_repo(repo: Path) -> list[str]:
    config_path = repo / CONFIG_NAME
    root_name = load_config(repo).root if config_path.is_file() else DEFAULT_ROOT
    root = _resolved_repo_path(repo, root_name, "paths.root")
    entries = (
        (config_path, STARTER_CONFIG),
        (root / "templates" / "request.toml", STARTER_TEMPLATE),
        (root / "requests" / ".gitkeep", ""),
        (root / "results" / ".gitkeep", ""),
    )
    created: list[str] = []
    for path, content in entries:
        if path.exists():
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        created.append(str(path.relative_to(repo)).replace("\\", "/"))
    return created


def request_path(repo: Path, config: Config, experiment_id: str) -> Path:
    if not ID_RE.fullmatch(experiment_id):
        raise ExpctlError("experiment ID must look like YYYYMMDD-lowercase-short-name")
    return repo / config.root / "requests" / f"{experiment_id}.toml"


def result_dir(repo: Path, config: Config, experiment_id: str) -> Path:
    return repo / config.root / "results" / experiment_id


def closure_path(repo: Path, config: Config, experiment_id: str) -> Path:
    return result_dir(repo, config, experiment_id) / "closed.json"


def _load_closure(
    repo: Path, config: Config, experiment_id: str
) -> dict[str, Any] | None:
    """The record `close` wrote, or None when the experiment is not closed.

    The file's existence is what closes an experiment, so a record that cannot
    be read still counts and only loses its details.
    """
    path = closure_path(repo, config, experiment_id)
    if not path.is_file():
        return None
    try:
        return _load_json_object(path, "closure record")
    except ExpctlError:
        return {}


def _existing_request_ids(repo: Path, config: Config) -> list[str]:
    return sorted(
        path.stem
        for path in (repo / config.root / "requests").glob("*.toml")
        if ID_RE.fullmatch(path.stem)
    )


def resolve_experiment_id(
    repo: Path, config: Config, reference: str, *, suggest_pattern: bool = False
) -> str:
    """Expand a command-line reference to the ID of one existing request.

    An ID with a request file is returned as is, and `@` names the newest
    request in `list` order. Otherwise the reference must match exactly one
    request: a short name (the part after the date) equal to the reference
    wins, else the reference must occur in exactly one ID.
    """
    if ID_RE.fullmatch(reference) and request_path(repo, config, reference).is_file():
        return reference
    ids = _existing_request_ids(repo, config)
    if reference == "@":
        if not ids:
            raise ExpctlError("no experiment requests yet; `@` names the newest one")
        creation_times = (
            _request_creation_times(repo, config)
            if len({experiment_id[:8] for experiment_id in ids}) < len(ids)
            else {}
        )
        return max(
            ids, key=lambda experiment_id: _list_sort_key(experiment_id, creation_times)
        )
    needle = reference.casefold()
    matches = [
        experiment_id
        for experiment_id in ids
        if experiment_id.split("-", 1)[1] == needle
    ] or [experiment_id for experiment_id in ids if needle and needle in experiment_id]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        if ID_RE.fullmatch(reference):
            return reference  # let the command report the missing request file
        raise ExpctlError(f"no experiment request matches {reference!r}")
    shown = ", ".join(matches[:10]) + (", ..." if len(matches) > 10 else "")
    raise ExpctlError(
        f"{reference!r} matches {len(matches)} requests: {shown}; "
        "use more of the ID to pick one"
        + (f", or '*{reference}*' to take them all" if suggest_pattern else "")
    )


def _is_pattern(reference: str) -> bool:
    return any(character in reference for character in "*?[")


# What a pattern leaves out for each command, as told to the user. A command
# missing here takes every request the pattern matches.
PATTERN_SKIPS = {
    "run": "already finished",
    "submit": "not waiting to be submitted",
    "pin": "not waiting to be submitted",
    "collect": "with nothing to collect",
    "close": "already finished",
    "reopen": "not closed",
}


def _pattern_applies(
    repo: Path, config: Config, command: str, experiment_id: str
) -> bool:
    if command in {"submit", "pin"}:
        return _awaits_submission(repo, config, experiment_id)
    if command == "run" and _awaits_submission(repo, config, experiment_id):
        return True
    if command in {"run", "collect"}:
        return _awaits_collection(repo, config, experiment_id)
    if command == "close":
        status = _stored_request_state(repo, config, experiment_id)["status"]
        return not _is_finished(config, status)
    if command == "reopen":
        return closure_path(repo, config, experiment_id).is_file()
    return True


def select_experiment_ids(
    repo: Path, config: Config, references: list[str], *, command: str
) -> tuple[list[str], list[str]]:
    """Expand command-line references to request IDs, with notes about it.

    A reference with `*`, `?`, or `[` is a pattern for the whole ID or for its
    short name. It selects, oldest first, only the matching requests `command`
    can act on, so `collect 'lr-*'` can be repeated until every job is in. A
    request that is named explicitly is always selected, and the command then
    reports why it cannot handle it. The order of the references is kept, and
    a request is selected once.
    """
    selected: dict[str, None] = {}
    notes: list[str] = []
    ids: list[str] | None = None
    for reference in references:
        if not _is_pattern(reference):
            resolved = resolve_experiment_id(
                repo, config, reference, suggest_pattern=True
            )
            if resolved != reference:
                notes.append(f"{reference} -> {resolved}")
            selected.setdefault(resolved)
            continue
        if ids is None:
            ids = _existing_request_ids(repo, config)
        pattern = reference.casefold()
        matches = [
            experiment_id
            for experiment_id in ids
            if fnmatch.fnmatchcase(experiment_id, pattern)
            or fnmatch.fnmatchcase(experiment_id.split("-", 1)[1], pattern)
        ]
        if not matches:
            raise ExpctlError(f"no experiment request matches {reference!r}")
        applicable = [
            experiment_id
            for experiment_id in matches
            if _pattern_applies(repo, config, command, experiment_id)
        ]
        selected.update(dict.fromkeys(applicable))
        skipped = sorted(set(matches) - set(applicable))
        count = len(applicable)
        note = f"{reference} -> {count} request{'s' if count != 1 else ''}"
        if skipped:
            shown = ", ".join(skipped[:10]) + (", ..." if len(skipped) > 10 else "")
            note += f"; skipped {len(skipped)} {PATTERN_SKIPS[command]}: {shown}"
        notes.append(note)
    return list(selected), notes


def _table(data: dict[str, Any], key: str) -> dict[str, Any]:
    value = data.get(key)
    if not isinstance(value, dict):
        raise ExpctlError(f"missing or invalid [{key}] table")
    return value


def _execution_table(data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    backends = [name for name in ("slurm", "local") if name in data]
    if len(backends) != 1:
        raise ExpctlError("request must contain exactly one [slurm] or [local] table")
    backend = backends[0]
    return backend, _table(data, backend)


def _text(data: dict[str, Any], key: str, context: str = "request") -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ExpctlError(f"{context}.{key} must be a non-empty string")
    return value


def _relative_path(value: str, field: str) -> PurePosixPath:
    normalized = value.replace("\\", "/")
    path = PurePosixPath(normalized)
    if path.is_absolute() or ".." in path.parts or ":" in normalized:
        raise ExpctlError(f"{field} must stay inside the repository: {value}")
    return path


def _resolved_repo_path(repo: Path, value: str, field: str) -> Path:
    """Resolve a repository-relative path without allowing symlink escapes."""
    relative = _relative_path(value, field)
    repository = repo.resolve()
    resolved = repository.joinpath(*relative.parts).resolve()
    try:
        resolved.relative_to(repository)
    except ValueError as exc:
        raise ExpctlError(
            f"{field} must resolve inside the repository: {value}"
        ) from exc
    return resolved


def _git_text(repo: Path, *args: str) -> str:
    return _run(["git", *args], cwd=repo).stdout


def _slurm_preamble(script_lines: list[str]) -> list[str]:
    preamble: list[str] = []
    for line in script_lines:
        stripped = line.lstrip()
        if stripped and not stripped.startswith("#"):
            break
        preamble.append(line)
    return preamble


def _sbatch_option(
    script_lines: list[str], long_name: str, short_name: str
) -> str | None:
    """Return the last value for one option in pinned #SBATCH directives."""
    value: str | None = None
    for line in _slurm_preamble(script_lines):
        stripped = line.lstrip()
        if not stripped:
            continue
        if not stripped.startswith("#SBATCH"):
            continue
        try:
            tokens = shlex.split(
                stripped[len("#SBATCH") :].strip(), comments=True, posix=True
            )
        except ValueError as exc:
            raise ExpctlError(f"invalid #SBATCH directive {line!r}: {exc}") from exc
        index = 0
        while index < len(tokens):
            token = tokens[index]
            inline: str | None = None
            if token.startswith(f"{long_name}="):
                inline = token.split("=", 1)[1]
            elif token == long_name or token == short_name:
                index += 1
                if index >= len(tokens):
                    raise ExpctlError(f"{token} in #SBATCH requires a value")
                inline = tokens[index]
            elif (
                token.startswith(short_name)
                and token != short_name
                and not token.startswith("--")
            ):
                inline = token[len(short_name) :].removeprefix("=")
            if inline is not None:
                if not inline:
                    raise ExpctlError(
                        f"{long_name} in #SBATCH requires a non-empty value"
                    )
                value = inline
            index += 1
    return value


def _array_indexes(specification: str) -> tuple[list[int], int]:
    """Return an ``#SBATCH --array`` value's task indexes and its throttle."""
    expression, separator, throttle_text = specification.rpartition("%")
    if not separator:
        expression, throttle_text = specification, ""
    elif not throttle_text.isdigit() or int(throttle_text) < 1:
        raise ExpctlError(f"invalid #SBATCH --array throttle: {specification}")

    indexes: list[int] = []
    for item in expression.split(","):
        match = re.fullmatch(r"(\d+)(?:-(\d+)(?::(\d+))?)?", item)
        if not match:
            raise ExpctlError(
                "#SBATCH --array must use numeric indexes/ranges so its node "
                f"envelope can be verified: {specification}"
            )
        start = int(match.group(1))
        if match.group(2) is None:
            indexes.append(start)
            continue
        stop = int(match.group(2))
        step = int(match.group(3) or "1")
        if stop < start or step < 1:
            raise ExpctlError(f"invalid #SBATCH --array range: {item}")
        indexes.extend(range(start, stop + 1, step))
    if not indexes:
        raise ExpctlError("#SBATCH --array must contain at least one task")
    throttle = int(throttle_text) if throttle_text else len(indexes)
    return indexes, throttle


def _array_task_count(specification: str) -> tuple[int, int]:
    """Return (number of tasks, maximum simultaneously runnable tasks)."""
    indexes, throttle = _array_indexes(specification)
    return len(indexes), min(len(indexes), throttle)


def _script_max_concurrent_nodes(script_lines: list[str], script: str) -> int:
    for line in _slurm_preamble(script_lines):
        if re.match(r"^\s*#SBATCH\s+(?:hetjob|packjob)\b", line):
            raise ExpctlError(
                f"heterogeneous #SBATCH jobs are not supported in {script}; "
                "use separate expctl requests so the node envelope is auditable"
            )
    nodes_text = _sbatch_option(script_lines, "--nodes", "-N")
    if nodes_text is None:
        raise ExpctlError(
            f"{script} must declare an explicit integer #SBATCH --nodes value "
            "so the node envelope can be verified"
        )
    match = re.fullmatch(r"(\d+)(?:-(\d+))?", nodes_text)
    if not match:
        raise ExpctlError(
            f"unsupported #SBATCH --nodes value in {script}: {nodes_text}"
        )
    minimum = int(match.group(1))
    maximum = int(match.group(2) or match.group(1))
    if minimum < 1 or maximum < minimum:
        raise ExpctlError(f"invalid #SBATCH --nodes value in {script}: {nodes_text}")

    array_text = _sbatch_option(script_lines, "--array", "-a")
    concurrent_tasks = 1
    if array_text is not None:
        _, concurrent_tasks = _array_task_count(array_text)
    return maximum * concurrent_tasks


def _required_sbatch_options(required_lines: tuple[str, ...]) -> list[str]:
    """Turn required #SBATCH policy lines into command-line overrides."""
    options: list[str] = []
    for line in required_lines:
        stripped = line.lstrip()
        if not stripped.startswith("#SBATCH"):
            continue
        try:
            tokens = shlex.split(
                stripped[len("#SBATCH") :].strip(), comments=True, posix=True
            )
        except ValueError as exc:
            raise ExpctlError(
                f"invalid scheduler.required_script_lines entry {line!r}: {exc}"
            ) from exc
        if not tokens or not tokens[0].startswith("-"):
            raise ExpctlError(
                "scheduler.required_script_lines #SBATCH entries must contain "
                f"scheduler options: {line}"
            )
        options.extend(tokens)
    return options


def load_request(
    repo: Path,
    config: Config,
    experiment_id: str,
    *,
    check_git: bool = True,
    check_placeholders: bool = True,
) -> tuple[dict[str, Any], Path]:
    path = request_path(repo, config, experiment_id)
    if not path.is_file():
        raise ExpctlError(f"request not found: {path}")
    try:
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except tomllib.TOMLDecodeError as exc:
        raise ExpctlError(f"invalid TOML in {path}: {exc}") from exc
    validate_request(
        data,
        path=path,
        repo=repo,
        config=config,
        check_git=check_git,
        check_placeholders=check_placeholders,
    )
    return data, path


def validate_request(
    data: dict[str, Any],
    *,
    path: Path,
    repo: Path,
    config: Config,
    check_git: bool = True,
    check_placeholders: bool = True,
) -> None:
    if data.get("version") != 1:
        raise ExpctlError("request.version must be 1")

    experiment_id = _text(data, "id")
    if not ID_RE.fullmatch(experiment_id):
        raise ExpctlError("request.id must look like YYYYMMDD-lowercase-short-name")
    if path.stem != experiment_id:
        raise ExpctlError(f"request.id must match filename: {path.name}")
    rerun_of = data.get("rerun_of")
    if rerun_of is not None and (
        not isinstance(rerun_of, str) or not ID_RE.fullmatch(rerun_of)
    ):
        raise ExpctlError("request.rerun_of must be an experiment ID")
    if "rerun_reason" in data and not isinstance(data["rerun_reason"], str):
        raise ExpctlError("request.rerun_reason must be a string")
    for key in ("title", "question", "decision_rule"):
        _text(data, key)

    code = _table(data, "code")
    commit = _text(code, "commit", "code")
    _text(code, "branch", "code")
    worktree = _text(code, "worktree", "code")
    if not COMMIT_RE.fullmatch(commit):
        raise ExpctlError("code.commit must be a full 40-character Git commit")
    _plain_name(worktree, "code.worktree")

    backend, execution = _execution_table(data)
    script = _text(execution, "script", backend)
    _relative_path(script, f"{backend}.script")
    if backend == "slurm":
        max_nodes = execution.get("max_concurrent_nodes")
        if max_nodes is not None:
            if not isinstance(max_nodes, int) or isinstance(max_nodes, bool):
                raise ExpctlError("slurm.max_concurrent_nodes must be an integer")
            if max_nodes < 1:
                raise ExpctlError("slurm.max_concurrent_nodes must be at least 1")
            if config.max_total_nodes and max_nodes > config.max_total_nodes:
                raise ExpctlError(
                    "slurm.max_concurrent_nodes must be between 1 and "
                    f"{config.max_total_nodes} (scheduler.max_total_nodes)"
                )
    else:
        args = execution.get("args", [])
        if not isinstance(args, list) or not all(
            isinstance(item, str) and "\0" not in item for item in args
        ):
            raise ExpctlError(
                "local.args must be an array of strings without NUL bytes"
            )
        gpus = execution.get("gpus")
        if gpus is not None and (
            not isinstance(gpus, int) or isinstance(gpus, bool) or gpus < 0
        ):
            raise ExpctlError("local.gpus must be an integer >= 0")

    env = execution.get("env", {})
    if not isinstance(env, dict):
        raise ExpctlError(f"{backend}.env must be a table")
    for key, value in env.items():
        if (
            not ENV_RE.fullmatch(key)
            or key == "GROUPS"
            or key in {"EXPCTL_BACKEND", "EXPCTL_EXPERIMENT_ID", "EXPCTL_JOB_ID"}
        ):
            raise ExpctlError(f"unsafe or reserved environment name: {key}")
        if not isinstance(value, str):
            raise ExpctlError(f"{backend}.env.{key} must be a quoted string")
        forbidden = (",", "\n", "\r") if backend == "slurm" else ("\0",)
        if any(character in value for character in forbidden):
            restriction = "commas or newlines" if backend == "slurm" else "NUL bytes"
            raise ExpctlError(f"{backend}.env.{key} cannot contain {restriction}")

    outputs = _table(data, "outputs")
    log_glob = _text(outputs, "log_glob", "outputs")
    try:
        placeholders = [
            (field, format_spec, conversion)
            for _, field, format_spec, conversion in string.Formatter().parse(log_glob)
            if field is not None
        ]
    except ValueError as exc:
        raise ExpctlError(
            f"invalid outputs.log_glob placeholder syntax: {exc}"
        ) from exc
    if not any(field == "job_id" for field, _, _ in placeholders):
        raise ExpctlError("outputs.log_glob must contain {job_id}")
    unsupported = [
        field
        for field, format_spec, conversion in placeholders
        if field != "job_id" or format_spec or conversion
    ]
    if unsupported:
        rendered = ", ".join(f"{{{field}}}" for field in unsupported)
        raise ExpctlError(
            "outputs.log_glob supports only the plain {job_id} placeholder; "
            f"unsupported: {rendered}"
        )
    _relative_path(log_glob.format(job_id="123"), "outputs.log_glob")
    if backend == "local" and any(
        character in log_glob.format(job_id="local-preview") for character in "*?["
    ):
        raise ExpctlError(
            "outputs.log_glob must name one exact log file for local execution; "
            "wildcards are only supported with SLURM"
        )
    metrics = outputs.get("metrics")
    if (
        not isinstance(metrics, list)
        or not metrics
        or not all(isinstance(metric, str) and metric for metric in metrics)
    ):
        raise ExpctlError("outputs.metrics must be a non-empty string array")
    invalid_metrics = [
        metric for metric in metrics if METRIC_NAME_RE.fullmatch(metric) is None
    ]
    if invalid_metrics:
        raise ExpctlError(
            "outputs.metrics entries must match [A-Za-z_][A-Za-z0-9_.-]*: "
            + ", ".join(invalid_metrics)
        )

    notes = data.get("notes", {})
    if not isinstance(notes, dict):
        raise ExpctlError("notes must be a table")
    requirements = notes.get("requirements", [])
    if not isinstance(requirements, list) or not all(
        isinstance(item, str) for item in requirements
    ):
        raise ExpctlError("notes.requirements must be a string array")
    for item in requirements:
        _relative_path(item, "notes.requirements")

    if check_placeholders:
        placeholders = _template_placeholders(data)
        if placeholders:
            raise ExpctlError(
                "request still has template placeholder values in "
                + ", ".join(placeholders)
                + f"; edit {path.name} before validating"
            )

    if check_git:
        _validate_request_git(repo, config, data)


# Cached verification of one pinned script: (verified concurrent nodes, the
# reason the node envelope could not be derived, a fatal script error).
_ScriptCacheEntry = tuple[int | None, str | None, str | None]


def _validate_request_git(
    repo: Path,
    config: Config,
    request: dict[str, Any],
    *,
    commit_cache: dict[str, str | None] | None = None,
    script_cache: dict[tuple[str, str, str], _ScriptCacheEntry] | None = None,
) -> int | None:
    """Validate pinned Git content, optionally reusing results across requests.

    Returns the worst-case concurrent node count derived from the script, or
    None when the request leaves the node envelope unlimited and the script
    does not declare one.
    """
    commit = request["code"]["commit"]
    branch = request["code"]["branch"]
    backend, execution = _execution_table(request)
    script = execution["script"]
    commit_cache = {} if commit_cache is None else commit_cache
    script_cache = {} if script_cache is None else script_cache

    if commit not in commit_cache:
        probe = _run(
            ["git", "cat-file", "-e", f"{commit}^{{commit}}"], cwd=repo, check=False
        )
        commit_cache[commit] = (
            None if probe.returncode == 0 else _missing_commit_error(commit, branch)
        )
    if error := commit_cache[commit]:
        raise ExpctlError(error)

    cache_key = (backend, commit, script)
    if cache_key not in script_cache:
        try:
            shown = _run(["git", "show", f"{commit}:{script}"], cwd=repo, check=False)
            if shown.returncode != 0:
                detail = shown.stderr.strip() or shown.stdout.strip()
                if "does not exist" in detail or "exists on disk" in detail:
                    raise ExpctlError(_missing_script_error(backend, commit, script))
                raise ExpctlError(
                    f"command failed (git show {commit}:{script}): {detail}"
                )
            if backend == "slurm":
                verified_nodes, envelope_error = _verify_slurm_script(
                    config, commit, script, shown.stdout
                )
            else:
                tree = _run(
                    ["git", "ls-tree", commit, "--", script], cwd=repo, check=False
                )
                mode = tree.stdout.split(maxsplit=1)[0] if tree.returncode == 0 else ""
                _verify_local_script_mode(commit, script, mode)
                verified_nodes, envelope_error = None, None
        except ExpctlError as exc:
            script_cache[cache_key] = (None, None, str(exc))
        else:
            script_cache[cache_key] = (verified_nodes, envelope_error, None)
    verified_nodes, envelope_error, error = script_cache[cache_key]
    if error:
        raise ExpctlError(error)
    if backend == "slurm":
        _check_node_envelope(config, execution, verified_nodes, envelope_error)
    return verified_nodes


def _check_node_envelope(
    config: Config,
    execution: dict[str, Any],
    verified_nodes: int | None,
    envelope_error: str | None,
) -> None:
    """Enforce the declared node cap, or the budget's need for a derived count.

    A request without ``slurm.max_concurrent_nodes`` is unlimited: the script
    is not required to declare a parseable node envelope unless the
    repository enables ``scheduler.max_total_nodes``, whose budget check
    needs a worst-case count to reserve.
    """
    declared = execution.get("max_concurrent_nodes")
    if declared is None and not config.max_total_nodes:
        return
    if envelope_error:
        raise ExpctlError(envelope_error)
    assert verified_nodes is not None
    script = execution["script"]
    if declared is not None and verified_nodes > declared:
        raise ExpctlError(
            f"{script} can use {verified_nodes} concurrent nodes, exceeding "
            f"slurm.max_concurrent_nodes={declared}"
        )
    if declared is None and verified_nodes > config.max_total_nodes:
        raise ExpctlError(
            f"{script} can use {verified_nodes} concurrent nodes, exceeding "
            f"scheduler.max_total_nodes={config.max_total_nodes}; reduce the "
            "script's node envelope or declare slurm.max_concurrent_nodes"
        )


def _budget_nodes(execution: dict[str, Any], verified_nodes: int | None) -> int:
    """Nodes to reserve against the budget: the declared cap, else the script's."""
    declared = execution.get("max_concurrent_nodes")
    if declared is not None:
        return int(declared)
    assert verified_nodes is not None, "node envelope checked before budgeting"
    return verified_nodes


def _missing_commit_error(commit: str, branch: str) -> str:
    return (
        f"commit {commit[:12]} is not in this clone; fetch the ref that "
        f"contains it (git fetch origin {branch}) and retry"
    )


def _missing_script_error(backend: str, commit: str, script: str) -> str:
    return (
        f"{backend}.script {script} does not exist at commit {commit[:12]}; "
        "commit and push the script, then pin that commit"
    )


def _verify_slurm_script(
    config: Config, commit: str, script: str, content: str
) -> tuple[int | None, str | None]:
    """Check required lines and derive the script's worst-case node count.

    Returns ``(nodes, None)`` when the envelope is derivable and
    ``(None, reason)`` otherwise; whether that reason is fatal depends on the
    request (see ``_check_node_envelope``).
    """
    script_lines = content.splitlines()
    active_script_lines = _slurm_preamble(script_lines)
    for required in config.required_script_lines:
        if required not in active_script_lines:
            raise ExpctlError(
                f"{script} at {commit[:12]} is missing the required line: {required}"
            )
    return _script_node_envelope(script_lines, script)


def _script_node_envelope(
    script_lines: list[str], script: str
) -> tuple[int | None, str | None]:
    try:
        return _script_max_concurrent_nodes(script_lines, script), None
    except ExpctlError as exc:
        return None, str(exc)


def _verify_local_script_mode(commit: str, script: str, mode: str) -> None:
    if mode != "100755":
        raise ExpctlError(
            f"local.script {script} must be executable at commit {commit[:12]}; "
            f"run git update-index --chmod=+x {script}, commit, and retry"
        )


def _git_cat_file_batch(
    repo: Path, mode: str, names: list[str]
) -> list[tuple[str, bytes | None]] | None:
    """Resolve many object names with one ``git cat-file --batch*`` process.

    Returns one ``(object_type, content)`` pair per resolved name in input
    order, with ``("missing", None)`` for names Git cannot resolve; content is
    only read for ``--batch``. The list is truncated at the first line that
    cannot be parsed, and ``None`` means Git could not run the query at all.
    """
    if not names:
        return []
    try:
        result = _run(
            ["git", "cat-file", mode],
            cwd=repo,
            check=False,
            input="".join(f"{name}\n" for name in names).encode("utf-8"),
            text=False,
        )
    except ExpctlError:
        return None
    if result.returncode != 0:
        return None
    output: bytes = result.stdout
    resolved: list[tuple[str, bytes | None]] = []
    position = 0
    for _ in names:
        newline = output.find(b"\n", position)
        if newline < 0:
            break
        fields = output[position:newline].decode("utf-8", "replace").split()
        position = newline + 1
        if fields and fields[-1] in {"missing", "ambiguous"}:
            resolved.append(("missing", None))
            continue
        if len(fields) != 3 or not fields[2].isdigit():
            break
        object_type, size = fields[1], int(fields[2])
        if mode != "--batch":
            resolved.append((object_type, None))
            continue
        content = output[position : position + size]
        if len(content) != size:
            break
        resolved.append((object_type, content))
        position += size + 1
    return resolved


def _tree_entry_mode(tree: bytes, name: str) -> str | None:
    """Return the mode of ``name`` inside a raw Git tree object, if present."""
    target = name.encode("utf-8")
    position = 0
    while position < len(tree):
        terminator = tree.find(b"\0", position)
        if terminator < 0:
            return None
        mode, _, entry = tree[position:terminator].partition(b" ")
        if entry == target:
            return mode.decode("ascii", "replace")
        position = terminator + 21
    return None


def _prefill_git_caches(
    repo: Path,
    config: Config,
    requests: list[dict[str, Any]],
    *,
    commit_cache: dict[str, str | None],
    script_cache: dict[tuple[str, str, str], _ScriptCacheEntry],
) -> None:
    """Verify many requests' pinned commits and scripts with two Git queries.

    Fills the caches consumed by ``_validate_request_git`` so that a listing
    needs a constant number of Git processes rather than two per request.
    Anything Git does not answer cleanly here is left uncached, and the
    per-request validation resolves it (and its precise error) as before.
    """
    pending_commits: dict[str, str] = {}
    pending_scripts: list[tuple[str, str, str]] = []
    for request in requests:
        commit = request["code"]["commit"]
        backend, execution = _execution_table(request)
        script = execution["script"]
        if commit not in commit_cache:
            pending_commits.setdefault(commit, request["code"]["branch"])
        key = (backend, commit, script)
        if key not in script_cache and key not in pending_scripts:
            pending_scripts.append(key)

    probes = _git_cat_file_batch(
        repo, "--batch-check", [f"{commit}^{{commit}}" for commit in pending_commits]
    )
    for (commit, branch), (object_type, _) in zip(
        pending_commits.items(), probes or []
    ):
        if object_type == "commit":
            commit_cache[commit] = None
        elif object_type == "missing":
            commit_cache[commit] = _missing_commit_error(commit, branch)

    lookups: list[tuple[str, str, str, str]] = []
    for backend, commit, script in pending_scripts:
        if commit not in commit_cache or commit_cache[commit] is not None:
            continue
        relative = PurePosixPath(script)
        if str(relative) != script:
            continue
        if backend == "slurm":
            lookups.append((backend, commit, script, f"{commit}:{script}"))
        else:
            parent = "" if relative.parent == PurePosixPath() else str(relative.parent)
            lookups.append((backend, commit, script, f"{commit}:{parent}"))
    objects = _git_cat_file_batch(repo, "--batch", [name for *_, name in lookups])
    for (backend, commit, script, _), (object_type, content) in zip(
        lookups, objects or []
    ):
        key = (backend, commit, script)
        try:
            if object_type == "missing":
                raise ExpctlError(_missing_script_error(backend, commit, script))
            if content is None:
                continue
            if backend == "slurm":
                if object_type != "blob":
                    continue
                verified_nodes, envelope_error = _verify_slurm_script(
                    config, commit, script, content.decode("utf-8", "replace")
                )
            else:
                if object_type != "tree":
                    continue
                mode = _tree_entry_mode(content, PurePosixPath(script).name)
                if mode is None:
                    raise ExpctlError(_missing_script_error(backend, commit, script))
                _verify_local_script_mode(commit, script, mode)
                verified_nodes, envelope_error = None, None
        except ExpctlError as exc:
            script_cache[key] = (None, None, str(exc))
        else:
            script_cache[key] = (verified_nodes, envelope_error, None)


def validate_requests(
    repo: Path, config: Config, experiment_ids: list[str] | None = None
) -> dict[str, Any]:
    """Validate request files, by default all of them, collecting each failure.

    Pinned commits and scripts are verified with the same batched Git queries
    `list` uses, so checking a whole repository stays cheap. A request that
    already has a receipt is only parsed: it can never be submitted again, so
    its pinned script is not held to the current policy and it is reported
    under ``submitted`` rather than ``valid`` or ``invalid``. A closed request
    is not even parsed and is reported under ``closed``.
    """
    if experiment_ids is None:
        requests_dir = repo / config.root / "requests"
        checked = sorted(path.stem for path in requests_dir.glob("*.toml"))
    else:
        checked = list(experiment_ids)
    loaded: list[tuple[str, dict[str, Any]]] = []
    failures: dict[str, str] = {}
    submitted: list[str] = []
    closed: list[str] = []
    for experiment_id in checked:
        if closure_path(repo, config, experiment_id).is_file():
            closed.append(experiment_id)
            continue
        try:
            data, _ = load_request(repo, config, experiment_id, check_git=False)
        except ExpctlError as exc:
            failures[experiment_id] = str(exc)
        else:
            if _awaits_submission(repo, config, experiment_id):
                loaded.append((experiment_id, data))
            else:
                submitted.append(experiment_id)

    commit_cache: dict[str, str | None] = {}
    script_cache: dict[tuple[str, str, str], _ScriptCacheEntry] = {}
    _prefill_git_caches(
        repo,
        config,
        [data for _, data in loaded],
        commit_cache=commit_cache,
        script_cache=script_cache,
    )
    valid: list[dict[str, Any]] = []
    for experiment_id, data in loaded:
        try:
            verified_nodes = _validate_request_git(
                repo,
                config,
                data,
                commit_cache=commit_cache,
                script_cache=script_cache,
            )
        except ExpctlError as exc:
            failures[experiment_id] = str(exc)
        else:
            valid.append(
                {
                    "experiment_id": experiment_id,
                    "backend": _execution_table(data)[0],
                    "verified_max_concurrent_nodes": verified_nodes,
                }
            )
    return {
        "checked": checked,
        "valid": valid,
        "invalid": [
            {"experiment_id": experiment_id, "error": failures[experiment_id]}
            for experiment_id in checked
            if experiment_id in failures
        ],
        "submitted": submitted,
        "closed": closed,
    }


def _request_hash(path: Path) -> str:
    try:
        content = path.read_bytes()
    except OSError as exc:
        raise ExpctlError(
            f"could not read request for hashing at {path}: {exc}"
        ) from exc
    return hashlib.sha256(content).hexdigest()


def _new_worktree_name(repo: Path, experiment_id: str) -> str:
    repository_name = re.sub(r"[^A-Za-z0-9._-]+", "-", repo.name).strip("-._")
    repository_name = repository_name.lower() or "experiment"
    short_name = experiment_id.split("-", 1)[1]
    return _plain_name(f"{repository_name}-{short_name}", "generated code.worktree")


def _uncommitted_changes(repo: Path) -> list[str]:
    result = _run(
        [
            "git",
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "--ignore-submodules=none",
        ],
        cwd=repo,
    )
    return [line for line in result.stdout.splitlines() if line]


def _dated_experiment_id(value: str) -> str:
    """Prefix a bare short name with today's date; leave anything else as is."""
    if ID_RE.fullmatch(value) or not SHORT_NAME_RE.fullmatch(value):
        return value
    return f"{dt.date.today():%Y%m%d}-{value}"


def _uncommitted_code(repo: Path, config: Config) -> list[str]:
    """Uncommitted changes, leaving out requests and results.

    `submit` reads those from this checkout and not from the pinned commit, so
    a draft or a report does not keep the next request from being pinned.
    """
    root = PurePosixPath(config.root)
    records = (f"{root / 'requests'}/", f"{root / 'results'}/")
    return [
        line
        for line in _uncommitted_changes(repo)
        if not all(
            name.strip('"').startswith(records) for name in line[3:].split(" -> ")
        )
    ]


def _template_path(repo: Path, config: Config) -> Path:
    path = repo / config.root / "templates" / "request.toml"
    if not path.is_file():
        raise ExpctlError(f"no request template at {path}; run `expctl init`")
    return path


def _read_toml(path: Path) -> tuple[str, dict[str, Any]]:
    """The text of a request or template with its line endings, and its values."""
    try:
        with path.open(encoding="utf-8", newline="") as handle:
            source = handle.read()
        return source, tomllib.loads(source)
    except tomllib.TOMLDecodeError as exc:
        raise ExpctlError(f"invalid TOML in {path}: {exc}") from exc
    except (OSError, UnicodeError) as exc:
        raise ExpctlError(f"could not read {path}: {exc}") from exc


def _toml_path(key: str) -> tuple[str, ...]:
    """The names in a possibly dotted and quoted TOML key."""
    path: list[str] = []
    value: Any = tomllib.loads(f"{key} = 0")
    while isinstance(value, dict):
        ((name, value),) = value.items()
        path.append(name)
    return tuple(path)


def _scan_toml(
    source: str,
) -> tuple[
    dict[tuple[str, ...], tuple[int, int, int, int]], dict[tuple[str, ...], int]
]:
    """Find what a valid TOML document assigns, and where its tables end.

    A key maps to where its line starts, where its value starts and ends, and
    where the next line starts. A table maps to where another key fits.
    """
    assignments: dict[tuple[str, ...], tuple[int, int, int, int]] = {}
    tables: dict[tuple[str, ...], int] = {(): 0}
    table: tuple[str, ...] = ()
    position = 0
    while position < len(source):
        if header := TOML_HEADER_RE.match(source, position):
            table = _toml_path(header.group(1))
            tables[table] = position = header.end()
        elif key := TOML_ASSIGNMENT_RE.match(source, position):
            start, position = position, key.end()
            value_end = position
            depth = 0
            while token := TOML_TOKEN_RE.match(source, position):
                text = token.group()
                if not depth and (text.startswith("#") or text.endswith("\n")):
                    break
                position = token.end()
                depth += (text in "[{") - (text in "]}")
                if not text.isspace() and not text.startswith("#"):
                    value_end = position
            position = source.find("\n", position) + 1 or len(source)
            path = (*table, *_toml_path(key.group(1)))
            assignments[path] = (start, key.end(), value_end, position)
            tables[table] = position
        else:
            position = source.find("\n", position) + 1 or len(source)
    return assignments, tables


def _toml_value(value: Any, newline: str) -> str:
    """Write a value the way a person would in a request file."""
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, str):
        if "\n" not in value:
            return json.dumps(value, ensure_ascii=False)
        lines = [json.dumps(line, ensure_ascii=False) for line in value.split("\n")]
        text = newline.join(line[1:-1].replace('\\"', '"') for line in lines)
        text = text.replace('"""', '""\\"')
        return f'"""{newline}{text}"""'
    if isinstance(value, list):
        items = [_toml_value(item, newline) for item in value]
        line = f"[{', '.join(items)}]"
        if len(line) <= 88 or len(items) < 2:
            return line
        return newline.join(["[", *(f"  {item}," for item in items), "]"])
    return str(value)


def _with_fields(source: str, changes: dict[tuple[str, ...], Any], *, name: str) -> str:
    """Set fields of the TOML document `source`, or remove those set to None.

    Everything else keeps its bytes: comments, order, and line endings.
    """
    expected = tomllib.loads(source)
    newline = "\r\n" if "\r\n" in source else "\n"
    for path, value in changes.items():
        *table, key = path
        values = expected
        for part in table:
            values = values.setdefault(part, {})
        assignments, tables = _scan_toml(source)
        if value is None:
            values.pop(key, None)
            if path in assignments:
                start, _, _, end = assignments[path]
                source = source[:start] + source[end:]
            continue
        values[key] = value
        text = _toml_value(value, newline)
        if path in assignments:
            _, start, end, _ = assignments[path]
            source = source[:start] + text + source[end:]
            continue
        line = f"{key} = {text}{newline}"
        position = tables.get(tuple(table))
        if position is None:
            line = f"{newline}[{'.'.join(table)}]{newline}{line}"
            # A subtable goes below its table, a new table to the end.
            parent = tuple(table[:-1])
            position = tables.get(parent, len(source)) if parent else len(source)
        if position and source[position - 1] != "\n":
            line = newline + line
        source = source[:position] + line + source[position:]
    # Make sure that this changed what it should and nothing else.
    try:
        unchanged = tomllib.loads(source) == expected
    except tomllib.TOMLDecodeError:
        unchanged = False
    if not unchanged:
        fields = ", ".join(".".join(path) for path in changes)
        raise ExpctlError(f"could not change {fields} in {name}; edit it by hand")
    return source


def _field_path(request: dict[str, Any], name: str) -> tuple[str, ...]:
    """The place of a field that somebody calls `title`, `env.SEED`, or `metrics`."""
    backend, _ = _execution_table(request)
    path = tuple(name.split("."))
    if path[0] in BACKEND_FIELDS:
        path = (backend, *path)
    elif path[0] in {"log_glob", "metrics"}:
        path = ("outputs", *path)
    if path[0] == "code" or path == ("id",):
        raise ExpctlError(
            f"{name} cannot be set; `expctl pin` moves a request to the current "
            "HEAD, and `expctl new <name> --from` copies it under another ID"
        )
    known = path in FIELD_TYPES and path[0] not in {"slurm", "local"} - {backend}
    is_env = len(path) == 3 and path[:2] == (backend, "env")
    if not (known or is_env or (len(path) == 2 and path[0] == "notes")):
        raise ExpctlError(
            f"unknown field: {name}; a {backend} request has title, question, "
            "decision_rule, script, env.NAME, "
            + ("max_concurrent_nodes, " if backend == "slurm" else "args, gpus, ")
            + "log_glob, metrics, and notes.NAME"
        )
    return path


def _field_changes(
    request: dict[str, Any], fields: list[tuple[str, str | None]]
) -> dict[tuple[str, ...], Any]:
    """Turn `NAME=VALUE` texts into values of the type each field has.

    A list is a TOML array or words separated as in a shell. None as the text
    removes the field.
    """
    changes: dict[tuple[str, ...], Any] = {}
    for name, text in fields:
        path = _field_path(request, name)
        current = _lookup(request, path)
        if text is None:
            if current is None and path not in changes:
                raise ExpctlError(f"the request has no {name}")
            changes[path] = None
            continue
        kind = FIELD_TYPES.get(path) or (
            "text"
            if current is None or isinstance(current, str)
            else "list"
            if isinstance(current, list)
            else "number"
        )
        try:
            if kind == "text":
                changes[path] = text
            elif kind == "list" and not text.lstrip().startswith("["):
                changes[path] = shlex.split(text)
            else:
                changes[path] = tomllib.loads(f"value = {text}")["value"]
        except ValueError as exc:
            raise ExpctlError(f"{name} needs a {kind}, not {text!r}: {exc}") from exc
    return changes


def _changed_fields(
    before: dict[str, Any], after: dict[str, Any], paths: Iterable[tuple[str, ...]]
) -> list[dict[str, Any]]:
    """The fields among `paths` that differ, with their old and new values."""
    return [
        {"field": ".".join(path), "before": old, "after": new}
        for path in paths
        if (old := _lookup(before, path)) != (new := _lookup(after, path))
    ]


def _refuse_uncommitted(uncommitted: list[str]) -> None:
    preview = "\n  - ".join(uncommitted[:10])
    suffix = "\n  - ..." if len(uncommitted) > 10 else ""
    raise ExpctlError(
        "uncommitted changes are not included in the pinned HEAD commit:\n"
        f"  - {preview}{suffix}\n"
        "commit or stash them first, or rerun with --allow-dirty"
    )


def _head_commit(repo: Path) -> tuple[str, str | None]:
    """The HEAD commit and its branch, or None for a detached HEAD."""
    commit = _git_text(repo, "rev-parse", "HEAD").strip()
    if not COMMIT_RE.fullmatch(commit):
        raise ExpctlError(f"Git returned an invalid HEAD commit: {commit!r}")
    branch = _run(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"], cwd=repo, check=False
    )
    return commit, branch.stdout.strip() or None


def new_request(
    repo: Path,
    config: Config,
    experiment_id: str,
    *,
    allow_dirty: bool = False,
    title: str | None = None,
    source_id: str | None = None,
    fields: list[tuple[str, str | None]] | None = None,
) -> dict[str, Any]:
    """Create a request pinned to HEAD from the template or another request.

    With `source_id`, every setting is copied from that request; only the ID,
    branch, commit, and worktree name are replaced, and any rerun provenance is
    dropped because the copy pins different code. `title` and `fields` (see
    `_field_changes`) are applied on top.
    """
    experiment_id = _dated_experiment_id(experiment_id)
    destination = request_path(repo, config, experiment_id)
    if destination.exists():
        raise ExpctlError(f"request already exists: {destination}")
    uncommitted = _uncommitted_code(repo, config)
    if uncommitted and not allow_dirty:
        _refuse_uncommitted(uncommitted)
    if source_id is not None:
        _, source_path = load_request(
            repo, config, source_id, check_git=False, check_placeholders=False
        )
    else:
        source_path = _template_path(repo, config)
    template, before = _read_toml(source_path)

    commit, current_branch = _head_commit(repo)
    branch = current_branch or "detached-head"
    worktree = _new_worktree_name(repo, experiment_id)
    changes: dict[tuple[str, ...], Any] = {
        ("id",): experiment_id,
        ("code", "branch"): branch,
        ("code", "commit"): commit,
        ("code", "worktree"): worktree,
        ("rerun_of",): None,
        ("rerun_reason",): None,
    }
    requested = _field_changes(before, fields or [])
    if title is not None:
        requested = {("title",): title} | requested
    content = _with_fields(template, changes | requested, name=source_path.name)
    _exclusive_write_text(destination, content)
    try:
        after, _ = load_request(
            repo, config, experiment_id, check_git=False, check_placeholders=False
        )
    except ExpctlError:
        destination.unlink(missing_ok=True)
        raise
    result: dict[str, Any] = {
        "experiment_id": experiment_id,
        "path": str(destination.relative_to(repo)).replace("\\", "/"),
        "branch": branch,
        "commit": commit,
        "worktree": worktree,
        "uncommitted_changes": uncommitted,
        "changed": _changed_fields(before, after, requested),
    }
    if source_id is not None:
        result["copied_from"] = source_id
    return result


def _edit_request(
    repo: Path,
    config: Config,
    experiment_id: str,
    choose: Callable[[dict[str, Any]], dict[tuple[str, ...], Any]],
) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    """Change the fields that `choose` picks in a request that was never submitted.

    Returns the file and the request before and after.
    """
    path = request_path(repo, config, experiment_id)
    if not path.is_file():
        raise ExpctlError(f"request not found: {path}")
    if _has_receipt(repo, config, experiment_id):
        raise ExpctlError(
            f"{experiment_id} was already submitted, so its request must not "
            "change; to run its settings, or some of them, on the current HEAD: "
            f"expctl new <name> --from {experiment_id}"
        )
    _refuse_finished_request(repo, config, experiment_id)
    source, before = _read_toml(path)
    content = _with_fields(source, choose(before), name=path.name)
    after = tomllib.loads(content)
    validate_request(
        after,
        path=path,
        repo=repo,
        config=config,
        check_git=False,
        check_placeholders=False,
    )
    if content != source:
        _atomic_write_text(path, content)
    return path, before, after


def set_fields(
    repo: Path,
    config: Config,
    experiment_id: str,
    fields: list[tuple[str, str | None]],
) -> dict[str, Any]:
    """Change settings of a request that was never submitted."""
    changes: dict[tuple[str, ...], Any] = {}

    def choose(request: dict[str, Any]) -> dict[tuple[str, ...], Any]:
        changes.update(_field_changes(request, fields))
        return changes

    path, before, after = _edit_request(repo, config, experiment_id, choose)
    return {
        "experiment_id": experiment_id,
        "path": str(path.relative_to(repo)).replace("\\", "/"),
        "changed": _changed_fields(before, after, changes),
    }


def _pin_request(
    repo: Path, config: Config, experiment_id: str, values: dict[str, str]
) -> dict[str, Any]:
    changes = {("code", key): value for key, value in values.items()}
    path, before, after = _edit_request(
        repo, config, experiment_id, lambda _: dict(changes)
    )
    return {
        "experiment_id": experiment_id,
        "path": str(path.relative_to(repo)).replace("\\", "/"),
        "previous_commit": _lookup(before, ("code", "commit")),
        "changed": before != after,
    }


def pin_requests(
    repo: Path,
    config: Config,
    experiment_ids: list[str],
    *,
    allow_dirty: bool = False,
) -> dict[str, Any]:
    """Move requests that were never submitted to the current HEAD.

    Only `code.commit` and `code.branch` change; a detached HEAD leaves the
    branch as it is. Each request is handled on its own, and failures are
    reported in the result.
    """
    uncommitted = _uncommitted_code(repo, config)
    if experiment_ids and uncommitted and not allow_dirty:
        _refuse_uncommitted(uncommitted)
    commit, branch = _head_commit(repo)
    values = {"commit": commit} | ({"branch": branch} if branch else {})
    pinned: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    for experiment_id in experiment_ids:
        try:
            pinned.append(_pin_request(repo, config, experiment_id, values))
        except ExpctlError as exc:
            failed.append({"experiment_id": experiment_id, "error": str(exc)})
    return {
        "commit": commit,
        "branch": branch,
        "requested": experiment_ids,
        "pinned": pinned,
        "failed": failed,
        "uncommitted_changes": uncommitted,
    }


def _doctor_entry(
    name: str,
    ok: bool,
    detail: str,
    *,
    scope: str,
    required: bool = True,
) -> dict[str, Any]:
    return {
        "name": name,
        "ok": ok,
        "detail": detail,
        "scope": scope,
        "required": required,
    }


def doctor_repo(repo: Path) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    git_path = shutil.which("git")
    checks.append(
        _doctor_entry(
            "Git",
            git_path is not None,
            git_path or "not found on PATH",
            scope="repository",
        )
    )

    config: Config | None = None
    try:
        config = load_config(repo)
    except ExpctlError as exc:
        checks.append(
            _doctor_entry("Configuration", False, str(exc), scope="repository")
        )
    else:
        checks.append(
            _doctor_entry(
                "Configuration",
                True,
                str(repo / CONFIG_NAME),
                scope="repository",
            )
        )
        data_root = repo / config.root
        for name, path, kind in (
            ("Request template", data_root / "templates" / "request.toml", "file"),
            ("Requests directory", data_root / "requests", "directory"),
            ("Results directory", data_root / "results", "directory"),
        ):
            ok = path.is_file() if kind == "file" else path.is_dir()
            checks.append(
                _doctor_entry(
                    name,
                    ok,
                    str(path) if ok else f"missing {kind}: {path}",
                    scope="repository",
                )
            )

        worktree_root = (repo / config.worktree_root).resolve()
        location_safe = not (
            worktree_root == repo.resolve() or repo.resolve() in worktree_root.parents
        )
        writable_path = worktree_root
        while not writable_path.exists() and writable_path != writable_path.parent:
            writable_path = writable_path.parent
        writable = writable_path.is_dir() and os.access(writable_path, os.W_OK)
        root_ok = (
            location_safe
            and writable
            and not (worktree_root.exists() and not worktree_root.is_dir())
        )
        reasons: list[str] = []
        if not location_safe:
            reasons.append("must not be inside the repository")
        if not writable:
            reasons.append(f"nearest existing parent is not writable: {writable_path}")
        if worktree_root.exists() and not worktree_root.is_dir():
            reasons.append("path exists but is not a directory")
        detail = str(worktree_root) if root_ok else "; ".join(reasons)
        if os.environ.get(WORKTREE_ROOT_ENV):
            detail += f" (from {WORKTREE_ROOT_ENV})"
        checks.append(
            _doctor_entry("Worktree root", root_ok, detail, scope="repository")
        )

    checks.append(
        _doctor_entry(
            "POSIX locking",
            fcntl is not None,
            "available" if fcntl is not None else "fcntl unavailable",
            scope="execution",
        )
    )
    if config is not None and config.push_results:
        try:
            push_ok, push_detail = True, f"to {_upstream(repo).name}"
            _check_git_identity(repo)
        except ExpctlError as exc:
            push_ok, push_detail = False, str(exc)
        checks.append(
            _doctor_entry(
                "Result push", push_ok, push_detail, scope="execution", required=False
            )
        )
    bash_path = shutil.which("bash")
    checks.append(
        _doctor_entry(
            "bash",
            bash_path is not None,
            bash_path or "not found on PATH",
            scope="local",
        )
    )
    process_identity = _process_start_token(os.getpid())
    checks.append(
        _doctor_entry(
            "Process identity",
            process_identity is not None,
            (
                "Linux /proc start time available"
                if process_identity is not None
                else "Linux /proc process start time unavailable"
            ),
            scope="local",
        )
    )
    host_ok, host_detail = _local_host_role()
    checks.append(_doctor_entry("Execution host", host_ok, host_detail, scope="local"))
    pool, source = _host_gpus(repo)
    if pool is None:
        gpu_detail = f"not assigned to jobs: {source}"
    elif not pool:
        gpu_detail = f"none (from {source})"
    else:
        gpu_detail = f"{','.join(pool)} (from {source})"
        used = _gpu_usage(pool)
        if used:
            gpu_detail += f"; in use: {_gpu_holders_text(used)}"
    checks.append(
        _doctor_entry(
            "GPUs", pool is not None, gpu_detail, scope="local", required=False
        )
    )
    for command in ("sbatch", "squeue", "sacct", "scancel"):
        command_path = shutil.which(command)
        checks.append(
            _doctor_entry(
                command,
                command_path is not None,
                command_path or "not found on PATH",
                scope="slurm",
            )
        )
    scontrol_path = shutil.which("scontrol")
    scontrol_required = bool(config and config.max_total_nodes)
    checks.append(
        _doctor_entry(
            "scontrol",
            scontrol_path is not None,
            scontrol_path
            or (
                "not found on PATH"
                if scontrol_required
                else "not found; only required when node budgeting is enabled"
            ),
            scope="slurm",
            required=scontrol_required,
        )
    )

    repository_ready = all(
        check["ok"]
        for check in checks
        if check["scope"] == "repository" and check["required"]
    )
    local_ready = repository_ready and all(
        check["ok"]
        for check in checks
        if check["scope"] in {"execution", "local"} and check["required"]
    )
    slurm_ready = repository_ready and all(
        check["ok"]
        for check in checks
        if check["scope"] in {"execution", "slurm"} and check["required"]
    )
    return {
        "repository": str(repo),
        "repository_ready": repository_ready,
        "local_ready": local_ready,
        "slurm_ready": slurm_ready,
        "cluster_ready": slurm_ready,
        "checks": checks,
    }


def _worktree_path(
    repo: Path,
    config: Config,
    request: dict[str, Any],
    override_root: Path | None = None,
) -> Path:
    root = (
        override_root.resolve()
        if override_root is not None
        else (repo / config.worktree_root).resolve()
    )
    name = _plain_name(_table(request, "code")["worktree"], "code.worktree")
    worktree = (root / name).resolve()
    repo = repo.resolve()
    if worktree == repo or worktree in repo.parents or repo in worktree.parents:
        raise ExpctlError(
            f"experiment worktree must not overlap the main repository: {worktree}"
        )
    if worktree.parent != root:
        raise ExpctlError(
            f"experiment worktree escapes its configured root: {worktree}"
        )
    return worktree


def _git_common_dir(worktree: Path) -> Path:
    value = _git_text(worktree, "rev-parse", "--git-common-dir").strip()
    path = Path(value)
    return (worktree / path).resolve() if not path.is_absolute() else path.resolve()


def _check_worktree_clean(worktree: Path, allowed_untracked: tuple[str, ...]) -> None:
    result = _run(
        [
            "git",
            "status",
            "--porcelain=v1",
            "--untracked-files=all",
            "--ignored=matching",
            "--ignore-submodules=none",
        ],
        cwd=worktree,
    )
    unsafe: list[str] = []
    for line in result.stdout.splitlines():
        if not line:
            continue
        status, path = line[:2], line[3:]
        if status in {"??", "!!"} and any(
            path == name or path.startswith(f"{name}/") for name in allowed_untracked
        ):
            continue
        unsafe.append(line)
    if unsafe:
        preview = "\n  - ".join(unsafe[:10])
        suffix = "\n  - ..." if len(unsafe) > 10 else ""
        raise ExpctlError(
            f"experiment worktree is not clean: {worktree}\n  - {preview}{suffix}"
        )


def _ensure_worktree(
    repo: Path,
    worktree: Path,
    commit: str,
    *,
    allowed_untracked: tuple[str, ...] = (),
) -> None:
    if worktree.exists():
        if not (worktree / ".git").exists():
            raise ExpctlError(f"existing path is not a Git worktree: {worktree}")
        top_level = Path(_git_text(worktree, "rev-parse", "--show-toplevel").strip())
        if top_level.resolve() != worktree.resolve():
            raise ExpctlError(f"existing path is not a worktree root: {worktree}")
        if _git_common_dir(worktree) != _git_common_dir(repo):
            raise ExpctlError(
                f"existing worktree belongs to a different repository: {worktree}"
            )
        actual = _git_text(worktree, "rev-parse", "HEAD").strip()
        if actual != commit:
            raise ExpctlError(
                f"worktree {worktree} is at {actual}, expected {commit}; "
                "choose a new request/worktree name"
            )
        _check_worktree_clean(worktree, allowed_untracked)
        return
    _run(
        ["git", "worktree", "add", "--detach", str(worktree), commit],
        cwd=repo,
    )
    _check_worktree_clean(worktree, allowed_untracked)


def _ensure_runtime_links(repo: Path, config: Config, worktree: Path) -> dict[str, str]:
    """Symlink the shared runtime directories into the worktree.

    Returns {name: "linked" | "already-linked" | "kept-checkout-dir" | "absent"}.
    An output directory (one listed in `create_missing`, e.g. `logs/`) that the
    checkout itself materialised -- tracked log files, say -- is left in place:
    the job then writes into the worktree copy, which is where `collect` reads.
    An input directory in that state is an error, because the job would read
    the checkout's copy instead of the shared data.
    """
    status: dict[str, str] = {}
    for name in config.shared_dirs:
        source = repo / name
        destination = worktree / name
        if name in config.create_missing:
            source.mkdir(exist_ok=True)
        if not source.exists():
            status[name] = "absent"
            continue
        if destination.is_symlink() or destination.exists():
            try:
                same = destination.resolve() == source.resolve()
            except OSError:
                same = False
            if same:
                status[name] = "already-linked"
                continue
            if (
                name in config.create_missing
                and destination.is_dir()
                and not destination.is_symlink()
            ):
                status[name] = "kept-checkout-dir"
                continue
            raise ExpctlError(f"runtime link destination already exists: {destination}")
        destination.symlink_to(source.resolve(), target_is_directory=True)
        status[name] = "linked"
    return status


def _check_requirements(worktree: Path, request: dict[str, Any]) -> None:
    requirements = request.get("notes", {}).get("requirements", [])
    missing = [item for item in requirements if not (worktree / item).exists()]
    if missing:
        rendered = "\n  - ".join(missing)
        raise ExpctlError(f"required runtime paths are missing:\n  - {rendered}")


def _slurm_reservations(repo: Path) -> tuple[set[str], int]:
    user = os.environ.get("USER") or getpass.getuser()
    result = _run(
        [
            "squeue",
            "-r",
            "-u",
            user,
            "-h",
            "-t",
            "PENDING,RUNNING,COMPLETING,CONFIGURING,SUSPENDED,RESIZING",
            "-o",
            "%T|%N|%D",
        ],
        cwd=repo,
    )
    active_nodes: set[str] = set()
    pending_nodes = 0
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        state, node_expression, node_count_text = line.split("|", 2)
        node_count = int(node_count_text.strip())
        if state.strip() == "PENDING":
            pending_nodes += node_count
            continue
        expression = node_expression.strip()
        if not expression or expression in {"(null)", "N/A"}:
            raise ExpctlError("could not determine nodes for an active SLURM job")
        expanded = _run(
            ["scontrol", "show", "hostnames", expression], cwd=repo
        ).stdout.splitlines()
        active_nodes.update(node.strip() for node in expanded if node.strip())
    return active_nodes, pending_nodes


def _check_node_budget(repo: Path, config: Config, requested: int) -> dict[str, int]:
    active_nodes, pending_nodes = _slurm_reservations(repo)
    reserved = len(active_nodes) + pending_nodes
    if reserved + requested > config.max_total_nodes:
        raise ExpctlTryLater(
            f"SLURM node budget would exceed {config.max_total_nodes}: "
            f"active={len(active_nodes)}, pending_reservations={pending_nodes}, "
            f"request={requested}. Wait or submit manually with an approved hold."
        )
    return {
        "active_nodes": len(active_nodes),
        "pending_reservations": pending_nodes,
        "requested_nodes": requested,
    }


def _git_metadata_path(repo: Path, name: str) -> Path:
    """Where expctl keeps a file of its own in this checkout's Git directory."""
    path = Path(_git_text(repo, "rev-parse", "--git-path", name).strip())
    return (path if path.is_absolute() else repo / path).resolve()


@contextlib.contextmanager
def _git_metadata_lock(repo: Path, name: str, purpose: str) -> Iterator[None]:
    if fcntl is None:
        raise ExpctlError(
            f"safe {purpose} locking requires POSIX fcntl; run on the execution host"
        )
    lock_path = _git_metadata_path(repo, name)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with lock_path.open("a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except OSError as exc:
        raise ExpctlError(f"could not acquire {purpose} lock: {exc}") from exc


@contextlib.contextmanager
def _node_budget_guard(repo: Path) -> Iterator[None]:
    """Serialize expctl's check-and-submit window within one Git checkout."""
    with _git_metadata_lock(repo, "expctl-submit.lock", "node-budget submission"):
        yield


@contextlib.contextmanager
def _worktree_submission_guard(repo: Path, worktree: Path) -> Iterator[None]:
    digest = hashlib.sha256(str(worktree).encode("utf-8")).hexdigest()[:20]
    with _git_metadata_lock(
        repo, f"expctl-worktree-{digest}.lock", "worktree submission"
    ):
        yield


@contextlib.contextmanager
def _result_collection_guard(repo: Path, experiment_id: str) -> Iterator[None]:
    """Serialize receipt and result lifecycle writes for one experiment."""
    with _git_metadata_lock(
        repo, f"expctl-collect-{experiment_id}.lock", "result lifecycle update"
    ):
        yield


def _receipt_claim_worktree(
    receipt: dict[str, Any], receipt_path: Path, *, operation: str
) -> Path:
    value = receipt.get("worktree")
    if not isinstance(value, str) or not value or not Path(value).is_absolute():
        raise ExpctlError(
            f"cannot safely {operation} while receipt has no valid absolute "
            f"worktree: {receipt_path}"
        )
    try:
        return Path(value).resolve()
    except OSError as exc:
        raise ExpctlError(
            f"cannot safely {operation} while receipt worktree cannot be "
            f"resolved: {receipt_path}: {exc}"
        ) from exc


def _check_worktree_available(
    repo: Path,
    config: Config,
    worktree: Path,
    experiment_id: str,
) -> None:
    """Refuse to share one worktree with another queued or uncertain run."""
    receipts_root = repo / config.root / "results"
    for other_path in receipts_root.glob("*/receipt.json"):
        if other_path.parent.name == experiment_id:
            continue
        try:
            other = _load_receipt(other_path)
        except ExpctlError as exc:
            raise ExpctlError(
                f"cannot safely determine worktree availability while receipt "
                f"is unreadable: {other_path}: {exc}"
            ) from exc
        other_worktree = _receipt_claim_worktree(
            other,
            other_path,
            operation="determine worktree availability",
        )
        same_worktree = other_worktree == worktree.resolve()
        if not same_worktree:
            continue
        other_id = other.get("experiment_id", other_path.parent.name)
        # Closing an experiment says that its job is over. A job that can be
        # checked from here still has to be finished, but one that cannot no
        # longer holds the worktree.
        closed = closure_path(repo, config, other_path.parent.name).is_file()
        job_id = other.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            if closed:
                continue
            raise ExpctlError(
                f"worktree {worktree} is claimed by {other_id} with an "
                f"unconfirmed submission ({other.get('status', 'invalid')})"
            )
        backend = _receipt_backend(other)
        if backend == "local":
            if host_error := _local_host_error(other):
                if closed:
                    continue
                raise ExpctlError(
                    f"worktree {worktree} is claimed by {other_id}: {host_error}"
                )
            active = _local_process_running(
                other, other_path.parent / "local-status.json"
            )
        else:
            try:
                active = bool(_queue_status(repo, job_id))
            except ExpctlError:
                if closed:
                    continue
                raise
        if active:
            raise ExpctlTryLater(
                f"worktree {worktree} is still used by {other_id} (job {job_id})"
            )


def build_sbatch_command(
    request: dict[str, Any], policy_options: tuple[str, ...] = ()
) -> list[str]:
    slurm = _table(request, "slurm")
    env = slurm.get("env", {})
    command = ["sbatch", "--parsable"]
    if env:
        exports = ",".join(f"{key}={value}" for key, value in sorted(env.items()))
        command.append(f"--export=ALL,{exports}")
    command.extend(policy_options)
    command.append(slurm["script"])
    return command


def build_local_command(request: dict[str, Any]) -> list[str]:
    backend, local = _execution_table(request)
    if backend != "local":
        raise ExpctlError("build_local_command requires a [local] request")
    script = str(local["script"]).replace("\\", "/")
    return [f"./{script}", *local.get("args", [])]


def _sbatch_environment() -> tuple[dict[str, str], list[str]]:
    """Prevent ambient SBATCH_* options from overriding the pinned script."""
    removed = sorted(key for key in os.environ if key.startswith("SBATCH_"))
    environment = {
        key: value for key, value in os.environ.items() if key not in removed
    }
    return environment, removed


def _receipt_backend(receipt: dict[str, Any]) -> str:
    backend = receipt.get("backend", "slurm")
    if backend not in {"slurm", "local"}:
        raise ExpctlError(f"submission receipt has unsupported backend: {backend}")
    return str(backend)


def _local_host_error(receipt: dict[str, Any]) -> str | None:
    recorded = receipt.get("hostname")
    if not isinstance(recorded, str) or not recorded:
        return "local submission receipt has no execution hostname"
    current = socket.gethostname()
    if recorded != current:
        return (
            f"local job belongs to host {recorded}, but this host is {current}; "
            f"run the command on {recorded}"
        )
    return None


def _slurmd_running(proc: Path = Path("/proc")) -> bool:
    try:
        entries = list(proc.iterdir())
    except OSError:
        return False
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            if (entry / "comm").read_text(encoding="utf-8").strip() == "slurmd":
                return True
        except (OSError, UnicodeError):
            continue
    return False


def _local_host_role() -> tuple[bool, str]:
    """Whether local jobs may run on this host, and why.

    A host with SLURM's client tools but no slurmd is where people submit
    jobs, not where jobs run. Anything slurmd started (a batch script, an
    srun step, an interactive allocation) carries SLURMD_NODENAME.
    """
    if shutil.which("sbatch") is None:
        return True, "no SLURM client tools on PATH"
    node = os.environ.get("SLURMD_NODENAME")
    if node:
        return True, f"inside a SLURM allocation on {node}"
    if _slurmd_running():
        return True, "slurmd runs on this host"
    return False, "SLURM login node: sbatch is on PATH, but no slurmd runs here"


def _host_gpus(repo: Path) -> tuple[list[str] | None, str]:
    """The GPUs local jobs may claim on this host, and where the list came from.

    A set CUDA_VISIBLE_DEVICES is the pool: it is what a SLURM allocation
    grants, and how to keep some of a workstation's GPUs away from expctl.
    Otherwise the pool is every GPU nvidia-smi reports. None means the GPUs
    could not be listed.
    """
    visible = os.environ.get("CUDA_VISIBLE_DEVICES")
    if visible is not None:
        gpus = [item.strip() for item in visible.split(",") if item.strip()]
        return gpus, "CUDA_VISIBLE_DEVICES"
    if shutil.which("nvidia-smi") is None:
        return None, "nvidia-smi is not on PATH"
    try:
        result = _run(
            ["nvidia-smi", "--query-gpu=index", "--format=csv,noheader"],
            cwd=repo,
            check=False,
        )
    except ExpctlError as exc:
        return None, str(exc)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        return None, f"nvidia-smi failed: {detail or result.returncode}"
    gpus = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    return gpus, "nvidia-smi"


def _gpu_lock_path(gpu: str) -> Path:
    # GPU numbers inside a SLURM allocation count only what the job was
    # granted, so two allocations on one node can each have a GPU 0.
    job = os.environ.get("SLURM_JOB_ID")
    scope = f"slurm-{job}" if job else "host"
    return GPU_LOCK_DIR / re.sub(r"[^A-Za-z0-9_.-]", "_", f"{scope}-gpu-{gpu}.lock")


def _open_gpu_lock(path: Path) -> int:
    """Open a GPU lock that every user on the host can lock and annotate.

    An existing lock is opened without O_CREAT, which protected_regular
    refuses for another user's file in a sticky directory.
    """
    try:
        return os.open(path, os.O_RDWR)
    except FileNotFoundError:
        pass
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o666)
    except FileExistsError:
        return os.open(path, os.O_RDWR)
    with contextlib.suppress(OSError):
        os.fchmod(descriptor, 0o666)
    return descriptor


def _gpu_holder(descriptor: int) -> str:
    try:
        holder = json.loads(os.pread(descriptor, 4096, 0).decode("utf-8"))
        return f"{holder['experiment_id']} ({holder['user']}, {holder['repository']})"
    except (OSError, UnicodeError, ValueError, KeyError, TypeError):
        return "another local job"


def _gpu_usage(pool: list[str]) -> dict[str, str]:
    """Which GPUs in the pool local jobs hold right now, and who holds them."""
    used: dict[str, str] = {}
    if fcntl is None:
        return used
    for gpu in pool:
        try:
            descriptor = os.open(_gpu_lock_path(gpu), os.O_RDONLY)
        except OSError:
            continue
        try:
            fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            used[gpu] = _gpu_holder(descriptor)
        finally:
            os.close(descriptor)
    return used


def _gpu_holders_text(holders: dict[str, str]) -> str:
    """Describe {gpu: holder} as `GPU 0,1 by <holder>; GPU 2 by <holder>`."""
    grouped: dict[str, list[str]] = {}
    for gpu, holder in holders.items():
        grouped.setdefault(holder, []).append(gpu)
    return "; ".join(f"GPU {','.join(gpus)} by {who}" for who, gpus in grouped.items())


def _claim_gpus(
    repo: Path, experiment_id: str, wanted: int | None
) -> tuple[list[str] | None, tuple[int, ...]]:
    """Lock `wanted` free GPUs on this host for one job; None wants them all.

    Returns the claimed GPUs and their locked descriptors. The job's
    supervisor inherits the descriptors, so the claim lasts exactly as long
    as the job. The GPUs are None, leaving the job's environment alone, only
    when the host's GPUs cannot be listed and the job did not ask for any
    number of them.
    """
    pool, source = _host_gpus(repo)
    if pool is None:
        if wanted is None:
            return None, ()
        if wanted == 0:
            return [], ()
        raise ExpctlError(
            f"the job needs {wanted} GPU(s), but expctl cannot list this host's "
            f"GPUs ({source}); set CUDA_VISIBLE_DEVICES to the GPUs it may use"
        )
    count = len(pool) if wanted is None else wanted
    if count > len(pool):
        raise ExpctlError(
            f"the job needs {count} GPU(s), but this host has {len(pool)} "
            f"(from {source})"
        )
    if count == 0:
        return [], ()
    if fcntl is None:
        raise ExpctlError("local execution requires a Linux compute node")
    try:
        GPU_LOCK_DIR.mkdir(mode=0o777, exist_ok=True)
    except OSError as exc:
        raise ExpctlError(f"could not create {GPU_LOCK_DIR}: {exc}") from exc
    with contextlib.suppress(OSError):  # Only the directory's owner can do this.
        os.chmod(GPU_LOCK_DIR, 0o1777)

    claimed: list[str] = []
    descriptors: list[int] = []
    busy: dict[str, str] = {}
    try:
        for gpu in pool:
            if len(claimed) == count:
                break
            path = _gpu_lock_path(gpu)
            try:
                descriptor = _open_gpu_lock(path)
            except OSError as exc:
                raise ExpctlError(f"could not open GPU lock {path}: {exc}") from exc
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                busy[gpu] = _gpu_holder(descriptor)
                os.close(descriptor)
                continue
            except OSError as exc:
                os.close(descriptor)
                raise ExpctlError(f"could not lock GPU {gpu}: {exc}") from exc
            descriptors.append(descriptor)
            claimed.append(gpu)
        if len(claimed) < count:
            in_use = _gpu_holders_text(busy)
            hint = (
                "; a [local] request without gpus claims every GPU, so set "
                "[local] gpus to share the host"
                if wanted is None
                else "; submit it again once they are free"
            )
            raise ExpctlTryLater(
                f"the job needs {count} GPU(s), but only {len(claimed)} of "
                f"{len(pool)} are free (from {source}); in use: {in_use}{hint}"
            )
        holder = json.dumps(
            {
                "experiment_id": experiment_id,
                "repository": str(repo),
                "user": getpass.getuser(),
                "claimed_at": dt.datetime.now(dt.UTC).isoformat(),
            }
        ).encode("utf-8")
        for descriptor in descriptors:
            with contextlib.suppress(OSError):  # The note only explains refusals.
                os.ftruncate(descriptor, 0)
                os.pwrite(descriptor, holder, 0)
    except BaseException:
        for descriptor in descriptors:
            os.close(descriptor)
        raise
    return claimed, tuple(descriptors)


def _gpu_environment(
    gpus: list[str] | None, request_env: dict[str, str]
) -> dict[str, str]:
    """The variables that confine a local job to the GPUs it claimed."""
    if gpus is None:
        return {}
    environment = {"CUDA_VISIBLE_DEVICES": ",".join(gpus)}
    # Number GPUs the way nvidia-smi and SLURM do, not fastest first.
    if gpus and "CUDA_DEVICE_ORDER" not in {**os.environ, **request_env}:
        environment["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
    return environment


def _local_status_path(repo: Path, config: Config, experiment_id: str) -> Path:
    return result_dir(repo, config, experiment_id) / "local-status.json"


def _process_start_token(pid: int) -> str | None:
    """Return Linux's stable process start tick, when procfs is available."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    closing = stat.rfind(")")
    if closing < 0:
        return None
    fields = stat[closing + 2 :].split()
    return fields[19] if len(fields) > 19 else None


def _process_state(pid: int) -> str | None:
    """Return Linux's one-letter process state, including ``Z`` for zombies."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    closing = stat.rfind(")")
    if closing < 0:
        return None
    fields = stat[closing + 2 :].split()
    return fields[0] if fields else None


def _local_process_running(receipt: dict[str, Any], status_path: Path) -> bool:
    if status_path.is_file():
        return False
    pid = receipt.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid < 1:
        return False
    expected_token = receipt.get("process_start_token")
    if isinstance(expected_token, str):
        actual_token = _process_start_token(pid)
        if actual_token != expected_token:
            return False
    if _process_state(pid) == "Z":
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _local_task_accounting(
    completion: dict[str, Any], tasks: list[Any], job_id: str
) -> dict[str, Any]:
    """Summarize a locally emulated array job the way sacct reports one."""
    jobs: list[dict[str, str]] = []
    details: list[str] = []
    for position, task in enumerate(tasks):
        returncode = task.get("returncode") if isinstance(task, dict) else None
        if not isinstance(returncode, int) or isinstance(returncode, bool):
            return {
                "state": "FAILED",
                "detail": f"invalid task record {position} in local completion status",
                "jobs": [],
            }
        task_job_id = str(task.get("job_id") or f"{job_id}_{position}")
        jobs.append(
            {
                "job_id": task_job_id,
                "state": "COMPLETED" if returncode == 0 else "FAILED",
                "exit_code": f"{returncode}:0",
            }
        )
        if task.get("error"):
            details.append(f"{task_job_id}: {task['error']}")
    if completion.get("error"):
        details.append(str(completion["error"]))
    accounting: dict[str, Any] = {
        "state": _summarize_slurm_states(row["state"] for row in jobs) or "UNKNOWN",
        "jobs": jobs,
        "started_at": completion.get("started_at"),
        "finished_at": completion.get("finished_at"),
    }
    if details:
        accounting["detail"] = "; ".join(details)
    return accounting


def _local_accounting(
    receipt: dict[str, Any], status_path: Path
) -> tuple[dict[str, Any], bool]:
    job_id = str(receipt.get("job_id", "unknown"))
    if status_path.is_file():
        completion = _load_json_object(status_path, "local completion status")
        tasks = completion.get("tasks")
        if isinstance(tasks, list) and tasks:
            return _local_task_accounting(completion, tasks, job_id), False
        returncode = completion.get("returncode")
        if not isinstance(returncode, int) or isinstance(returncode, bool):
            return (
                {
                    "state": "FAILED",
                    "detail": f"invalid returncode in {status_path}",
                    "jobs": [],
                },
                False,
            )
        state = "COMPLETED" if returncode == 0 else "FAILED"
        accounting: dict[str, Any] = {
            "state": state,
            "jobs": [
                {
                    "job_id": job_id,
                    "state": state,
                    "exit_code": f"{returncode}:0",
                }
            ],
            "started_at": completion.get("started_at"),
            "finished_at": completion.get("finished_at"),
        }
        if completion.get("error"):
            accounting["detail"] = completion["error"]
        return accounting, False
    if _local_process_running(receipt, status_path):
        return {"state": "RUNNING", "jobs": []}, True
    if isinstance(receipt.get("cancellation"), dict):
        return (
            {
                "state": "CANCELLED",
                "jobs": [
                    {
                        "job_id": job_id,
                        "state": "CANCELLED",
                        "exit_code": "SIGTERM",
                    }
                ],
            },
            False,
        )
    return (
        {
            "state": "FAILED",
            "detail": "local runner exited without recording a completion status",
            "jobs": [],
        },
        False,
    )


def _local_status_request(
    repo: Path,
    config: Config,
    experiment_id: str,
    receipt: dict[str, Any],
    *,
    checked_at: str,
) -> dict[str, Any]:
    job_id = receipt.get("job_id")
    host_error = _local_host_error(receipt)
    if host_error:
        accounting, running = {"state": "UNKNOWN", "detail": host_error}, False
    else:
        accounting, running = _local_accounting(
            receipt, _local_status_path(repo, config, experiment_id)
        )
    payload: dict[str, Any] = {
        "experiment_id": experiment_id,
        "backend": "local",
        "job_id": job_id,
        "pid": receipt.get("pid"),
        "hostname": receipt.get("hostname"),
        "gpus": receipt.get("gpus"),
        "receipt_status": receipt.get("status"),
        "in_queue": running,
        "queue_counts": {"RUNNING": 1} if running else {},
        "queue": (
            [{"job": job_id, "state": "RUNNING", "reason": ""}] if running else []
        ),
        "checked_at": checked_at,
        "source": "local",
    }
    if not running:
        payload["accounting"] = accounting
        if accounting.get("detail"):
            payload["detail"] = accounting["detail"]
    if isinstance(receipt.get("cancellation"), dict):
        payload["cancellation"] = receipt["cancellation"]
    report = report_path(repo, config, experiment_id)
    if report.is_file():
        payload["report"] = str(report.relative_to(repo)).replace("\\", "/")
    return payload


def _start_local_process(
    repo: Path,
    config: Config,
    experiment_id: str,
    request: dict[str, Any],
    worktree: Path,
    *,
    job_id: str,
    gpus: list[str] | None = None,
    gpu_locks: tuple[int, ...] = (),
) -> dict[str, Any]:
    if fcntl is None or os.name != "posix":
        raise ExpctlError("local execution requires a Linux compute node")
    if _process_start_token(os.getpid()) is None:
        raise ExpctlError(
            "local execution requires Linux /proc process identity support"
        )
    _, local = _execution_table(request)
    relative_script = _relative_path(str(local["script"]), "local.script")
    script = worktree.joinpath(*relative_script.parts)
    if not script.is_file():
        raise ExpctlError(f"local script is missing from the worktree: {script}")
    if not os.access(script, os.X_OK):
        raise ExpctlError(f"local script is not executable: {script}")

    relative_log = _relative_path(
        request["outputs"]["log_glob"].format(job_id=job_id),
        "outputs.log_glob",
    )
    log_path = worktree.joinpath(*relative_log.parts)
    status_path = _local_status_path(repo, config, experiment_id)
    if status_path.exists():
        raise ExpctlError(f"local completion status already exists: {status_path}")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    environment = dict(os.environ)
    environment.update(local.get("env", {}))
    environment.update(_gpu_environment(gpus, local.get("env", {})))
    environment.update(
        {
            "EXPCTL_BACKEND": "local",
            "EXPCTL_EXPERIMENT_ID": experiment_id,
            "EXPCTL_JOB_ID": job_id,
        }
    )
    target_command = [str(script), *local.get("args", [])]
    supervisor_command = [
        sys.executable,
        "-c",
        _LOCAL_RUNNER_CODE,
        str(status_path),
        *target_command,
    ]
    created_log = False
    try:
        with log_path.open("xb") as log_handle:
            created_log = True
            process = subprocess.Popen(
                supervisor_command,
                cwd=worktree,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
                pass_fds=gpu_locks,
            )
    except FileExistsError as exc:
        raise ExpctlError(f"local log already exists: {log_path}") from exc
    except OSError as exc:
        if created_log:
            with contextlib.suppress(OSError):
                log_path.unlink(missing_ok=True)
        raise ExpctlError(f"could not start local experiment: {exc}") from exc
    return {
        "job_id": job_id,
        "pid": process.pid,
        "process_start_token": _process_start_token(process.pid),
        "hostname": socket.gethostname(),
        "local_status_file": str(status_path.relative_to(repo)).replace("\\", "/"),
        "log": str(relative_log),
    }


# #SBATCH options worth re-exporting so a pinned script reads the same
# resource numbers locally as it would under SLURM: (long, short, env names).
_LOCAL_SLURM_PASSTHROUGH: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("--partition", "-p", ("SLURM_JOB_PARTITION",)),
    ("--account", "-A", ("SLURM_JOB_ACCOUNT",)),
    ("--cpus-per-task", "-c", ("SLURM_CPUS_PER_TASK",)),
    ("--ntasks", "-n", ("SLURM_NTASKS", "SLURM_NPROCS")),
    ("--gpus-per-node", "--gpus-per-node", ("SLURM_GPUS_PER_NODE",)),
)
# `%j`, `%A`, and friends in an #SBATCH --output/--error value, with SLURM's
# optional zero-padding width (`%4a`).
SLURM_FILENAME_SPEC_RE = re.compile(r"%(\d*)([A-Za-z%])")
# What SLURM expands `%a` to outside an array job.
_NOT_AN_ARRAY_TASK = "4294967294"


def _sbatch_gpu_count(script_lines: list[str]) -> int:
    """How many GPUs a pinned SLURM script asks for on its one node.

    --gpus-per-node and --gres=gpu count per node, --gpus per job (one node
    here), and --gpus-per-task once per --ntasks. GPU types such as `a100:2`
    are ignored. A script that asks for no GPUs gets none, as under SLURM.
    """

    def counted(option: str, value: str) -> int:
        total = 0
        for item in value.split(","):
            match = re.fullmatch(r"(?:[^:]+:)?(\d+)", item.strip())
            if match is None:
                raise ExpctlError(
                    f"cannot read a GPU count from #SBATCH {option}={value}"
                )
            total += int(match.group(1))
        return total

    counts: list[int] = []
    for long_name, short_name in (
        ("--gpus-per-node", "--gpus-per-node"),
        ("--gpus", "-G"),
    ):
        value = _sbatch_option(script_lines, long_name, short_name)
        if value is not None:
            counts.append(counted(long_name, value))
    gres = _sbatch_option(script_lines, "--gres", "--gres")
    for item in [] if gres is None else gres.split(","):
        name, _, detail = item.strip().partition(":")
        if name == "gpu":  # gpu, gpu:2, gpu:a100, gpu:a100:2
            last = detail.rpartition(":")[2]
            counts.append(int(last) if last.isdigit() else 1)
    per_task = _sbatch_option(script_lines, "--gpus-per-task", "--gpus-per-task")
    if per_task is not None:
        tasks = _sbatch_option(script_lines, "--ntasks", "-n") or "1"
        if not tasks.isdigit():
            raise ExpctlError(f"cannot read a task count from #SBATCH --ntasks={tasks}")
        counts.append(counted("--gpus-per-task", per_task) * int(tasks))
    return max(counts, default=0)


def _local_job_id() -> str:
    """An eight-digit job ID for a SLURM script that expctl runs locally.

    Nothing allocates job IDs on a single host, so one is drawn at random.
    Collisions only matter for readability: log paths live inside the
    experiment's own worktree and each request is submitted once.
    """
    return str(10_000_000 + uuid.uuid4().int % 90_000_000)


def _expand_slurm_filename(pattern: str, fields: dict[str, str]) -> str:
    """Expand an #SBATCH --output/--error value the way SLURM names files."""

    def expand(match: re.Match[str]) -> str:
        width, specifier = match.group(1), match.group(2)
        if specifier == "%":
            return "%"
        value = fields.get(specifier)
        if value is None:  # Leave an unknown specifier visible instead of empty.
            return match.group(0)
        return value.zfill(int(width)) if width and value.isdigit() else value

    return SLURM_FILENAME_SPEC_RE.sub(expand, pattern)


def build_local_slurm_plan(
    request: dict[str, Any],
    script_lines: list[str],
    *,
    worktree: Path,
    experiment_id: str,
    job_id: str,
) -> dict[str, Any]:
    """Describe how a pinned SLURM script runs on this host.

    The #SBATCH preamble stays a block of comments in the script; it is read
    here to reproduce what the scheduler would have done with it: the job
    name, the array task list, the per-task log files, and the SLURM
    environment each task is started with. Array tasks are listed in index
    order and run one at a time, because a single host has no queue to
    spread them over.
    """
    slurm = _table(request, "slurm")
    script = str(slurm["script"]).replace("\\", "/")
    host = socket.gethostname()
    user = getpass.getuser()
    job_name = (
        _sbatch_option(script_lines, "--job-name", "-J") or PurePosixPath(script).name
    )

    environment: dict[str, str] = dict(slurm.get("env", {}))
    environment.update(
        {
            "EXPCTL_BACKEND": "local",
            "EXPCTL_EXPERIMENT_ID": experiment_id,
            "EXPCTL_JOB_ID": job_id,
            "SLURM_CLUSTER_NAME": "local",
            "SLURM_SUBMIT_DIR": str(worktree),
            "SLURM_SUBMIT_HOST": host,
            "SLURM_JOB_NAME": job_name,
            "SLURM_JOB_USER": user,
            "SLURM_JOB_NUM_NODES": "1",
            "SLURM_NNODES": "1",
            "SLURM_JOB_NODELIST": host,
            "SLURM_NODELIST": host,
            "SLURM_NODEID": "0",
            "SLURM_PROCID": "0",
            "SLURM_LOCALID": "0",
        }
    )
    for long_name, short_name, names in _LOCAL_SLURM_PASSTHROUGH:
        value = _sbatch_option(script_lines, long_name, short_name)
        if value is not None:
            environment.update(dict.fromkeys(names, value))

    array = _sbatch_option(script_lines, "--array", "-a")
    task_ids = sorted(set(_array_indexes(array)[0])) if array is not None else []
    output_pattern = _sbatch_option(script_lines, "--output", "-o")
    if output_pattern is None:
        output_pattern = "slurm-%A_%a.out" if task_ids else "slurm-%j.out"
    error_pattern = _sbatch_option(script_lines, "--error", "-e")

    tasks: list[dict[str, Any]] = []
    for task_id in task_ids or [None]:
        task_job_id = job_id if task_id is None else f"{job_id}_{task_id}"
        fields = {
            "A": job_id,
            "a": _NOT_AN_ARRAY_TASK if task_id is None else str(task_id),
            "j": task_job_id,
            "J": task_job_id,
            "N": host,
            "n": "0",
            "s": "0",
            "t": "0",
            "u": user,
            "x": job_name,
        }
        output = _relative_path(
            _expand_slurm_filename(output_pattern, fields), "#SBATCH --output"
        )
        error = (
            None
            if error_pattern is None
            else _relative_path(
                _expand_slurm_filename(error_pattern, fields), "#SBATCH --error"
            )
        )
        task_environment = {"SLURM_JOB_ID": task_job_id, "SLURM_JOBID": task_job_id}
        if task_id is not None:
            task_environment.update(
                {
                    "SLURM_ARRAY_JOB_ID": job_id,
                    "SLURM_ARRAY_TASK_ID": str(task_id),
                    "SLURM_ARRAY_TASK_COUNT": str(len(task_ids)),
                    "SLURM_ARRAY_TASK_MIN": str(task_ids[0]),
                    "SLURM_ARRAY_TASK_MAX": str(task_ids[-1]),
                }
            )
        tasks.append(
            {
                "task_id": task_id,
                "job_id": task_job_id,
                "output": str(output),
                "error": None if error is None or error == output else str(error),
                "env": task_environment,
            }
        )
    return {
        "job_id": job_id,
        "argv": ["bash", script],
        "cwd": str(worktree),
        "env": environment,
        "tasks": tasks,
        "array": array,
    }


def _local_slurm_logs(plan: dict[str, Any]) -> list[str]:
    """Every log file the plan's tasks write, in task order."""
    logs: list[str] = []
    for task in plan["tasks"]:
        logs.extend(path for path in (task["output"], task["error"]) if path)
    return list(dict.fromkeys(logs))


def _local_slurm_warnings(
    request: dict[str, Any],
    plan: dict[str, Any],
    *,
    verified_nodes: int | None,
    job_id: str,
) -> list[str]:
    """Flag what a single host cannot reproduce about a SLURM submission."""
    warnings: list[str] = []
    if verified_nodes is not None and verified_nodes > 1:
        warnings.append(
            f"the script can occupy {verified_nodes} concurrent nodes under SLURM; "
            "this host runs it one task at a time"
        )
    pattern = request["outputs"]["log_glob"].format(job_id=job_id)
    unmatched = [
        log for log in _local_slurm_logs(plan) if not fnmatch.fnmatchcase(log, pattern)
    ]
    if unmatched:
        warnings.append(
            f"outputs.log_glob ({pattern}) does not match "
            + ", ".join(unmatched)
            + "; collect only copies logs the glob matches"
        )
    return warnings


def _start_local_slurm_process(
    repo: Path,
    config: Config,
    experiment_id: str,
    worktree: Path,
    plan: dict[str, Any],
    *,
    gpu_locks: tuple[int, ...] = (),
) -> dict[str, Any]:
    """Start the supervisor that runs a pinned SLURM script on this host.

    Every log the plan names is created here, before anything runs, so a
    submission fails outright instead of part-way through an array when one
    of its log files is already there.
    """
    if fcntl is None or os.name != "posix":
        raise ExpctlError("local execution requires a Linux compute node")
    if _process_start_token(os.getpid()) is None:
        raise ExpctlError(
            "local execution requires Linux /proc process identity support"
        )
    if shutil.which("bash") is None:
        raise ExpctlError("running a SLURM script locally requires bash on PATH")
    script = worktree.joinpath(*_relative_path(plan["argv"][1], "slurm.script").parts)
    if not script.is_file():
        raise ExpctlError(f"pinned script is missing from the worktree: {script}")
    status_path = _local_status_path(repo, config, experiment_id)
    if status_path.exists():
        raise ExpctlError(f"local completion status already exists: {status_path}")

    created: list[Path] = []
    started = False
    try:
        tasks: list[dict[str, Any]] = []
        for task in plan["tasks"]:
            resolved: dict[str, Any] = dict(task)
            for key in ("output", "error"):
                if task[key] is None:
                    continue
                log_path = worktree.joinpath(*PurePosixPath(task[key]).parts)
                log_path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    log_path.touch(exist_ok=False)
                except FileExistsError as exc:
                    raise ExpctlError(f"local log already exists: {log_path}") from exc
                created.append(log_path)
                resolved[key] = str(log_path)
            tasks.append(resolved)
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                _LOCAL_SLURM_RUNNER_CODE,
                str(status_path),
                json.dumps({**plan, "cwd": str(worktree), "tasks": tasks}),
            ],
            cwd=worktree,
            env=dict(os.environ),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            pass_fds=gpu_locks,
        )
        started = True
    except OSError as exc:
        raise ExpctlError(f"could not start local experiment: {exc}") from exc
    finally:
        if not started:
            for log_path in created:
                with contextlib.suppress(OSError):
                    log_path.unlink(missing_ok=True)
    return {
        "job_id": plan["job_id"],
        "pid": process.pid,
        "process_start_token": _process_start_token(process.pid),
        "hostname": socket.gethostname(),
        "local_status_file": str(status_path.relative_to(repo)).replace("\\", "/"),
        "logs": _local_slurm_logs(plan),
    }


def submit_request(
    repo: Path,
    config: Config,
    experiment_id: str,
    *,
    dry_run: bool,
    skip_node_check: bool,
    worktree_root: Path | None,
    backend: str | None = None,
    allow_login_node: bool = False,
) -> dict[str, Any]:
    path = request_path(repo, config, experiment_id)
    if not path.is_file():
        raise ExpctlError(f"request not found: {path}")
    request_hash = _request_hash(path)
    request, path = load_request(repo, config, experiment_id)
    if _request_hash(path) != request_hash:
        raise ExpctlError("request changed while it was being validated")
    receipt_path = result_dir(repo, config, experiment_id) / "receipt.json"
    if receipt_path.exists():
        raise ExpctlError(
            f"receipt already exists: {receipt_path} "
            f"({_receipt_summary(repo, receipt_path)}). A request is submitted "
            f"once; to run it again: expctl rerun {experiment_id}"
        )
    _refuse_finished_request(repo, config, experiment_id)

    request_backend, execution = _execution_table(request)
    if backend == "slurm" and request_backend == "local":
        raise ExpctlError("--backend slurm cannot run a request that declares [local]")
    backend = backend or request_backend
    # A [slurm] request submitted with --backend local keeps its request,
    # worktree, and receipt; only the scheduler is replaced by this host.
    emulate_slurm = backend == "local" and request_backend == "slurm"
    if backend == "local" and skip_node_check:
        raise ExpctlError("--skip-node-check applies only to SLURM submissions")
    if backend == "local":
        host_ok, host_detail = _local_host_role()
        if not host_ok and not allow_login_node:
            instead = (
                "submit it to the cluster without --backend local"
                if emulate_slurm
                else "run expctl inside a SLURM allocation (srun --pty bash)"
            )
            raise ExpctlError(
                f"{host_detail}, so the job would run on the login node; {instead}, "
                "or pass --allow-login-node if this host is meant to run jobs"
            )
    if request_backend == "local" and "CUDA_VISIBLE_DEVICES" in execution.get(
        "env", {}
    ):
        raise ExpctlError(
            "local.env cannot set CUDA_VISIBLE_DEVICES: expctl assigns a local "
            "job its GPUs; set [local] gpus instead"
        )
    code = _table(request, "code")
    worktree = _worktree_path(repo, config, request, worktree_root)
    verified_nodes = None
    plan: dict[str, Any] = {}
    warnings: list[str] = []
    job_id = ""
    gpus_wanted = execution.get("gpus") if request_backend == "local" else None
    if request_backend == "slurm":
        script_lines = _git_text(
            repo, "show", f"{code['commit']}:{execution['script']}"
        ).splitlines()
        verified_nodes, envelope_error = _script_node_envelope(
            script_lines, execution["script"]
        )
        _check_node_envelope(config, execution, verified_nodes, envelope_error)
    if emulate_slurm:
        job_id = _local_job_id()
        plan = build_local_slurm_plan(
            request,
            script_lines,
            worktree=worktree,
            experiment_id=experiment_id,
            job_id=job_id,
        )
        warnings = _local_slurm_warnings(
            request, plan, verified_nodes=verified_nodes, job_id=job_id
        )
        gpus_wanted = _sbatch_gpu_count(script_lines)
        command = plan["argv"]
        execution_environment = None
        cleared_environment = []
    elif backend == "slurm":
        policy_options = tuple(_required_sbatch_options(config.required_script_lines))
        command = build_sbatch_command(request, policy_options)
        execution_environment, cleared_environment = _sbatch_environment()
    else:
        command = build_local_command(request)
        execution_environment = None
        cleared_environment = []
    preview: dict[str, Any] = {
        "experiment_id": experiment_id,
        "backend": backend,
        "commit": code["commit"],
        "worktree": str(worktree),
        "command": command,
    }
    if request_backend == "slurm":
        preview.update(
            {
                "declared_max_concurrent_nodes": execution.get("max_concurrent_nodes"),
                "verified_max_concurrent_nodes": verified_nodes,
            }
        )
    if emulate_slurm:
        preview.update(
            {
                "emulated_backend": "slurm",
                "job_id": job_id,
                "array": plan["array"],
                "log": request["outputs"]["log_glob"].format(job_id=job_id),
                "logs": _local_slurm_logs(plan),
                "warnings": warnings,
            }
        )
    elif backend == "slurm":
        preview["cleared_sbatch_environment"] = cleared_environment
    else:
        preview["log"] = request["outputs"]["log_glob"]
    if dry_run:
        if backend == "local":
            preview["gpus"], probe = _claim_gpus(repo, experiment_id, gpus_wanted)
            for descriptor in probe:
                os.close(descriptor)
        return preview

    attempt_id = uuid.uuid4().hex
    pending: dict[str, Any] = {
        "schema_version": 1,
        "experiment_id": experiment_id,
        "backend": backend,
        "submission_attempt_id": attempt_id,
        "request_sha256": request_hash,
        "branch_label": code["branch"],
        "commit": code["commit"],
        "worktree": str(worktree),
        "started_at": dt.datetime.now(dt.UTC).isoformat(),
        "submitted_by": getpass.getuser(),
        "status": "preparing",
        "command": command,
    }
    if request_backend == "slurm":
        pending.update(
            {
                "declared_max_concurrent_nodes": execution.get("max_concurrent_nodes"),
                "verified_max_concurrent_nodes": verified_nodes,
            }
        )
    if backend == "slurm":
        pending.update(
            {
                "cleared_sbatch_environment": cleared_environment,
                "sbatch_command": command,
            }
        )
    else:
        pending["hostname"] = socket.gethostname()
    if emulate_slurm:
        pending.update(
            {
                "emulated_backend": "slurm",
                "script": execution["script"],
                "array": plan["array"],
                "warnings": warnings,
            }
        )
    try:
        _exclusive_write_text(
            receipt_path, json.dumps(pending, indent=2, sort_keys=True) + "\n"
        )
    except ExpctlError:
        if receipt_path.exists():
            raise ExpctlError(
                f"receipt already exists: {receipt_path} "
                f"({_receipt_summary(repo, receipt_path)}). A request is submitted "
                f"once; to run it again: expctl rerun {experiment_id}"
            ) from None
        raise

    submission_started = False
    gpus: list[str] | None = None
    gpu_locks: tuple[int, ...] = ()
    try:
        if backend == "local":
            gpus, gpu_locks = _claim_gpus(repo, experiment_id, gpus_wanted)
            pending["gpus"] = gpus
            if emulate_slurm:
                plan["env"].update(_gpu_environment(gpus, execution.get("env", {})))
                if gpus:
                    plan["env"].update(
                        {
                            "SLURM_GPUS_ON_NODE": str(len(gpus)),
                            "SLURM_JOB_GPUS": ",".join(gpus),
                        }
                    )
        with _worktree_submission_guard(repo, worktree):
            _check_worktree_available(repo, config, worktree, experiment_id)
            _ensure_worktree(
                repo,
                worktree,
                code["commit"],
                allowed_untracked=config.shared_dirs,
            )
            runtime_dirs = _ensure_runtime_links(repo, config, worktree)
            _check_requirements(worktree, request)

            guard = (
                _node_budget_guard(repo)
                if backend == "slurm" and config.max_total_nodes and not skip_node_check
                else contextlib.nullcontext()
            )
            with guard:
                budget = None
                if (
                    backend == "slurm"
                    and config.max_total_nodes
                    and not skip_node_check
                ):
                    budget = _check_node_budget(
                        repo, config, _budget_nodes(execution, verified_nodes)
                    )
                if _request_hash(path) != request_hash:
                    raise ExpctlError(
                        "request changed while submission was being prepared"
                    )
                _check_worktree_clean(worktree, config.shared_dirs)

                pending["status"] = "submitting"
                pending["runtime_dirs"] = runtime_dirs
                pending["node_budget"] = budget
                pending["submitting_at"] = dt.datetime.now(dt.UTC).isoformat()
                _atomic_write_json(receipt_path, pending)
                local_details: dict[str, Any] = {}
                if backend == "slurm":
                    submission_started = True
                    try:
                        result = _run(command, cwd=worktree, env=execution_environment)
                    except ExpctlError as exc:
                        pending["status"] = "submission_unknown"
                        pending["submission_error"] = str(exc)
                        _atomic_write_json(receipt_path, pending)
                        raise ExpctlError(
                            "sbatch did not return a confirmed job ID; submission "
                            f"outcome is unknown and this request is locked. Inspect "
                            f"{receipt_path} and SLURM before taking further action"
                        ) from exc

                    job_id = result.stdout.strip().split(";", 1)[0]
                    if not job_id or not re.fullmatch(r"\d+(?:_\d+)?", job_id):
                        pending["status"] = "submission_unknown"
                        pending["submission_error"] = (
                            f"could not parse sbatch job ID from: {result.stdout!r}"
                        )
                        _atomic_write_json(receipt_path, pending)
                        raise ExpctlError(
                            "sbatch returned an unrecognized response; submission "
                            f"outcome is unknown and this request is locked. Inspect "
                            f"{receipt_path} and SLURM before taking further action"
                        )
                elif emulate_slurm:
                    local_details = _start_local_slurm_process(
                        repo, config, experiment_id, worktree, plan, gpu_locks=gpu_locks
                    )
                    local_details["log"] = request["outputs"]["log_glob"].format(
                        job_id=job_id
                    )
                    submission_started = True
                else:
                    job_id = f"local-{attempt_id[:12]}"
                    local_details = _start_local_process(
                        repo,
                        config,
                        experiment_id,
                        request,
                        worktree,
                        job_id=job_id,
                        gpus=gpus,
                        gpu_locks=gpu_locks,
                    )
                    submission_started = True

                receipt = dict(pending)
                receipt["job_id"] = job_id
                receipt.update(local_details)
                receipt["submitted_at"] = dt.datetime.now(dt.UTC).isoformat()
                receipt["status"] = "submitted"
                receipt.pop("submitting_at", None)
                try:
                    _atomic_write_json(receipt_path, receipt)
                except ExpctlError as exc:
                    system = "SLURM" if backend == "slurm" else "local"
                    raise ExpctlError(
                        f"{system} job {job_id} was submitted, but its receipt could not "
                        f"be finalized at {receipt_path}; do not submit again: {exc}"
                    ) from exc
                return receipt
    except BaseException:
        if not submission_started:
            try:
                current = _load_receipt(receipt_path)
                if current.get("submission_attempt_id") == attempt_id:
                    receipt_path.unlink(missing_ok=True)
            except (ExpctlError, OSError):
                pass
        raise
    finally:
        # A started job's supervisor holds its own copies of the GPU locks.
        for descriptor in gpu_locks:
            os.close(descriptor)


def requested_experiment_ids(repo: Path, config: Config) -> list[str]:
    """IDs of requests still waiting to be submitted, oldest ID first."""
    requests_dir = repo / config.root / "requests"
    return sorted(
        path.stem
        for path in requests_dir.glob("*.toml")
        if _awaits_submission(repo, config, path.stem)
    )


def submit_requested(
    repo: Path,
    config: Config,
    *,
    dry_run: bool,
    skip_node_check: bool,
    worktree_root: Path | None,
    backend: str | None = None,
    allow_login_node: bool = False,
    experiment_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Submit several requests, continuing past failures.

    These are `experiment_ids` in the given order, or by default every request
    waiting to be submitted, oldest first. Each one is validated and submitted on
    its own, so an invalid request, an exhausted node budget, or a busy GPU
    only skips that request; the others still run. Failures are reported in
    the result.
    """
    requested = (
        requested_experiment_ids(repo, config)
        if experiment_ids is None
        else experiment_ids
    )
    results: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    for experiment_id in requested:
        try:
            results.append(
                submit_request(
                    repo,
                    config,
                    experiment_id,
                    dry_run=dry_run,
                    skip_node_check=skip_node_check,
                    worktree_root=worktree_root,
                    backend=backend,
                    allow_login_node=allow_login_node,
                )
            )
        except ExpctlError as exc:
            failed.append({"experiment_id": experiment_id, "error": str(exc)})
    return {
        "dry_run": dry_run,
        "requested": requested,
        "results": results,
        "failed": failed,
    }


def _queue_statuses(repo: Path, job_ids: list[str]) -> list[dict[str, str]]:
    if not job_ids:
        return []
    result = _run(
        ["squeue", "-r", "-j", ",".join(job_ids), "-h", "-o", "%i|%T|%r"],
        cwd=repo,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        if "invalid job id" not in detail.lower():
            raise ExpctlTryLater(
                f"squeue query failed for jobs {','.join(job_ids)}: {detail}"
            )
        # Completed or purged jobs produce this on some SLURM versions. Keep
        # any stdout rows in case a mixed batch also contained active jobs.
    rows: list[dict[str, str]] = []
    for line in result.stdout.splitlines():
        if not line.strip():
            continue
        job, state, reason = (line.split("|", 2) + ["", ""])[:3]
        rows.append(
            {"job": job.strip(), "state": state.strip(), "reason": reason.strip()}
        )
    return rows


def _queue_status(repo: Path, job_id: str) -> list[dict[str, str]]:
    return _queue_statuses(repo, [job_id])


def status_request(repo: Path, config: Config, experiment_id: str) -> dict[str, Any]:
    payload = _submission_status(repo, config, experiment_id)
    closure = _load_closure(repo, config, experiment_id)
    if closure is not None:
        payload["closed"] = {
            key: closure.get(key) for key in ("closed_at", "closed_by", "reason")
        }
    return payload


def _submission_status(
    repo: Path, config: Config, experiment_id: str
) -> dict[str, Any]:
    request_path(repo, config, experiment_id)  # Validate before using the ID as a path.
    receipt_path = result_dir(repo, config, experiment_id) / "receipt.json"
    if not receipt_path.is_file():
        _refuse_finished_request(repo, config, experiment_id)
        raise ExpctlError(f"not submitted yet: no receipt at {receipt_path}")
    receipt = _load_receipt(receipt_path)
    backend = _receipt_backend(receipt)
    job_id = receipt.get("job_id")
    checked_at = dt.datetime.now(dt.UTC).isoformat()
    if not isinstance(job_id, str) or not job_id:
        payload = {
            "experiment_id": experiment_id,
            "backend": backend,
            "job_id": None,
            "receipt_status": receipt.get("status", "invalid"),
            "in_queue": False,
            "checked_at": checked_at,
            "source": "receipt",
            "detail": receipt.get(
                "submission_error",
                "submission has no confirmed job ID; inspect the receipt before retrying",
            ),
        }
        if isinstance(receipt.get("cancellation"), dict):
            payload["cancellation"] = receipt["cancellation"]
        return payload
    if backend == "local":
        return _local_status_request(
            repo,
            config,
            experiment_id,
            receipt,
            checked_at=checked_at,
        )
    queue_error: str | None = None
    try:
        queue = _queue_status(repo, job_id)
    except ExpctlError as exc:
        queue = []
        queue_error = str(exc)
    counts: dict[str, int] = {}
    for row in queue:
        counts[row["state"]] = counts.get(row["state"], 0) + 1
    payload: dict[str, Any] = {
        "experiment_id": experiment_id,
        "backend": "slurm",
        "job_id": job_id,
        "receipt_status": receipt.get("status"),
        "in_queue": bool(queue),
        "queue_counts": counts,
        "queue": queue,
        "checked_at": checked_at,
        "source": "squeue" if queue else "sacct",
    }
    if isinstance(receipt.get("cancellation"), dict):
        payload["cancellation"] = receipt["cancellation"]
    report = report_path(repo, config, experiment_id)
    if report.is_file():
        payload["report"] = str(report.relative_to(repo)).replace("\\", "/")
    if not queue:
        try:
            accounting = _scheduler_status(repo, job_id)
        except ExpctlError as exc:
            accounting = {"state": "UNKNOWN", "detail": str(exc)}
        payload["accounting"] = accounting
        details: list[str] = []
        if queue_error:
            details.append(f"squeue unavailable ({queue_error}); used sacct")
        if accounting.get("state") == "UNKNOWN" and accounting.get("detail"):
            details.append(f"sacct: {accounting['detail']}")
        if details:
            payload["detail"] = "; ".join(details)
    return payload


TERMINAL_SLURM_STATES = {
    "BOOT_FAIL",
    "CANCELLED",
    "COMPLETED",
    "DEADLINE",
    "FAILED",
    "NODE_FAIL",
    "OUT_OF_MEMORY",
    "PREEMPTED",
    "REVOKED",
    "SPECIAL_EXIT",
    "TIMEOUT",
}


def _status_state(result: dict[str, Any]) -> str:
    receipt_status = str(result.get("receipt_status", "invalid"))
    counts = result.get("queue_counts", {})
    accounting = result.get("accounting", {})
    if receipt_status == "collected" and result.get("report"):
        return "REVIEWED"
    if "closed" in result:
        return "CLOSED"
    if receipt_status == "collected":
        return "COLLECTED"
    if result.get("in_queue"):
        return next(iter(counts)) if len(counts) == 1 else "MIXED"
    if isinstance(accounting, dict) and accounting.get("state"):
        return str(accounting["state"])
    return receipt_status.upper()


def _status_is_terminal(result: dict[str, Any]) -> bool:
    if not result.get("job_id") or result.get("receipt_status") == "collected":
        return True
    if "closed" in result:
        return True
    if result.get("in_queue"):
        return False
    if result.get("backend") == "local":
        # A local job that is not running cannot change state on its own,
        # including the host-mismatch case, so watching it would never end.
        return True
    state = _status_state(result)
    normalized = {
        normalized
        for part in state.split(",")
        if (normalized := _slurm_state_name(part)) is not None
    }
    return bool(normalized) and normalized.issubset(TERMINAL_SLURM_STATES)


def cancel_request(
    repo: Path,
    config: Config,
    experiment_id: str,
    *,
    reason: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    request_path(repo, config, experiment_id)
    if dry_run:
        return _cancel_request_locked(
            repo,
            config,
            experiment_id,
            reason=reason,
            dry_run=True,
        )
    with _result_collection_guard(repo, experiment_id):
        return _cancel_request_locked(
            repo,
            config,
            experiment_id,
            reason=reason,
            dry_run=dry_run,
        )


def _cancel_request_locked(
    repo: Path,
    config: Config,
    experiment_id: str,
    *,
    reason: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Cancel one confirmed job and record who requested it."""
    receipt_path = result_dir(repo, config, experiment_id) / "receipt.json"
    if not receipt_path.is_file():
        raise ExpctlError(f"not submitted yet: no receipt at {receipt_path}")
    receipt = _load_receipt(receipt_path)
    backend = _receipt_backend(receipt)
    job_id = receipt.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        raise ExpctlError(
            "cannot cancel a submission without a confirmed job ID; "
            f"reconcile it with {backend} manually"
        )
    if isinstance(receipt.get("cancellation"), dict):
        cancellation = receipt["cancellation"]
        raise ExpctlError(
            f"cancellation was already requested for job {job_id} at "
            f"{cancellation.get('requested_at', 'an unknown time')}"
        )
    if receipt.get("status") == "collected":
        raise ExpctlError(f"job {job_id} has already been collected")
    if reason is not None:
        reason = reason.strip()
        if not reason:
            raise ExpctlError("cancellation reason must not be empty")

    if backend == "slurm":
        command = ["scancel", job_id]
    else:
        if host_error := _local_host_error(receipt):
            raise ExpctlError(host_error)
        pid = receipt.get("pid")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid < 1:
            raise ExpctlError("local submission receipt has no valid process ID")
        status_path = _local_status_path(repo, config, experiment_id)
        accounting, running = _local_accounting(receipt, status_path)
        if not running:
            raise ExpctlError(
                f"local job {job_id} has already finished ({accounting['state']})"
            )
        command = ["kill", "-TERM", "--", f"-{pid}"]
    result: dict[str, Any] = {
        "experiment_id": experiment_id,
        "backend": backend,
        "job_id": job_id,
        "pid": receipt.get("pid") if backend == "local" else None,
        "hostname": receipt.get("hostname") if backend == "local" else None,
        "command": command,
        "dry_run": dry_run,
        "reason": reason,
    }
    if dry_run:
        return result

    if backend == "slurm":
        _run(command, cwd=repo)
    else:
        expected_token = receipt.get("process_start_token")
        pid = int(receipt["pid"])
        actual_token = _process_start_token(pid)
        if isinstance(expected_token, str) and actual_token != expected_token:
            raise ExpctlError(
                f"refusing to signal reused PID {pid}; local job {job_id} has ended"
            )
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError as exc:
            raise ExpctlError(
                f"local job {job_id} finished before cancellation"
            ) from exc
        except OSError as exc:
            raise ExpctlError(f"could not cancel local job {job_id}: {exc}") from exc
    cancellation = {
        "requested_at": dt.datetime.now(dt.UTC).isoformat(),
        "requested_by": getpass.getuser(),
        "reason": reason,
    }
    receipt["status"] = "cancel_requested"
    receipt["cancellation"] = cancellation
    try:
        _atomic_write_json(receipt_path, receipt)
    except ExpctlError as exc:
        system = "SLURM" if backend == "slurm" else "local runner"
        raise ExpctlError(
            f"{system} accepted the cancellation for job {job_id}, but the receipt "
            f"could not be updated at {receipt_path}: {exc}"
        ) from exc
    result.update(cancellation)
    result["receipt_status"] = "cancel_requested"
    return result


def _receipt_worktree_context(
    repo: Path,
    config: Config,
    experiment_id: str,
    *,
    worktree_root: Path | None,
) -> tuple[dict[str, Any], dict[str, Any], Path, Path]:
    request, request_file = load_request(repo, config, experiment_id, check_git=False)
    receipt_path = result_dir(repo, config, experiment_id) / "receipt.json"
    if not receipt_path.is_file():
        raise ExpctlError(f"submission receipt not found: {receipt_path}")
    receipt = _load_receipt(receipt_path)
    request_sha256 = receipt.get("request_sha256")
    if isinstance(request_sha256, str) and request_sha256 != _request_hash(
        request_file
    ):
        raise ExpctlError(
            "request changed after submission; restore it before accessing the worktree"
        )
    worktree = _verified_receipt_worktree(
        repo,
        config,
        request,
        receipt,
        worktree_root=worktree_root,
    )
    return request, receipt, receipt_path, worktree


def _verified_receipt_worktree(
    repo: Path,
    config: Config,
    request: dict[str, Any],
    receipt: dict[str, Any],
    *,
    worktree_root: Path | None,
) -> Path:
    """Return the worktree a receipt recorded, checked against its request.

    Without `worktree_root` the recorded path is used wherever `submit` put
    it, as long as it still ends in the request's `code.worktree` and stays
    out of the main repository. An explicit `worktree_root` must match it.
    """
    worktree_text = receipt.get("worktree")
    if (
        not isinstance(worktree_text, str)
        or not worktree_text
        or not Path(worktree_text).is_absolute()
    ):
        raise ExpctlError("submission receipt has no valid absolute worktree path")
    recorded_worktree = Path(worktree_text).resolve()
    if worktree_root is not None:
        expected_worktree = _worktree_path(
            repo, config, request, override_root=worktree_root
        )
        if recorded_worktree != expected_worktree:
            raise ExpctlError(
                f"receipt worktree {recorded_worktree} does not match expected "
                f"worktree {expected_worktree}; omit --worktree-root to use the "
                "worktree recorded at submission"
            )
        return expected_worktree
    name = _plain_name(_table(request, "code")["worktree"], "code.worktree")
    if recorded_worktree.name != name:
        raise ExpctlError(
            f"receipt worktree {recorded_worktree} does not match "
            f"code.worktree {name!r}"
        )
    repo = repo.resolve()
    if (
        recorded_worktree == repo
        or recorded_worktree in repo.parents
        or repo in recorded_worktree.parents
    ):
        raise ExpctlError(
            f"receipt worktree {recorded_worktree} overlaps the main repository"
        )
    return recorded_worktree


def _log_sources(
    repo: Path,
    config: Config,
    experiment_id: str,
    *,
    worktree_root: Path | None,
) -> tuple[Path, str, list[Path], bool]:
    request, request_file = load_request(repo, config, experiment_id, check_git=False)
    receipt_path = result_dir(repo, config, experiment_id) / "receipt.json"
    if not receipt_path.is_file():
        raise ExpctlError(f"submission receipt not found: {receipt_path}")
    receipt = _load_receipt(receipt_path)
    request_sha256 = receipt.get("request_sha256")
    if isinstance(request_sha256, str) and request_sha256 != _request_hash(
        request_file
    ):
        raise ExpctlError(
            "request changed after submission; restore it before reading logs"
        )

    collected_logs = receipt_path.parent / "logs"
    if receipt.get("status") == "collected" and collected_logs.is_dir():
        sources = sorted(
            source for source in collected_logs.iterdir() if source.is_file()
        )
        return collected_logs, "*", sources, True

    worktree = _verified_receipt_worktree(
        repo,
        config,
        request,
        receipt,
        worktree_root=worktree_root,
    )
    if not worktree.is_dir():
        raise ExpctlError(f"submission worktree is missing: {worktree}")
    job_id = receipt.get("job_id")
    if not isinstance(job_id, str) or not job_id:
        raise ExpctlError(
            f"submission has no confirmed job ID (receipt status: "
            f"{receipt.get('status', 'invalid')})"
        )
    pattern = request["outputs"]["log_glob"].format(job_id=job_id)
    sources = sorted(source for source in worktree.glob(pattern) if source.is_file())
    return worktree, pattern, sources, False


LogCursor = tuple[int, int, int]


def _decode_log_bytes(data: bytes) -> str:
    return (
        data.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    )


def _read_log_update(
    path: Path,
    cursor: LogCursor | None,
    *,
    tail: int,
) -> tuple[str, LogCursor, bool]:
    """Read one stable log snapshot and return text, cursor, and reset status."""
    try:
        with path.open("rb") as handle:
            stat = os.fstat(handle.fileno())
            identity = (stat.st_dev, stat.st_ino)
            end = stat.st_size
            reset = cursor is None or cursor[:2] != identity
            if reset:
                if tail == 0:
                    data = b""
                else:
                    position = end
                    data = b""
                    while position > 0 and data.count(b"\n") <= tail:
                        block_size = min(64 * 1024, position)
                        position -= block_size
                        handle.seek(position)
                        data = handle.read(block_size) + data
                    data = b"".join(data.splitlines(keepends=True)[-tail:])
                return _decode_log_bytes(data), (*identity, end), True

            offset = cursor[2]
            truncated = end < offset
            if truncated:
                offset = 0
            handle.seek(offset)
            # Read only the bytes covered by fstat. Data appended concurrently
            # remains beyond the returned cursor for the next poll.
            data = handle.read(end - offset)
            return (
                _decode_log_bytes(data),
                (*identity, offset + len(data)),
                truncated,
            )
    except OSError as exc:
        raise ExpctlError(f"could not read log {path}: {exc}") from exc


def _tail_file(path: Path, lines: int) -> str:
    content, _, _ = _read_log_update(path, None, tail=lines)
    return content


def logs_request(
    repo: Path,
    config: Config,
    experiment_id: str,
    *,
    tail: int = 100,
    worktree_root: Path | None = None,
) -> dict[str, Any]:
    log_root, pattern, sources, collected = _log_sources(
        repo,
        config,
        experiment_id,
        worktree_root=worktree_root,
    )
    if not sources:
        raise ExpctlError(f"no log files match {log_root / pattern}")
    return {
        "experiment_id": experiment_id,
        "location": str(log_root),
        "pattern": pattern,
        "tail": tail,
        "collected": collected,
        "logs": [
            {
                "path": source.relative_to(log_root).as_posix(),
                "content": _tail_file(source, tail),
            }
            for source in sources
        ],
    }


def _render_logs(result: dict[str, Any]) -> str:
    logs = result["logs"]
    multiple = len(logs) > 1
    chunks: list[str] = []
    for log in logs:
        content = str(log["content"])
        if multiple:
            chunks.append(f"==> {log['path']} <==\n{content}")
        else:
            chunks.append(content)
    return "\n".join(chunk.rstrip("\n") for chunk in chunks) + "\n"


def _follow_logs(
    repo: Path,
    config: Config,
    experiment_id: str,
    *,
    tail: int,
    worktree_root: Path | None,
    poll_interval: float = 1.0,
) -> None:
    """Print existing log tails and follow appended bytes until interrupted."""
    cursors: dict[Path, LogCursor] = {}
    announced_wait = False
    last_source: Path | None = None
    next_status_check = 0.0
    while True:
        log_root, pattern, sources, collected = _log_sources(
            repo,
            config,
            experiment_id,
            worktree_root=worktree_root,
        )
        if not sources and not announced_wait:
            if collected:
                raise ExpctlError(f"collected log directory is empty: {log_root}")
            print(f"Waiting for logs matching {log_root / pattern}", file=sys.stderr)
            announced_wait = True
        if not sources and time.monotonic() >= next_status_check:
            status = status_request(repo, config, experiment_id)
            if _status_is_terminal(status):
                raise ExpctlError(
                    f"job reached {_status_state(status)} but no log files match "
                    f"{log_root / pattern}"
                )
            next_status_check = time.monotonic() + max(5.0, poll_interval)
        multiple = len(sources) > 1
        for source in sources:
            previous = cursors.get(source)
            content, cursor, reset = _read_log_update(source, previous, tail=tail)
            cursors[source] = cursor
            if not content:
                continue
            first_read = previous is None
            show_header = (
                (first_read and (multiple or len(cursors) > 1))
                or (not first_read and reset)
                or (source != last_source and (multiple or len(cursors) > 1))
            )
            if show_header:
                print(f"==> {source.relative_to(log_root).as_posix()} <==")
            sys.stdout.write(_stdout_safe(content))
            if first_read and not content.endswith("\n"):
                sys.stdout.write("\n")
            sys.stdout.flush()
            last_source = source
        if collected:
            return
        time.sleep(poll_interval)


def _other_uncollected_worktree_claims(
    repo: Path,
    config: Config,
    worktree: Path,
    experiment_id: str,
) -> list[str]:
    claims: list[str] = []
    receipts_root = repo / config.root / "results"
    for other_path in receipts_root.glob("*/receipt.json"):
        other_id = other_path.parent.name
        if other_id == experiment_id:
            continue
        try:
            other = _load_receipt(other_path)
        except ExpctlError as exc:
            raise ExpctlError(
                f"cannot safely clean worktree while receipt is unreadable: "
                f"{other_path}: {exc}"
            ) from exc
        other_worktree = _receipt_claim_worktree(
            other,
            other_path,
            operation="clean worktree",
        )
        same_worktree = other_worktree == worktree.resolve()
        if (
            same_worktree
            and other.get("status") != "collected"
            and not closure_path(repo, config, other_id).is_file()
        ):
            claims.append(other_id)
    return sorted(claims)


def _worktree_leftovers(worktree: Path, logs: Path) -> list[str]:
    """What would be lost with a worktree: edits, and files that are only there.

    Not counted are links, such as those to the shared directories, copies of
    the collected `logs`, and Python's caches. A shared directory that the main
    checkout does not have is a real one here, and its files do count.
    """
    listing = _run(
        [
            "git",
            "status",
            "--porcelain=v1",
            "-z",
            "--no-renames",
            "--untracked-files=all",
            "--ignored=traditional",
            "--ignore-submodules=none",
        ],
        cwd=worktree,
        text=False,
    )
    leftovers: list[str] = []
    for entry in filter(None, os.fsdecode(listing.stdout).split("\0")):
        status, name = entry[:2], entry[3:]
        source = worktree / name
        copy = logs / source.name
        if status in {"??", "!!"} and (
            source.is_symlink()
            or "__pycache__" in PurePosixPath(name).parts
            or (
                source.is_file()
                and copy.is_file()
                and filecmp.cmp(source, copy, shallow=False)
            )
        ):
            continue
        leftovers.append(name)
    return leftovers


def _validate_clean_worktree(
    repo: Path,
    request: dict[str, Any],
    worktree: Path,
    logs: Path,
) -> None:
    if not (worktree / ".git").exists():
        raise ExpctlError(f"existing path is not a Git worktree: {worktree}")
    if _git_common_dir(worktree) != _git_common_dir(repo):
        raise ExpctlError(
            f"existing worktree belongs to a different repository: {worktree}"
        )
    actual = _git_text(worktree, "rev-parse", "HEAD").strip()
    expected = request["code"]["commit"]
    if actual != expected:
        raise ExpctlError(f"worktree {worktree} is at {actual}, expected {expected}")
    if leftovers := _worktree_leftovers(worktree, logs):
        more = len(leftovers) - 3
        raise ExpctlError(
            f"{worktree} has changes or files that are nowhere else; move or "
            "delete them first: "
            + ", ".join(leftovers[:3])
            + (f", and {more} more" if more > 0 else "")
        )


def clean_request(
    repo: Path,
    config: Config,
    experiment_id: str,
    *,
    dry_run: bool = False,
    worktree_root: Path | None = None,
) -> dict[str, Any]:
    request_path(repo, config, experiment_id)
    if dry_run:
        return _clean_request_locked(
            repo,
            config,
            experiment_id,
            dry_run=True,
            worktree_root=worktree_root,
        )
    with _result_collection_guard(repo, experiment_id):
        return _clean_request_locked(
            repo,
            config,
            experiment_id,
            dry_run=dry_run,
            worktree_root=worktree_root,
        )


def _clean_request_locked(
    repo: Path,
    config: Config,
    experiment_id: str,
    *,
    dry_run: bool = False,
    worktree_root: Path | None = None,
) -> dict[str, Any]:
    """Remove a collected experiment's verified detached worktree.

    The receipt does not mention it, because it has been pushed by now.
    """
    request, receipt, receipt_path, worktree = _receipt_worktree_context(
        repo,
        config,
        experiment_id,
        worktree_root=worktree_root,
    )
    if receipt.get("status") != "collected":
        raise ExpctlError(
            f"refusing to remove worktree before results are collected "
            f"(receipt status: {receipt.get('status', 'invalid')})"
        )
    claims = _other_uncollected_worktree_claims(repo, config, worktree, experiment_id)
    if claims:
        raise ExpctlError(
            f"worktree {worktree} is still claimed by uncollected experiment(s): "
            + ", ".join(claims)
        )
    worktree_exists = worktree.exists()
    result: dict[str, Any] = {
        "experiment_id": experiment_id,
        "worktree": str(worktree),
        "worktree_exists": worktree_exists,
        "removed": False,
        "dry_run": dry_run,
    }
    if not worktree_exists:
        return result

    logs = receipt_path.parent / "logs"
    _validate_clean_worktree(repo, request, worktree, logs)
    if dry_run:
        return result

    with _worktree_submission_guard(repo, worktree):
        claims = _other_uncollected_worktree_claims(
            repo, config, worktree, experiment_id
        )
        if claims:
            raise ExpctlError(
                f"worktree {worktree} is still claimed by uncollected "
                f"experiment(s): {', '.join(claims)}"
            )
        if not worktree.exists():
            result["worktree_exists"] = False
            return result
        _validate_clean_worktree(repo, request, worktree, logs)
        _run(["git", "worktree", "remove", "--force", str(worktree)], cwd=repo)

    result["removed"] = True
    result["worktree_exists"] = False
    return result


def extract_metrics(text: str, names: list[str]) -> dict[str, float]:
    wanted = set(names)
    extracted: dict[str, float] = {}
    for match in METRIC_LINE_RE.finditer(text):
        key, value = match.groups()
        if key in wanted:
            extracted[key] = float(value)
    return extracted


def _slurm_time(value: str) -> dt.datetime | None:
    """A time as sacct prints it: seconds, or local time where it ignores %s."""
    try:
        if value.isdecimal():
            return dt.datetime.fromtimestamp(int(value), dt.UTC) if int(value) else None
        return dt.datetime.fromisoformat(value).astimezone(dt.UTC)
    except (OSError, OverflowError, ValueError):
        return None  # "Unknown" or "None", for a job that did not get there


def _scheduler_status(repo: Path, job_id: str) -> dict[str, Any]:
    result = _run(
        [
            "sacct",
            "-j",
            job_id,
            "--parsable2",
            "--noheader",
            "--format=JobIDRaw,State,ExitCode,Start,End",
        ],
        cwd=repo,
        check=False,
        env={**os.environ, "SLURM_TIME_FORMAT": "%s"},
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        return {"state": "UNKNOWN", "detail": detail}
    rows = []
    started: list[dt.datetime | None] = []
    finished: list[dt.datetime | None] = []
    for line in result.stdout.splitlines():
        fields = line.split("|")
        if len(fields) >= 3 and "." not in fields[0]:
            rows.append(
                {"job_id": fields[0], "state": fields[1], "exit_code": fields[2]}
            )
            times = [_slurm_time(field) for field in (fields[3:5] + ["", ""])[:2]]
            started.append(times[0])
            finished.append(times[1])
    states = sorted({row["state"] for row in rows})
    status: dict[str, Any] = {
        "state": ",".join(states) if states else "UNKNOWN",
        "jobs": rows,
    }
    # An array runs from the start of its first task to the end of its last.
    if any(started):
        status["started_at"] = min(filter(None, started)).isoformat()
    if finished and all(finished):
        status["finished_at"] = max(filter(None, finished)).isoformat()
    return status


def _scheduler_status_rows(repo: Path, job_ids: list[str]) -> list[dict[str, str]]:
    if not job_ids:
        return []
    result = _run(
        [
            "sacct",
            "-j",
            ",".join(job_ids),
            "--parsable2",
            "--noheader",
            "--format=JobIDRaw,State,ExitCode",
        ],
        cwd=repo,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip()
        raise ExpctlError(f"sacct query failed for jobs {','.join(job_ids)}: {detail}")
    rows: list[dict[str, str]] = []
    for line in result.stdout.splitlines():
        fields = line.split("|")
        if len(fields) >= 3 and "." not in fields[0]:
            rows.append(
                {"job_id": fields[0], "state": fields[1], "exit_code": fields[2]}
            )
    return rows


def _slurm_state_name(value: object) -> str | None:
    """Return the stable part of a state such as ``CANCELLED by 123``."""
    state = str(value).strip().upper()
    if not state:
        return None
    state = state.split(maxsplit=1)[0].rstrip("+")
    return None if state == "UNKNOWN" else state


def _summarize_slurm_states(states: Iterator[object]) -> str | None:
    normalized = {
        state for value in states if (state := _slurm_state_name(value)) is not None
    }
    if not normalized:
        return None
    if len(normalized) == 1:
        return normalized.pop()
    return "MIXED"


def _requested_job_id(raw_job_id: object, requested: set[str]) -> str | None:
    raw = str(raw_job_id)
    if raw in requested:
        return raw
    candidate = raw
    while "_" in candidate:
        candidate = candidate.rsplit("_", 1)[0]
        if candidate in requested:
            return candidate
    return None


def _live_scheduler_statuses(
    repo: Path, job_ids: list[str]
) -> tuple[dict[str, str], str | None]:
    """Refresh many receipts with at most one squeue and one sacct query."""
    requested = list(dict.fromkeys(job_ids))
    requested_set = set(requested)
    if not requested:
        return {}, None
    if shutil.which("squeue") is None:
        return {}, "squeue not found; showing stored receipt states"
    try:
        queue = _queue_statuses(repo, requested)
    except ExpctlError as exc:
        return {}, f"{exc}; showing stored receipt states"

    queue_by_job: dict[str, list[dict[str, str]]] = {}
    for row in queue:
        if owner := _requested_job_id(row.get("job"), requested_set):
            queue_by_job.setdefault(owner, []).append(row)
    statuses = {
        job_id: status
        for job_id, rows in queue_by_job.items()
        if (status := _summarize_slurm_states(row.get("state") for row in rows))
        is not None
    }
    finished = [job_id for job_id in requested if job_id not in statuses]
    if not finished:
        return statuses, None

    if shutil.which("sacct") is None:
        return statuses, (
            f"sacct not found; showing stored receipt state for {len(finished)} job(s)"
        )
    try:
        accounting = _scheduler_status_rows(repo, finished)
    except ExpctlError as exc:
        return statuses, (
            f"{exc}; showing stored receipt state for {len(finished)} job(s)"
        )

    accounting_by_job: dict[str, list[dict[str, str]]] = {}
    finished_set = set(finished)
    for row in accounting:
        if owner := _requested_job_id(row.get("job_id"), finished_set):
            accounting_by_job.setdefault(owner, []).append(row)
    for job_id, rows in accounting_by_job.items():
        parent_status = _summarize_slurm_states(
            row.get("state") for row in rows if row.get("job_id") == job_id
        )
        task_status = _summarize_slurm_states(row.get("state") for row in rows)
        if status := parent_status or task_status:
            statuses[job_id] = status

    unresolved = [job_id for job_id in finished if job_id not in statuses]
    warning = None
    if unresolved:
        warning = (
            f"SLURM returned no state for {len(unresolved)} submitted job(s); "
            "showing stored receipt states"
        )
    return statuses, warning


def _live_scheduler_status(repo: Path, job_id: str) -> str | None:
    """Backward-compatible single-job wrapper around the batched refresh."""
    statuses, _ = _live_scheduler_statuses(repo, [job_id])
    return statuses.get(job_id)


def collect_request(
    repo: Path,
    config: Config,
    experiment_id: str,
    *,
    worktree_root: Path | None = None,
) -> dict[str, Any]:
    # Validate the ID before using it in the Git lock name.
    request_path(repo, config, experiment_id)
    with _result_collection_guard(repo, experiment_id):
        request, path = load_request(repo, config, experiment_id, check_git=False)
        destination = result_dir(repo, config, experiment_id)
        receipt_path = destination / "receipt.json"
        if not receipt_path.is_file():
            raise ExpctlError(f"submission receipt not found: {receipt_path}")
        receipt = _load_receipt(receipt_path)
        backend = _receipt_backend(receipt)
        if receipt.get("status") == "collected":
            raise ExpctlError(
                f"results for {experiment_id} have already been collected; "
                "existing evidence will not be overwritten"
            )
        if closure_path(repo, config, experiment_id).is_file():
            _refuse_finished_request(repo, config, experiment_id)

        request_sha256 = receipt.get("request_sha256")
        if request_sha256 != _request_hash(path):
            raise ExpctlError(
                "request changed after submission; restore it before collecting results"
            )

        logs_dir = destination / "logs"
        metrics_path = destination / "metrics.json"
        existing = [
            artifact
            for artifact in (logs_dir, metrics_path)
            if artifact.exists() or artifact.is_symlink()
        ]
        if existing:
            rendered = ", ".join(str(artifact) for artifact in existing)
            raise ExpctlError(
                "collection artifacts already exist and will not be overwritten: "
                f"{rendered}"
            )

        job_id = receipt.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            raise ExpctlError(
                f"submission has no confirmed job ID (receipt status: "
                f"{receipt.get('status', 'invalid')})"
            )
        if backend == "local":
            if host_error := _local_host_error(receipt):
                raise ExpctlError(host_error)
            execution_status, running = _local_accounting(
                receipt, _local_status_path(repo, config, experiment_id)
            )
            if running:
                raise ExpctlNotReady(
                    f"local job {job_id} is still running; collect after it finishes"
                )
        else:
            queue = _queue_status(repo, job_id)
            if queue:
                states = ", ".join(
                    f"{state}={count}"
                    for state, count in sorted(
                        {
                            state: sum(row["state"] == state for row in queue)
                            for state in {row["state"] for row in queue}
                        }.items()
                    )
                )
                raise ExpctlNotReady(
                    f"job {job_id} is still in the queue ({states}); "
                    "collect after it leaves"
                )
            execution_status = None

        expected_worktree = _verified_receipt_worktree(
            repo, config, request, receipt, worktree_root=worktree_root
        )
        if not expected_worktree.is_dir():
            raise ExpctlError(f"submission worktree is missing: {expected_worktree}")
        pattern = request["outputs"]["log_glob"].format(job_id=job_id)
        sources = sorted(
            source for source in expected_worktree.glob(pattern) if source.is_file()
        )
        if not sources:
            raise ExpctlError(f"no log files match {expected_worktree / pattern}")

        names: dict[str, list[Path]] = {}
        for source in sources:
            names.setdefault(source.name.casefold(), []).append(source)
        collisions = [matches for matches in names.values() if len(matches) > 1]
        if collisions:
            rendered = "; ".join(
                ", ".join(str(collision) for collision in matches)
                for matches in collisions
            )
            raise ExpctlError(
                "log files have colliding basenames and cannot be collected safely: "
                f"{rendered}"
            )

        try:
            staging = Path(tempfile.mkdtemp(prefix=".collect-", dir=destination))
        except OSError as exc:
            raise ExpctlError(
                f"could not create result staging directory in {destination}: {exc}"
            ) from exc
        published_logs = False
        published_metrics = False
        try:
            staged_logs = staging / "logs"
            staged_logs.mkdir()
            metric_names = request["outputs"]["metrics"]
            metrics: dict[str, dict[str, float]] = {}
            copied: list[str] = []
            for source in sources:
                staged_log = staged_logs / source.name
                _atomic_copy2(source, staged_log)
                final_log = logs_dir / source.name
                copied.append(str(final_log.relative_to(repo)).replace("\\", "/"))
                metrics[source.name] = extract_metrics(
                    staged_log.read_text(encoding="utf-8", errors="replace"),
                    metric_names,
                )

            staged_metrics = staging / "metrics.json"
            _atomic_write_json(staged_metrics, metrics)
            found_metrics = {metric for values in metrics.values() for metric in values}
            collection = {
                "backend": backend,
                "collected_at": dt.datetime.now(dt.UTC).isoformat(),
                "logs": copied,
                "metrics_file": str(metrics_path.relative_to(repo)).replace("\\", "/"),
                "missing_metrics": sorted(set(metric_names) - found_metrics),
                "scheduler": execution_status or _scheduler_status(repo, job_id),
            }

            # Do not publish evidence if the request changed during collection.
            if request_sha256 != _request_hash(path):
                raise ExpctlError(
                    "request changed during collection; restore it and try again"
                )

            try:
                logs_dir.mkdir()
            except FileExistsError as exc:
                raise ExpctlError(
                    f"collection artifacts already exist and will not be overwritten: "
                    f"{logs_dir}"
                ) from exc
            except OSError as exc:
                raise ExpctlError(
                    f"could not create result log directory {logs_dir}: {exc}"
                ) from exc
            published_logs = True
            for staged_log in staged_logs.iterdir():
                _exclusive_copy2(staged_log, logs_dir / staged_log.name)

            _exclusive_write_text(
                metrics_path, staged_metrics.read_text(encoding="utf-8")
            )
            published_metrics = True
            receipt["status"] = "collected"
            receipt["collection"] = collection
            receipt.pop("collection_error", None)
            _atomic_write_json(receipt_path, receipt)
            return collection
        except BaseException:
            if published_metrics:
                with contextlib.suppress(OSError):
                    metrics_path.unlink(missing_ok=True)
            if published_logs:
                shutil.rmtree(logs_dir, ignore_errors=True)
            raise
        finally:
            shutil.rmtree(staging, ignore_errors=True)


def _record_collection_error(
    repo: Path, config: Config, experiment_id: str, *, state: str, error: str
) -> None:
    """Note in the receipt that a job ended without results that can be collected.

    The experiment can still be collected once the cause is gone. Until then,
    this is how the author learns that waiting is of no use.
    """
    with _result_collection_guard(repo, experiment_id):
        receipt_path = result_dir(repo, config, experiment_id) / "receipt.json"
        receipt = _load_receipt(receipt_path)
        if receipt.get("status") != "collected":
            receipt["collection_error"] = {
                "state": state,
                "error": error,
                "at": dt.datetime.now(dt.UTC).isoformat(),
            }
            _atomic_write_json(receipt_path, receipt)


def _awaits_collection(repo: Path, config: Config, experiment_id: str) -> bool:
    """Whether a request was submitted and is neither collected nor closed.

    A receipt that cannot be read counts, so that `collect` reports why.
    """
    if closure_path(repo, config, experiment_id).is_file():
        return False
    receipt_path = result_dir(repo, config, experiment_id) / "receipt.json"
    if not receipt_path.is_file():
        return False
    try:
        return _load_receipt(receipt_path).get("status") != "collected"
    except ExpctlError:
        return True


def uncollected_experiment_ids(repo: Path, config: Config) -> list[str]:
    """IDs of submitted requests still to be collected, oldest ID first."""
    requests_dir = repo / config.root / "requests"
    return [
        path.stem
        for path in sorted(requests_dir.glob("*.toml"))
        if _awaits_collection(repo, config, path.stem)
    ]


def collect_submitted(
    repo: Path,
    config: Config,
    *,
    worktree_root: Path | None,
    experiment_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Collect several submitted requests, continuing past failures.

    These are `experiment_ids` in the given order, or by default every request
    still to be collected, oldest first. Each is handled on its own, so a problem
    with one request only skips that request. A job that is still queued or
    running is reported as pending rather than as a failure, so the command
    can be repeated until every job has finished; other errors are reported
    in the result.
    """
    uncollected = (
        uncollected_experiment_ids(repo, config)
        if experiment_ids is None
        else experiment_ids
    )
    results: list[dict[str, Any]] = []
    pending: list[dict[str, str]] = []
    failed: list[dict[str, str]] = []
    for experiment_id in uncollected:
        try:
            collection = collect_request(
                repo, config, experiment_id, worktree_root=worktree_root
            )
        except ExpctlNotReady as exc:
            pending.append({"experiment_id": experiment_id, "detail": str(exc)})
        except ExpctlError as exc:
            failed.append({"experiment_id": experiment_id, "error": str(exc)})
        else:
            results.append({"experiment_id": experiment_id, **collection})
    return {
        "uncollected": uncollected,
        "results": results,
        "pending": pending,
        "failed": failed,
    }


# What submit, cancel, collect, and a local job's supervisor record. A report
# and a closure are written by people, who also publish them.
RECORDED_FILES = ("receipt.json", "local-status.json", "metrics.json", "logs")
PUSH_ATTEMPTS = 5
GIT_NETWORK_TIMEOUT = 300


@dataclasses.dataclass(frozen=True)
class Upstream:
    """The remote branch that the checked-out branch follows."""

    branch: str
    remote: str
    ref: str
    tracking: str
    name: str


def _upstream(repo: Path) -> Upstream:
    branch = _run(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"], cwd=repo, check=False
    ).stdout.strip()
    if not branch:
        raise ExpctlError("no branch is checked out")
    fields = ("remotename", "remoteref", "", "short")
    layout = "%00".join(
        f"%(upstream:{field})" if field else "%(upstream)" for field in fields
    )
    answer = _git_text(
        repo, "for-each-ref", f"--format={layout}", f"refs/heads/{branch}"
    ).strip("\n")
    remote, ref, tracking, name = (answer.split("\0") + [""] * 4)[:4]
    if not remote or remote == "." or not ref or not tracking:
        raise ExpctlError(
            f"branch {branch} follows no remote branch; set one with: "
            f"git push -u origin {branch}"
        )
    return Upstream(branch, remote, ref, tracking, name)


def _check_git_identity(repo: Path) -> None:
    command = ["git", "var", "GIT_COMMITTER_IDENT"]
    if _run(command, cwd=repo, check=False).returncode != 0:
        raise ExpctlError(
            "Git has no name and email to commit with; set them with: "
            "git config user.name NAME, git config user.email EMAIL"
        )


def _is_ancestor(repo: Path, commit: str, other: str) -> bool:
    command = ["git", "merge-base", "--is-ancestor", commit, other]
    return _run(command, cwd=repo, check=False).returncode == 0


def _git_names(repo: Path, *args: str) -> list[str]:
    """The file names a NUL-separated Git listing prints."""
    output = _run(["git", "--literal-pathspecs", *args], cwd=repo, text=False).stdout
    return [os.fsdecode(name) for name in output.split(b"\0") if name]


def _recorded_changes(
    repo: Path, config: Config, experiment_ids: list[str]
) -> tuple[dict[str, list[str]], list[str]]:
    """Recorded files that HEAD lacks, by experiment, and those Git ignores."""
    results = PurePosixPath(config.root) / "results"
    if not experiment_ids:
        return {}, []
    paths = [
        str(results / experiment_id / name)
        for experiment_id in experiment_ids
        for name in RECORDED_FILES
    ]
    changed = {
        *_git_names(
            repo, "diff", "--name-only", "--no-renames", "-z", "HEAD", "--", *paths
        ),
        *_git_names(
            repo, "ls-files", "-z", "--others", "--exclude-standard", "--", *paths
        ),
    }
    files: dict[str, list[str]] = {}
    for name in sorted(changed):
        if (repo / name).is_file():
            experiment_id = PurePosixPath(name).relative_to(results).parts[0]
            files.setdefault(experiment_id, []).append(name)
    ignored = _git_names(
        repo,
        "ls-files",
        "-z",
        "--others",
        "--ignored",
        "--exclude-standard",
        "--",
        *paths,
    )
    return files, ignored


def _update_index(
    repo: Path, files: list[str], *, env: dict[str, str] | None = None
) -> None:
    _run(
        ["git", "update-index", "--add", "-z", "--stdin"],
        cwd=repo,
        input=b"".join(os.fsencode(name) + b"\0" for name in files),
        text=False,
        env=env,
    )


def _commit_files(
    repo: Path, parents: list[str], files: list[str], message: str
) -> str:
    """Commit these files on top of the first parent, without a checkout.

    A separate index keeps whatever is staged or edited in the checkout out of
    the commit. When the first parent already has the files and there is
    nothing to merge, it is returned as is.
    """
    with tempfile.TemporaryDirectory(prefix="expctl-index-") as directory:
        env = {**os.environ, "GIT_INDEX_FILE": str(Path(directory) / "index")}
        _run(["git", "read-tree", parents[0]], cwd=repo, env=env)
        _update_index(repo, files, env=env)
        tree = _run(["git", "write-tree"], cwd=repo, env=env).stdout.strip()
    if (
        len(parents) == 1
        and tree == _git_text(repo, "rev-parse", f"{parents[0]}^{{tree}}").strip()
    ):
        return parents[0]
    parent_options = [option for parent in parents for option in ("-p", parent)]
    return _git_text(repo, "commit-tree", tree, *parent_options, "-m", message).strip()


def _foreign_receipt(
    repo: Path, config: Config, experiment_id: str, commit: str
) -> str | None:
    """Describe the receipt a commit has for another submission of a request."""
    path = result_dir(repo, config, experiment_id) / "receipt.json"
    name = path.relative_to(repo).as_posix()
    shown = _run(["git", "show", f"{commit}:{name}"], cwd=repo, check=False)
    if shown.returncode != 0:
        return None
    try:
        theirs = json.loads(shown.stdout)
        ours = _load_receipt(path)
    except (json.JSONDecodeError, ExpctlError):
        return "a receipt that cannot be compared with the one here"
    if not isinstance(theirs, dict):
        return "a receipt that cannot be compared with the one here"
    # Receipts written by hand or by early versions have no attempt ID.
    key = "submission_attempt_id"
    if key not in theirs or key not in ours:
        key = "job_id"
    if theirs.get(key) == ours.get(key):
        return None
    who, job_id = theirs.get("submitted_by"), theirs.get("job_id")
    return (
        "a receipt for another submission"
        + (f" by {who}" if who else "")
        + (f" (job {job_id})" if job_id else "")
    )


def _fetch_upstream(repo: Path, upstream: Upstream, *, unattended: bool = False) -> str:
    """Fetch the upstream branch and return its commit."""
    _run(
        [
            "git",
            "fetch",
            "--quiet",
            "--no-tags",
            "--recurse-submodules=no",
            upstream.remote,
            upstream.ref,
        ],
        cwd=repo,
        env=_git_network_environment(unattended),
        timeout=GIT_NETWORK_TIMEOUT,
    )
    return _git_text(repo, "rev-parse", "--verify", upstream.tracking).strip()


def _git_network_environment(unattended: bool = False) -> dict[str, str]:
    """Let Git ask for credentials only where someone can answer."""
    if not unattended and sys.stdin is not None and sys.stdin.isatty():
        return dict(os.environ)
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0"}


def push_results(
    repo: Path,
    config: Config,
    experiment_ids: list[str],
    *,
    action: str,
    unattended: bool = False,
) -> dict[str, Any] | None:
    """Commit and push the recorded results of these experiments, and only those.

    The commit goes directly on top of the upstream branch, so other unpushed
    commits, staged changes, and edits in this checkout stay where they are,
    and no file in it changes. Its branch then gets the same files, which keeps
    a later `git pull` from stopping at them. Experiments whose push failed
    before are included. Returns None when there is nothing new to push.
    """
    with _git_metadata_lock(repo, "expctl-push.lock", "result push"):
        queue = _git_metadata_path(repo, "expctl-unpushed")
        queued = queue.read_text(encoding="utf-8").split() if queue.is_file() else []
        experiment_ids = list(dict.fromkeys([*queued, *experiment_ids]))
        files, ignored = _recorded_changes(repo, config, experiment_ids)
        waiting = [item for item in experiment_ids if item in files]
        if not waiting:
            queue.unlink(missing_ok=True)
            return {"pushed": [], "ignored": ignored} if ignored else None
        # Written first, so that an interrupted push is also tried again.
        queue.write_text("\n".join(waiting) + "\n", encoding="utf-8")
        upstream = _upstream(repo)
        _check_git_identity(repo)
        if not unattended:
            print(f"expctl: pushing results to {upstream.name}", file=sys.stderr)

        rejected: tuple[str, str] | None = None
        for _ in range(PUSH_ATTEMPTS):
            base = _fetch_upstream(repo, upstream, unattended=unattended)
            if rejected is not None and rejected[0] == base:
                # Nobody else pushed in between, so trying again cannot help.
                raise ExpctlError(f"git push failed: {rejected[1]}")
            refused = {
                item: found
                for item in waiting
                if (found := _foreign_receipt(repo, config, item, base))
            }
            pushed = [item for item in waiting if item not in refused]
            result: dict[str, Any] = {
                "upstream": upstream.name,
                "pushed": pushed,
                "refused": refused,
                "ignored": ignored,
            }
            if not pushed:
                break
            names = [name for item in pushed for name in files[item]]
            subject = (
                f"{action} {pushed[0]}"
                if len(pushed) == 1
                else f"{action} {len(pushed)} experiments"
            )
            message = f"expctl: {subject}"
            if len(pushed) > 1:
                message += "\n\n" + "\n".join(pushed)
            head = _git_text(repo, "rev-parse", "HEAD").strip()
            if head == base:
                commit = local = _commit_files(repo, [base], names, message)
            else:
                local = _commit_files(repo, [head], names, message)
                if _is_ancestor(repo, head, base):
                    # Merging the local commit keeps this branch an ancestor of
                    # its upstream, so the next pull is a fast-forward.
                    message = f"expctl: merge '{subject}' into {upstream.branch}"
                    commit = _commit_files(repo, [base, local], names, message)
                else:
                    commit = _commit_files(repo, [base], names, message)
            if commit != base:
                push = _run(
                    [
                        "git",
                        "push",
                        "--quiet",
                        "--no-follow-tags",
                        "--recurse-submodules=no",
                        upstream.remote,
                        f"{commit}:{upstream.ref}",
                    ],
                    cwd=repo,
                    check=False,
                    env=_git_network_environment(unattended),
                    timeout=GIT_NETWORK_TIMEOUT,
                )
                if push.returncode != 0:
                    rejected = (base, push.stderr.strip() or push.stdout.strip())
                    continue
            result["commit"] = commit
            try:
                _update_index(repo, names)
                _git_text(repo, "update-ref", "-m", message, "HEAD", local, head)
            except ExpctlError as exc:
                result["checkout_error"] = str(exc)
            break
        else:
            raise ExpctlError(
                f"{upstream.name} kept moving during {PUSH_ATTEMPTS} attempts"
            )
        queue.unlink(missing_ok=True)
        return result


def _named_experiments(experiment_ids: list[str]) -> str:
    if len(experiment_ids) == 1:
        return experiment_ids[0]
    return f"{len(experiment_ids)} experiments"


def _report_push(repo: Path, config: Config, ids: list[str], *, action: str) -> None:
    """Push recorded results and say on stderr how it went.

    The command itself is finished and printed by now, so a push that fails
    only warns: the job runs and its evidence is on disk either way.
    """
    sys.stdout.flush()
    try:
        result = push_results(repo, config, ids, action=action)
    except (ExpctlError, OSError) as exc:
        print(
            f"warning: results were recorded here but not pushed: {exc}\n"
            "The next submit, cancel, or collect tries again. Do not submit an "
            "experiment again because of this.",
            file=sys.stderr,
        )
        return
    _tell_push(result)


def _tell_push(result: dict[str, Any] | None) -> None:
    """Say on stderr what `push_results` sent and what it left out."""
    if result is None:
        return
    if result["pushed"]:
        print(
            f"expctl: pushed the results of {_named_experiments(result['pushed'])} "
            f"to {result['upstream']} ({result['commit'][:7]})",
            file=sys.stderr,
        )
    for experiment_id, found in result.get("refused", {}).items():
        print(
            f"warning: {experiment_id} was not pushed: {result['upstream']} already "
            f"has {found}. It was submitted twice; decide which run to keep",
            file=sys.stderr,
        )
    if result["ignored"]:
        shown = ", ".join(result["ignored"][:3])
        more = len(result["ignored"]) - 3
        print(
            f"warning: .gitignore kept these results from being pushed: {shown}"
            + (f", and {more} more" if more > 0 else ""),
            file=sys.stderr,
        )
    if result.get("checkout_error"):
        print(
            "warning: the push succeeded, but this checkout could not record it, so "
            f"git pull may stop at these files: {result['checkout_error']}",
            file=sys.stderr,
        )


@contextlib.contextmanager
def _pushing_results(
    repo: Path, config: Config, args: argparse.Namespace
) -> Iterator[None]:
    """Push what the enclosed command records, if the repository asks for that."""
    if (
        not config.push_results
        or args.no_push
        or getattr(args, "dry_run", False)
        # Without it the command cannot have recorded anything.
        or fcntl is None
    ):
        yield
        return
    if getattr(args, "all", False):
        ids = (
            requested_experiment_ids(repo, config)
            if args.command == "submit"
            else uncollected_experiment_ids(repo, config)
        )
    else:
        ids = getattr(args, "experiment_ids", None) or [args.experiment_id]
    try:
        yield
    except ExpctlError:
        # A submission with an unknown outcome also leaves a receipt.
        _report_push(repo, config, ids, action=args.command)
        raise
    _report_push(repo, config, ids, action=args.command)


# How often `run` looks at its jobs: soon after anything happened, since a job
# that fails usually fails early, and seldom once they are under way.
RUN_POLL_SECONDS = (10.0, 60.0)
RUN_POLL_SLOWS_AFTER = 300.0
# How long a job has to be out of the queue before `run` believes a state that
# may not be the last one, or gives up on results that cannot be collected.
RUN_SETTLE_SECONDS = 600.0
# How long `run` waits before it tries a failed push again, at first and at
# most, and when it stops trying once every job is done.
RUN_PUSH_RETRY_SECONDS = (60.0, 1800.0)
RUN_PUSH_PATIENCE = 86400.0
# SLURM may put such a job back into the queue.
REQUEUED_SLURM_STATES = frozenset(
    {"BOOT_FAIL", "NODE_FAIL", "PREEMPTED", "REVOKED", "SPECIAL_EXIT"}
)


def _update_checkout(repo: Path, upstream: Upstream) -> None:
    """Fast-forward to the upstream branch, for new requests and all receipts."""
    commit = _fetch_upstream(repo, upstream, unattended=True)
    if _is_ancestor(repo, commit, "HEAD"):
        return
    merge = _run(
        ["git", "merge", "--ff-only", "--quiet", commit], cwd=repo, check=False
    )
    if merge.returncode != 0:
        raise ExpctlError(
            f"this checkout cannot be updated to {upstream.name}: "
            f"{merge.stderr.strip() or merge.stdout.strip()}\n"
            "Run git pull, settle what it reports, and start expctl run again"
        )


def _check_push(repo: Path, upstream: Upstream) -> None:
    """Make sure that results can be pushed before anything takes compute."""
    _check_git_identity(repo)
    command = ["git", "push", "--dry-run", "--quiet", "--no-follow-tags"]
    command += [upstream.remote, f"{upstream.tracking}:{upstream.ref}"]
    push = _run(
        command,
        cwd=repo,
        check=False,
        env=_git_network_environment(unattended=True),
        timeout=GIT_NETWORK_TIMEOUT,
    )
    if push.returncode != 0:
        raise ExpctlError(
            f"results could not be pushed to {upstream.name}: "
            f"{push.stderr.strip() or push.stdout.strip()}\n"
            "It has to work without a password, since nobody may be there when "
            "the jobs end"
        )


def _submitted_here(receipt: dict[str, Any], *, by_anyone: bool) -> bool:
    """Whether a job is for this user to collect on this host.

    SLURM receipts do not name the cluster, so a worktree that is not here
    tells that the job is not either.
    """
    worktree, who = receipt.get("worktree"), receipt.get("submitted_by")
    if isinstance(worktree, str) and not Path(worktree).is_dir():
        return False
    return by_anyone or not who or who == getpass.getuser()


def plan_run(
    repo: Path,
    config: Config,
    references: list[str],
    *,
    backend: str | None = None,
    allow_login_node: bool = False,
) -> dict[str, Any]:
    """What `run` can do on this host, for some experiments or for all of them.

    `submit` has the requests that are ready to be submitted, `follow` the
    submitted jobs that are not collected yet, `refused` those that need
    somebody to look at them, and `elsewhere` counts what is not for this user
    on this host. Jobs of other users are only followed when they are named.
    """
    ids, notes = select_experiment_ids(repo, config, references, command="run")
    if not references:
        ids = _existing_request_ids(repo, config)
    submit: list[dict[str, Any]] = []
    follow: list[dict[str, str]] = []
    refused: list[dict[str, str]] = []
    elsewhere: Counter[str] = Counter()
    for experiment_id in ids:
        place, problem = None, None
        if _awaits_submission(repo, config, experiment_id):
            try:
                request, _ = load_request(repo, config, experiment_id)
                if backend != "local" and (
                    host := _submission_place(repo, config, experiment_id)
                ):
                    place = f"on {host}"
                if place is None:
                    with contextlib.suppress(ExpctlTryLater):
                        submit_request(
                            repo,
                            config,
                            experiment_id,
                            dry_run=True,
                            skip_node_check=False,
                            worktree_root=None,
                            backend=backend,
                            allow_login_node=allow_login_node,
                        )
                    submit.append({"experiment_id": experiment_id, "request": request})
            except ExpctlError as exc:
                problem = str(exc)
        elif _awaits_collection(repo, config, experiment_id):
            state = _stored_request_state(repo, config, experiment_id)
            if host := _job_elsewhere(repo, config, experiment_id):
                place = f"on {host}"
            elif state.get("job_id") and not _submitted_here(
                _load_receipt(result_dir(repo, config, experiment_id) / "receipt.json"),
                by_anyone=bool(references),
            ):
                place = f"where {state.get('submitted_by', 'somebody')} submitted it"
            if place is None and not state.get("job_id"):
                problem = (
                    f"its receipt says {state['status']} and names no job; see "
                    f"expctl status {experiment_id}"
                )
            elif place is None:
                follow.append(
                    {"experiment_id": experiment_id, "job_id": state["job_id"]}
                )
        elif references:
            status = _stored_request_state(repo, config, experiment_id)["status"]
            notes.append(f"{experiment_id} is {status}; nothing to run")
        if place is not None and references:
            problem = f"it has to be handled {place}"
        elif place is not None:
            elsewhere[place] += 1
        if problem is not None:
            refused.append({"experiment_id": experiment_id, "error": problem})
    return {
        "submit": submit,
        "follow": follow,
        "refused": refused,
        "elsewhere": dict(elsewhere),
        "notes": notes,
    }


def _has_ended(status: dict[str, Any]) -> bool:
    """Whether a job is over for good, as far as its state tells."""
    if not _status_is_terminal(status):
        return False
    states = {_slurm_state_name(part) for part in _status_state(status).split(",")}
    return status.get("backend") == "local" or not states & REQUEUED_SLURM_STATES


def _say(message: str) -> None:
    """Print one line of the diary that `run` keeps on stderr."""
    now = dt.datetime.now().strftime("%m-%d %H:%M")
    print(_stdout_safe(f"{now}  {message}"), file=sys.stderr, flush=True)


class _Pusher:
    """Pushes what a run records, and tries again later when that fails."""

    def __init__(self, repo: Path, config: Config, *, enabled: bool) -> None:
        self.repo = repo
        self.config = config
        self.enabled = enabled
        self.unsent: dict[str, None] = {}
        # Experiments whose results the remote has from another submission.
        self.refused: set[str] = set()
        self.error: str | None = None
        self.failing_since = self.due = self.delay = 0.0

    def push(self, experiment_ids: list[str], *, action: str) -> None:
        self.unsent.update(dict.fromkeys(experiment_ids))
        if not self.enabled or not self.unsent:
            return
        try:
            result = push_results(
                self.repo,
                self.config,
                list(self.unsent),
                action=action,
                unattended=True,
            )
        except (ExpctlError, OSError) as exc:
            now = time.monotonic()
            first, longest = RUN_PUSH_RETRY_SECONDS
            if self.error is None:
                self.failing_since, self.delay = now, first
            else:
                self.delay = min(2 * self.delay, longest)
            self.due = now + self.delay
            if str(exc) != self.error:
                self.error = str(exc)
                _say(
                    f"warning: could not push, so nobody else sees this yet: {exc}\n"
                    "The jobs go on, and expctl keeps trying to push."
                )
            return
        self.unsent.clear()
        self.error = None
        if result is not None:
            if result["pushed"]:
                _say(f"pushed to {result['upstream']} ({result['commit'][:7]})")
            self.refused.update(result.get("refused", {}))
            _tell_push({**result, "pushed": []})

    def retry(self) -> None:
        if self.error is not None and time.monotonic() >= self.due:
            self.push([], action="collect")

    def is_worth_waiting(self) -> bool:
        return (
            self.error is not None
            and time.monotonic() - self.failing_since < RUN_PUSH_PATIENCE
        )


class ExperimentRun:
    """Submits requests, waits for the jobs, collects, and pushes along the way.

    Everything it has to remember is in the receipts, so one that was
    interrupted is continued by starting another. A request that cannot start
    yet, because the GPUs or nodes are taken, is tried again until it can.
    """

    def __init__(
        self,
        repo: Path,
        config: Config,
        *,
        waiting: list[str],
        following: list[str],
        push: bool,
        backend: str | None = None,
        allow_login_node: bool = False,
    ) -> None:
        self.repo = repo
        self.config = config
        self.waiting = list(waiting)
        # The last state that was told, by experiment.
        self.following = dict.fromkeys(following, "")
        self.backend = backend
        self.allow_login_node = allow_login_node
        self.pusher = _Pusher(repo, config, enabled=push)
        # Since when a job is out of the queue, and what was said about it.
        self.gone_since: dict[str, float] = {}
        self.told: dict[str, str] = {}
        self.news_at = time.monotonic()
        self.submitted: list[str] = []
        self.collected: list[dict[str, Any]] = []
        self.failed: list[dict[str, str]] = []
        # How many of the collected ones `clean` has looked at.
        self.cleaned = 0

    def say(self, message: str) -> None:
        self.news_at = time.monotonic()
        _say(message)

    def say_once(self, subject: str, message: str) -> None:
        if self.told.get(subject) != message:
            self.told[subject] = message
            self.say(message)

    def leave_to_others(self, experiment_id: str) -> None:
        self.say(f"{experiment_id} was taken care of by another command")
        self.following.pop(experiment_id, None)

    def fail(self, experiment_id: str, error: ExpctlError) -> None:
        self.failed.append({"experiment_id": experiment_id, "error": str(error)})
        self.say(f"{experiment_id} failed: {error}")

    def submit(self) -> None:
        handled: list[str] = []
        for experiment_id in list(self.waiting):
            if not _awaits_submission(self.repo, self.config, experiment_id):
                self.leave_to_others(experiment_id)
                self.waiting.remove(experiment_id)
                continue
            try:
                receipt = submit_request(
                    self.repo,
                    self.config,
                    experiment_id,
                    dry_run=False,
                    skip_node_check=False,
                    worktree_root=None,
                    backend=self.backend,
                    allow_login_node=self.allow_login_node,
                )
            except ExpctlTryLater as exc:
                self.say_once(experiment_id, f"{experiment_id} waits: {exc}")
                continue
            except ExpctlError as exc:
                self.fail(experiment_id, exc)
            else:
                self.submitted.append(experiment_id)
                self.following[experiment_id] = ""
                self.say(f"{experiment_id} submitted as job {receipt.get('job_id')}")
            self.waiting.remove(experiment_id)
            handled.append(experiment_id)
        # A submission with an unknown outcome also leaves a receipt.
        self.pusher.push(handled, action="submit")

    def queued(self) -> tuple[dict[str, dict[str, Any]], set[str]]:
        """The jobs in the SLURM queue, and those SLURM gave no answer about.

        One query covers them all, however many there are.
        """
        jobs: dict[str, str] = {}
        for experiment_id in self.following:
            state = _stored_request_state(self.repo, self.config, experiment_id)
            if state.get("backend", "slurm") == "slurm" and "job_id" in state:
                jobs[state["job_id"]] = experiment_id
        try:
            rows = _queue_statuses(self.repo, list(jobs))
        except ExpctlError as exc:
            self.say_once("squeue", f"SLURM does not answer, still waiting: {exc}")
            return {}, set(jobs.values())
        self.told.pop("squeue", None)
        counts: dict[str, Counter[str]] = {}
        for row in rows:
            if owner := _requested_job_id(row["job"], set(jobs)):
                counts.setdefault(jobs[owner], Counter())[row["state"]] += 1
        return {
            experiment_id: {"in_queue": True, "queue_counts": states}
            for experiment_id, states in counts.items()
        }, set()

    def follow(self) -> None:
        queued, unknown = self.queued()
        for experiment_id in list(self.following):
            if experiment_id in unknown:
                continue
            try:
                status = queued.get(experiment_id) or status_request(
                    self.repo, self.config, experiment_id
                )
            except ExpctlError as exc:
                self.fail(experiment_id, exc)
                del self.following[experiment_id]
                continue
            if status.get("receipt_status") == "collected" or "closed" in status:
                self.leave_to_others(experiment_id)
                continue
            state = _status_state(status)
            if status.get("in_queue"):
                self.gone_since.pop(experiment_id, None)
                if state != self.following[experiment_id]:
                    self.following[experiment_id] = state
                    self.say(f"{experiment_id} is {state}")
                continue
            now = time.monotonic()
            gone = now - self.gone_since.setdefault(experiment_id, now)
            if _has_ended(status) or gone >= RUN_SETTLE_SECONDS:
                self.collect(experiment_id, state, give_up=gone >= RUN_SETTLE_SECONDS)

    def collect(self, experiment_id: str, state: str, *, give_up: bool) -> None:
        try:
            collection = collect_request(self.repo, self.config, experiment_id)
        except ExpctlTryLater:
            return
        except ExpctlError as exc:
            if not _awaits_collection(self.repo, self.config, experiment_id):
                self.leave_to_others(experiment_id)
                return
            if not give_up:
                # Log files can take a while to appear on a shared file system.
                self.say_once(
                    experiment_id,
                    f"{experiment_id} is {state}, but cannot be collected yet: {exc}",
                )
                return
            self.fail(experiment_id, exc)
            with contextlib.suppress(ExpctlError):
                _record_collection_error(
                    self.repo, self.config, experiment_id, state=state, error=str(exc)
                )
        else:
            execution = collection["scheduler"]
            result = {
                "experiment_id": experiment_id,
                "state": execution.get("state", state),
                "missing_metrics": collection["missing_metrics"],
            }
            for key in ("started_at", "finished_at"):
                if execution.get(key):
                    result[key] = execution[key]
            self.collected.append(result)
            ran = _ran(execution)
            self.say(
                f"{experiment_id} is {result['state']}"
                + (f" after {ran}" if ran else "")
                + "; results collected"
            )
        del self.following[experiment_id]
        self.pusher.push([experiment_id], action="collect")

    def clean(self) -> None:
        """Remove the worktrees of successful jobs once their results are pushed."""
        if not self.pusher.enabled or self.pusher.error is not None:
            return
        for result in self.collected[self.cleaned :]:
            self.cleaned += 1
            experiment_id = result["experiment_id"]
            receipt_path = (
                result_dir(self.repo, self.config, experiment_id) / "receipt.json"
            )
            try:
                receipt = _load_receipt(receipt_path)
                worktree = receipt.get("worktree")
                if not worktree or not _submitted_here(receipt, by_anyone=False):
                    continue
                if result["state"] != "COMPLETED":
                    why = f" {worktree}, as the job is {result['state']}"
                elif experiment_id in self.pusher.refused:
                    why = f" {worktree}, as its results were not pushed"
                else:
                    clean_request(self.repo, self.config, experiment_id)
                    self.say(f"removed the worktree of {experiment_id}")
                    continue
            except (ExpctlError, OSError) as exc:
                why = f": {exc}"
            self.say(
                f"{experiment_id} keeps its worktree{why}\n"
                f"When it is not needed any more: expctl clean {experiment_id}"
            )

    def finish(self) -> dict[str, Any]:
        """Run until every job is collected and everything is pushed."""
        # What an interrupted run could not push any more.
        self.pusher.push(list(self.following), action="submit")
        self.submit()
        if count := len(self.waiting) + len(self.following):
            self.say(
                f"waiting for {count} job{'s' if count != 1 else ''}. Keep this "
                "running, for example in tmux. If it stops, the jobs go on, and "
                "expctl run takes over from here."
            )
        while True:
            self.follow()
            if self.waiting:
                self.submit()
            self.pusher.retry()
            self.clean()
            if not (self.waiting or self.following or self.pusher.is_worth_waiting()):
                break
            recent = time.monotonic() - self.news_at < RUN_POLL_SLOWS_AFTER
            time.sleep(RUN_POLL_SECONDS[0 if recent else 1])
        return {
            "submitted": self.submitted,
            "collected": self.collected,
            "failed": self.failed,
            "pushed": self.pusher.enabled and self.pusher.error is None,
        }


def report_path(repo: Path, config: Config, experiment_id: str) -> Path:
    return result_dir(repo, config, experiment_id) / "report.md"


def _format_metric(value: object) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "n/a"
    return format(value, "g") if isinstance(value, float) else str(value)


def _render_report(
    request: dict[str, Any],
    receipt: dict[str, Any],
    metrics: dict[str, dict[str, Any]],
    *,
    request_file: str,
    conclusion: str | None = None,
) -> str:
    code = request["code"]
    collection = receipt.get("collection")
    collection = collection if isinstance(collection, dict) else {}
    scheduler = collection.get("scheduler")
    scheduler = scheduler if isinstance(scheduler, dict) else {}
    exit_codes = sorted(
        {
            str(row["exit_code"])
            for row in scheduler.get("jobs", [])
            if isinstance(row, dict) and row.get("exit_code")
        }
    )
    verdict = str(scheduler.get("state") or "UNKNOWN")
    if exit_codes:
        verdict += f" (exit {', '.join(exit_codes)})"
    request_line = f"`{request_file}`"
    if request.get("rerun_of"):
        request_line += f" (rerun of `{request['rerun_of']}`"
        if request.get("rerun_reason"):
            request_line += f": {request['rerun_reason']}"
        request_line += ")"
    submitted = " ".join(
        filter(
            None,
            [
                str(receipt.get("job_id") or "unknown"),
                (
                    f"submitted {receipt['submitted_at']}"
                    if receipt.get("submitted_at")
                    else ""
                ),
                f"by {receipt['submitted_by']}" if receipt.get("submitted_by") else "",
            ],
        )
    )
    logs = [str(log) for log in collection.get("logs", []) if log]
    facts = [
        ("Request", request_line),
        ("Backend", receipt.get("backend", "slurm")),
        ("Host", receipt.get("hostname")),
        ("GPUs", _format_gpus(receipt.get("gpus"))),
        ("Commit", f"`{code['commit']}` ({code['branch']})"),
        ("Job", submitted),
        ("Execution", verdict),
        ("Ran", _ran(scheduler)),
        ("Finished", scheduler.get("finished_at")),
        ("Collected", collection.get("collected_at")),
        ("Logs", ", ".join(f"`{log}`" for log in logs) or "none"),
    ]
    lines = [f"# {request['title']}", ""]
    lines.extend(f"- {label}: {value}" for label, value in facts if value)
    lines.extend(
        [
            "",
            "## Question",
            "",
            str(request["question"]),
            "",
            "## Decision rule",
            "",
            str(request["decision_rule"]),
            "",
            "## Metrics",
            "",
        ]
    )
    log_names = sorted(metrics)
    if log_names:
        columns = " | ".join(f"`{name}`" for name in log_names)
        lines.append(f"| metric | {columns} |")
        lines.append("|---|" + "---|" * len(log_names))
        for metric in request["outputs"]["metrics"]:
            cells = [
                _format_metric((metrics[name] or {}).get(metric)) for name in log_names
            ]
            lines.append(f"| {metric} | " + " | ".join(cells) + " |")
    else:
        lines.append("No metrics were extracted.")
    missing = [str(name) for name in collection.get("missing_metrics", []) or []]
    if missing:
        rendered = ", ".join(f"`{name}`" for name in missing)
        lines.extend(["", f"Missing from every log: {rendered}"])
    if conclusion:
        lines.extend(["", "## Conclusion", "", conclusion, ""])
        return "\n".join(lines)
    lines.extend(
        [
            "",
            "## Observations",
            "",
            (
                "<!-- What the logs show beyond the numbers: failures, warnings, "
                "qualitative samples. -->"
            ),
            "",
            "## Conclusion",
            "",
            "<!-- Apply the decision rule. What is the next decision? -->",
            "",
        ]
    )
    return "\n".join(lines)


def report_request(
    repo: Path, config: Config, experiment_id: str, *, conclusion: str | None = None
) -> dict[str, Any]:
    """Write results/<id>/report.md from the request, receipt, and metrics.

    Without a conclusion, the report has sections that are left to fill in.
    """
    if conclusion is not None:
        conclusion = conclusion.replace("\r\n", "\n").strip()
        if not conclusion:
            raise ExpctlError("the conclusion is empty")
    request, path = load_request(repo, config, experiment_id, check_git=False)
    destination = result_dir(repo, config, experiment_id)
    receipt_path = destination / "receipt.json"
    if not receipt_path.is_file():
        raise ExpctlError(f"not submitted yet: no receipt at {receipt_path}")
    receipt = _load_receipt(receipt_path)
    backend = _receipt_backend(receipt)
    if receipt.get("status") != "collected":
        raise ExpctlError(
            f"results for {experiment_id} are not collected yet (receipt status: "
            f"{receipt.get('status', 'invalid')}); run expctl collect "
            f"{experiment_id} first"
        )
    target = report_path(repo, config, experiment_id)
    if target.exists():
        raise ExpctlError(f"report already exists: {target}; edit it in place")
    metrics_path = destination / "metrics.json"
    metrics: dict[str, dict[str, Any]] = {}
    if metrics_path.is_file():
        loaded = _load_json_object(metrics_path, "metrics file")
        metrics = {
            str(name): values
            for name, values in loaded.items()
            if isinstance(values, dict)
        }
    content = _render_report(
        request,
        receipt,
        metrics,
        request_file=str(path.relative_to(repo)).replace("\\", "/"),
        conclusion=conclusion,
    )
    _exclusive_write_text(target, content)
    collection = receipt.get("collection")
    collection = collection if isinstance(collection, dict) else {}
    scheduler = collection.get("scheduler")
    found = sorted({metric for values in metrics.values() for metric in values})
    return {
        "experiment_id": experiment_id,
        "backend": backend,
        "path": str(target.relative_to(repo)).replace("\\", "/"),
        "result_path": str(destination.relative_to(repo)).replace("\\", "/"),
        "metrics": found,
        "missing_metrics": list(collection.get("missing_metrics", []) or []),
        "scheduler": scheduler.get("state") if isinstance(scheduler, dict) else None,
        "conclusion": conclusion,
    }


def _receipt_summary(repo: Path, receipt_path: Path) -> str:
    """One line about an existing receipt: who submitted what, and how it ended."""
    try:
        receipt = _load_receipt(receipt_path)
    except ExpctlError:
        return "unreadable receipt"
    parts: list[str] = []
    try:
        backend = _receipt_backend(receipt)
    except ExpctlError:
        return "receipt with unsupported backend"
    job_id = receipt.get("job_id")
    if job_id:
        parts.append(f"{backend} job {job_id}")
    if backend == "local" and receipt.get("pid"):
        parts.append(f"PID {receipt['pid']}")
    when, who = receipt.get("submitted_at"), receipt.get("submitted_by")
    if when or who:
        parts.append(
            " ".join(filter(None, ["submitted", when, f"by {who}" if who else ""]))
        )
    if receipt.get("status"):
        parts.append(f"receipt status {receipt['status']}")
    if job_id and backend == "slurm":
        try:
            state = _scheduler_status(repo, str(job_id))["state"]
        except ExpctlError:  # no sacct on this host
            state = "UNKNOWN"
        if state != "UNKNOWN":
            parts.append(f"sacct {state}")
    elif job_id:
        if host_error := _local_host_error(receipt):
            parts.append(host_error)
        else:
            accounting, _ = _local_accounting(
                receipt, receipt_path.parent / "local-status.json"
            )
            parts.append(f"local {accounting['state']}")
    return ", ".join(parts) or "no details"


def _next_rerun_id(repo: Path, config: Config, experiment_id: str) -> str:
    base = RERUN_SUFFIX_RE.sub("", experiment_id)
    number = 2
    while request_path(repo, config, f"{base}-r{number}").exists():
        number += 1
    return f"{base}-r{number}"


def rerun_request(
    repo: Path,
    config: Config,
    experiment_id: str,
    *,
    new_id: str | None = None,
    reason: str | None = None,
    check_git: bool = True,
) -> dict[str, Any]:
    """Copy a submitted request under a new ID so it can be submitted again.

    The copy is byte-identical apart from the top-level `id` line, which is
    followed by `rerun_of` (and `rerun_reason` when given); any earlier
    `rerun_of`/`rerun_reason` lines are dropped so the chain always points at
    the immediate predecessor. Commit and worktree stay the same: `submit`
    reuses an existing worktree that sits at the pinned commit. The original
    request, its receipt, and its logs are untouched.
    """
    _, path = load_request(repo, config, experiment_id, check_git=False)
    receipt_path = result_dir(repo, config, experiment_id) / "receipt.json"
    if receipt_path.is_file():
        receipt = _load_receipt(receipt_path)
        if not isinstance(receipt.get("job_id"), str) or not receipt["job_id"]:
            raise ExpctlError(
                f"nothing to rerun safely: {experiment_id} has no confirmed job ID "
                f"(receipt status: {receipt.get('status', 'invalid')})"
            )
    elif not report_path(repo, config, experiment_id).is_file():
        # A report without a receipt means the experiment ran without expctl.
        raise ExpctlError(
            f"nothing to rerun: {experiment_id} has no receipt; submit it instead"
        )
    new_id = (
        _next_rerun_id(repo, config, experiment_id)
        if new_id is None
        else _dated_experiment_id(new_id)
    )
    new_path = request_path(repo, config, new_id)
    if new_path.exists():
        raise ExpctlError(f"request already exists: {new_path}")
    if reason is not None and any(c in reason for c in '"\\\n\r'):
        raise ExpctlError(
            "rerun reason cannot contain quotes, backslashes, or newlines"
        )

    output: list[str] = []
    replaced = in_table = False
    with path.open(encoding="utf-8", newline="") as handle:  # keep CRLF as is
        source = handle.read()
    for line in source.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        newline = line[len(body) :]
        if body.lstrip().startswith("["):
            in_table = True
        id_match = ID_LINE_RE.match(body)
        if not in_table and not replaced and id_match:
            indent = id_match.group(1)
            output.append(f'{indent}id = "{new_id}"{newline}')
            output.append(f'{indent}rerun_of = "{experiment_id}"{newline}')
            if reason is not None:
                output.append(f'{indent}rerun_reason = "{reason}"{newline}')
            replaced = True
            continue
        if not in_table and re.match(r"^\s*rerun_(of|reason)\s*=", body):
            continue
        output.append(line)
    if not replaced:
        raise ExpctlError(f"could not find the top-level id line in {path}")

    _exclusive_write_text(new_path, "".join(output))
    try:
        request, _ = load_request(repo, config, new_id, check_git=check_git)
    except ExpctlError:
        new_path.unlink()
        raise
    return {
        "experiment_id": new_id,
        "rerun_of": experiment_id,
        "backend": _execution_table(request)[0],
        "path": str(new_path.relative_to(repo)).replace("\\", "/"),
        "commit": request["code"]["commit"],
        "worktree": request["code"]["worktree"],
    }


def _close_request(
    repo: Path, config: Config, experiment_id: str, *, reason: str
) -> dict[str, Any]:
    path = request_path(repo, config, experiment_id)
    if not path.is_file():
        raise ExpctlError(f"request not found: {path}")
    status = str(_stored_request_state(repo, config, experiment_id)["status"])
    if status in {"closed", "reviewed"}:
        raise ExpctlError(f"{experiment_id} is already {status}")
    warning = None
    if status == "invalid":
        warning = "its receipt cannot be read, so a job may still be running"
    elif status not in {"requested", "collected"}:
        live = status_request(repo, config, experiment_id)
        status = _status_state(live)
        if not live.get("job_id"):
            warning = "no job ID was recorded, so a job may still be running"
        elif _slurm_state_name(status) is None:
            detail = f" ({live['detail']})" if live.get("detail") else ""
            warning = f"its job could not be checked and may still be running{detail}"
        elif not _status_is_terminal(live):
            raise ExpctlError(
                f"job {live['job_id']} is still {status}; stop it first: "
                f"expctl cancel {experiment_id}"
            )
        else:
            warning = "its job has finished, but the results were not collected"
    target = closure_path(repo, config, experiment_id)
    record = {
        "schema_version": 1,
        "experiment_id": experiment_id,
        "closed_at": dt.datetime.now(dt.UTC).isoformat(),
        "closed_by": getpass.getuser(),
        "reason": reason,
        "status": status,
    }
    _exclusive_write_text(
        target, json.dumps(record, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    )
    result: dict[str, Any] = {
        "experiment_id": experiment_id,
        "path": str(target.relative_to(repo)).replace("\\", "/"),
        "status": status,
    }
    if warning:
        result["warning"] = warning
    return result


def close_requests(
    repo: Path, config: Config, experiment_ids: list[str], *, reason: str
) -> dict[str, Any]:
    """Record that experiments will not go any further, and why.

    The record is `results/<id>/closed.json`; the request, the receipt, and
    any collected evidence stay as they are. A closed experiment is no longer
    submitted, collected, validated, or listed as open. A job known to be
    queued or running has to be cancelled first; one that cannot be checked,
    for example because its host is gone, only adds a warning. Each request is
    handled on its own, and failures are reported in the result.
    """
    reason = reason.strip()
    if not reason:
        raise ExpctlError("close needs a non-empty --reason")
    closed: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    for experiment_id in experiment_ids:
        try:
            closed.append(_close_request(repo, config, experiment_id, reason=reason))
        except ExpctlError as exc:
            failed.append({"experiment_id": experiment_id, "error": str(exc)})
    return {
        "requested": experiment_ids,
        "reason": reason,
        "closed": closed,
        "failed": failed,
    }


def reopen_requests(
    repo: Path, config: Config, experiment_ids: list[str]
) -> dict[str, Any]:
    """Undo `close` by removing the closure records."""
    reopened: list[dict[str, Any]] = []
    failed: list[dict[str, str]] = []
    for experiment_id in experiment_ids:
        target = closure_path(repo, config, experiment_id)
        try:
            target.unlink()
        except FileNotFoundError:
            error = f"{experiment_id} is not closed"
            failed.append({"experiment_id": experiment_id, "error": error})
            continue
        except OSError as exc:
            error = f"could not remove {target}: {exc}"
            failed.append({"experiment_id": experiment_id, "error": error})
            continue
        with contextlib.suppress(OSError):
            target.parent.rmdir()  # only succeeds when nothing else is in it
        status = _stored_request_state(repo, config, experiment_id)["status"]
        reopened.append({"experiment_id": experiment_id, "status": status})
    return {"requested": experiment_ids, "reopened": reopened, "failed": failed}


def _render_table(headers: tuple[str, ...], rows: list[tuple[object, ...]]) -> str:
    """Render a compact, control-safe table using terminal display widths."""
    if not rows:
        return ""
    if any(len(row) != len(headers) for row in rows):
        raise ValueError("table rows must match the header width")
    safe_headers = tuple(_safe_list_cell(header) for header in headers)
    safe_rows = [tuple(_safe_list_cell(value) for value in row) for row in rows]
    widths = tuple(
        max(
            _display_width(header),
            *(_display_width(row[index]) for row in safe_rows),
        )
        for index, header in enumerate(safe_headers)
    )

    def render_row(row: tuple[str, ...]) -> str:
        return "  ".join(
            _fit_list_cell(value, width)
            for value, width in zip(row, widths, strict=True)
        ).rstrip()

    rule = _list_rule_character()
    separator = "  ".join(rule * width for width in widths).rstrip()
    return "\n".join(
        [render_row(safe_headers), separator, *(render_row(row) for row in safe_rows)]
    )


def _render_next_steps(next_steps: list[str]) -> str:
    return "\n".join(
        [
            "NEXT STEPS",
            _render_table(
                ("STEP", "ACTION"),
                [(index, step) for index, step in enumerate(next_steps, start=1)],
            ),
        ]
    )


def _render_summary(
    heading: str,
    fields: list[tuple[str, object]],
    *,
    next_steps: list[str] | None = None,
) -> str:
    visible = [(label, value) for label, value in fields if value not in (None, "")]
    lines = [heading]
    if visible:
        lines.append(_render_table(("FIELD", "VALUE"), visible))
    if next_steps:
        lines.extend(["", _render_next_steps(next_steps)])
    return "\n".join(lines)


def _render_new_result(result: dict[str, Any]) -> str:
    experiment_id = str(result["experiment_id"])
    path = str(result["path"])
    return _render_summary(
        "REQUEST CREATED",
        [
            ("Experiment", experiment_id),
            ("Path", path),
            ("Copied from", result.get("copied_from")),
            ("Changed", ", ".join(item["field"] for item in result["changed"])),
            ("Commit", result["commit"]),
            ("Branch", result["branch"]),
            ("Worktree", result["worktree"]),
            (
                "Uncommitted",
                len(result.get("uncommitted_changes", [])) or None,
            ),
        ],
        next_steps=[
            f"{'Review' if result.get('copied_from') else 'Edit'} {path}",
            shlex.join(["expctl", "validate", experiment_id]),
        ],
    )


def _render_set_result(result: dict[str, Any]) -> str:
    experiment_id = str(result["experiment_id"])
    if not result["changed"]:
        return f"{experiment_id} already has these values; nothing changed."

    def cell(value: Any) -> str:
        text = "(none)" if value is None else str(value)
        return _fit_list_cell(_safe_list_cell(text), 48).rstrip()

    return "\n".join(
        [
            f"CHANGED {experiment_id}",
            _render_table(
                ("FIELD", "BEFORE", "AFTER"),
                [
                    (item["field"], cell(item["before"]), cell(item["after"]))
                    for item in result["changed"]
                ],
            ),
            "",
            _render_next_steps([shlex.join(["expctl", "validate", experiment_id])]),
        ]
    )


def _render_failed(result: dict[str, Any]) -> list[str]:
    """The error table of a command that handled several requests, if any."""
    failed = [
        (str(item.get("experiment_id")), str(item.get("error")))
        for item in result.get("failed", [])
    ]
    return ["", _render_table(("EXPERIMENT ID", "ERROR"), failed)] if failed else []


def _render_pin_result(result: dict[str, Any], *, selection: list[str]) -> str:
    requested, pinned = result["requested"], result["pinned"]
    if not requested:
        return "No requests waiting to be submitted; nothing to pin."
    where = f"{result['commit'][:12]} ({result['branch'] or 'detached HEAD'})"
    lines = [f"PINNED {len(pinned)} OF {len(requested)} REQUESTS TO {where}"]
    if pinned:
        lines.append(
            _render_table(
                ("EXPERIMENT ID", "PREVIOUS COMMIT"),
                [
                    (
                        item["experiment_id"],
                        (
                            str(item["previous_commit"])[:12]
                            if item["changed"]
                            else "unchanged"
                        ),
                    )
                    for item in pinned
                ],
            )
        )
    lines.extend(_render_failed(result))
    if uncommitted := len(result["uncommitted_changes"]):
        lines.extend(["", f"Uncommitted changes not in that commit: {uncommitted}"])
    changed = [item["path"] for item in pinned if item["changed"]]
    if changed:
        folder = str(PurePosixPath(changed[0]).parent)
        lines.extend(
            [
                "",
                _render_next_steps(
                    [
                        shlex.join(["expctl", "validate", *selection]),
                        shlex.join(["git", "add", folder]) + " && git commit",
                    ]
                ),
            ]
        )
    return "\n".join(lines)


def _render_close_result(result: dict[str, Any], *, selection: list[str]) -> str:
    requested, closed = result["requested"], result["closed"]
    if not requested:
        return "No open experiments; nothing to close."
    lines = [f"CLOSED {len(closed)} OF {len(requested)} EXPERIMENTS"]
    if closed:
        headers: tuple[str, ...] = ("EXPERIMENT ID", "WAS")
        rows: list[tuple[object, ...]] = [
            (item["experiment_id"], item["status"]) for item in closed
        ]
        if any(item.get("warning") for item in closed):
            headers = (*headers, "WARNING")
            rows = [
                (*row, item.get("warning", ""))
                for row, item in zip(rows, closed, strict=True)
            ]
        lines.append(_render_table(headers, rows))
    lines.extend(_render_failed(result))
    if closed:
        folder = str(PurePosixPath(closed[0]["path"]).parent.parent)
        lines.extend(
            [
                "",
                _render_next_steps(
                    [
                        shlex.join(["git", "add", folder]) + " && git commit",
                        "To reopen: "
                        + shlex.join(["expctl", "close", *selection, "--undo"]),
                    ]
                ),
            ]
        )
    return "\n".join(lines)


def _render_reopen_result(result: dict[str, Any]) -> str:
    requested, reopened = result["requested"], result["reopened"]
    if not requested:
        return "No closed experiments; nothing to reopen."
    lines = [f"REOPENED {len(reopened)} OF {len(requested)} EXPERIMENTS"]
    if reopened:
        lines.append(
            _render_table(
                ("EXPERIMENT ID", "STATUS"),
                [(item["experiment_id"], item["status"]) for item in reopened],
            )
        )
    lines.extend(_render_failed(result))
    return "\n".join(lines)


def _render_validate_summary(
    experiment_id: str, request: dict[str, Any], *, verified_nodes: int | None
) -> str:
    code, outputs = request["code"], request["outputs"]
    backend, execution = _execution_table(request)
    metrics = list(outputs["metrics"])
    requirements = list(request.get("notes", {}).get("requirements", []))
    env = execution.get("env", {})
    shown_metrics = ", ".join(metrics[:6]) + (", ..." if len(metrics) > 6 else "")
    return _render_summary(
        "REQUEST VALID",
        [
            ("Experiment", experiment_id),
            ("Backend", backend),
            ("Commit", f"{code['commit'][:12]} ({code['branch']})"),
            ("Script", execution["script"]),
            (
                "Nodes",
                (
                    _format_node_envelope(
                        verified_nodes, execution.get("max_concurrent_nodes")
                    )
                    if backend == "slurm"
                    else None
                ),
            ),
            (
                "Args",
                shlex.join(execution.get("args", [])) if backend == "local" else None,
            ),
            ("GPUs", _request_gpus(execution) if backend == "local" else None),
            ("Env", ", ".join(f"{k}={v}" for k, v in sorted(env.items())) or None),
            ("Logs", outputs["log_glob"]),
            ("Metrics", f"{len(metrics)}: {shown_metrics}"),
            ("Requires", ", ".join(requirements) or None),
            ("Rerun of", request.get("rerun_of")),
        ],
    )


def _render_show_result(
    experiment_id: str, request: dict[str, Any], state: dict[str, Any]
) -> str:
    code, outputs = request["code"], request["outputs"]
    backend, execution = _execution_table(request)
    notes = request.get("notes", {})
    status = str(state["status"])
    if state.get("job_id"):
        ran_on = state.get("backend", backend)
        if state.get("emulated_backend"):
            ran_on = f"{ran_on}, emulating {state['emulated_backend']}"
        status = f"{status} ({ran_on} job {state['job_id']})"
    elif state.get("detail"):
        status = f"{status} ({state['detail']})"
    rerun_of = request.get("rerun_of")
    if rerun_of and request.get("rerun_reason"):
        rerun_of = f"{rerun_of} ({request['rerun_reason']})"
    max_nodes = execution.get("max_concurrent_nodes")
    next_steps = {
        "requested": [
            shlex.join(["expctl", "validate", experiment_id]),
            shlex.join(["expctl", "submit", experiment_id, "--dry-run"]),
        ],
        "submitted": [shlex.join(["expctl", "status", experiment_id])],
        "cancel_requested": [shlex.join(["expctl", "status", experiment_id])],
        "collected": [shlex.join(["expctl", "report", experiment_id])],
    }.get(str(state["status"]))
    return _render_summary(
        "REQUEST",
        [
            ("Experiment", experiment_id),
            ("Title", request["title"]),
            ("Question", request["question"]),
            ("Decision rule", request["decision_rule"]),
            ("Rerun of", rerun_of),
            ("Status", status),
            ("Closed", state.get("closed_reason")),
            ("Backend", backend),
            ("Commit", f"{code['commit']} ({code['branch']})"),
            ("Worktree", code["worktree"]),
            ("Script", execution["script"]),
            (
                "Max nodes",
                (max_nodes or "unlimited") if backend == "slurm" else None,
            ),
            (
                "Args",
                shlex.join(execution.get("args", [])) if backend == "local" else None,
            ),
            ("GPUs", _request_gpus(execution) if backend == "local" else None),
            (
                "Env",
                ", ".join(
                    f"{k}={v}" for k, v in sorted(execution.get("env", {}).items())
                ),
            ),
            ("Logs", outputs["log_glob"]),
            ("Metrics", ", ".join(outputs["metrics"])),
            ("Requires", ", ".join(notes.get("requirements", []))),
            ("Instructions", notes.get("instructions")),
        ],
        next_steps=next_steps,
    )


def _render_validate_batch_result(result: dict[str, Any]) -> str:
    checked = list(result.get("checked", []))
    if not checked:
        return "No experiment requests."
    outcomes = {
        str(item["experiment_id"]): ("valid", str(item.get("backend", "")))
        for item in result.get("valid", [])
    }
    outcomes.update(
        (str(item["experiment_id"]), ("invalid", str(item.get("error", ""))))
        for item in result.get("invalid", [])
    )
    submitted = [str(item) for item in result.get("submitted", [])]
    outcomes.update(
        (experiment_id, ("submitted", "already run; not checked again"))
        for experiment_id in submitted
    )
    closed = [str(item) for item in result.get("closed", [])]
    outcomes.update(
        (experiment_id, ("closed", "closed; not checked")) for experiment_id in closed
    )
    invalid = len(result.get("invalid", []))
    valid = len(checked) - invalid - len(submitted) - len(closed)
    counts = f"{valid} VALID, {invalid} INVALID"
    if submitted:
        counts += f", {len(submitted)} ALREADY SUBMITTED"
    if closed:
        counts += f", {len(closed)} CLOSED"
    return "\n".join(
        [
            f"VALIDATED {len(checked)} REQUESTS: {counts}",
            _render_table(
                ("EXPERIMENT ID", "RESULT", "DETAIL"),
                [
                    (experiment_id, *outcomes[experiment_id])
                    for experiment_id in checked
                ],
            ),
        ]
    )


def _render_doctor_result(
    result: dict[str, Any],
    *,
    require_cluster: bool = False,
    required_backend: str | None = None,
) -> str:
    checks = result["checks"]
    selected = "slurm" if require_cluster else required_backend
    local_ready = bool(result.get("local_ready", result["cluster_ready"]))
    slurm_ready = bool(result.get("slurm_ready", result["cluster_ready"]))
    local_note = ""
    slurm_note = ""
    if selected is None:
        if not local_ready:
            local_note = "informational; --backend local makes it required"
        if not slurm_ready:
            slurm_note = "informational; --backend slurm makes it required"
    lines = [
        "EXPCTL DOCTOR",
        _render_table(
            ("AREA", "STATUS", "NOTE"),
            [
                (
                    "Repository",
                    "READY" if result["repository_ready"] else "NOT READY",
                    "",
                ),
                (
                    "Local",
                    "READY" if local_ready else "NOT READY",
                    local_note,
                ),
                (
                    "SLURM",
                    "READY" if slurm_ready else "NOT READY",
                    slurm_note,
                ),
            ],
        ),
        "",
        "CHECKS",
    ]
    check_rows: list[tuple[object, ...]] = []
    for check in checks:
        scope_required = (
            check["scope"] == "repository"
            or (check["scope"] == "execution" and selected in {"local", "slurm"})
            or (check["scope"] == "local" and selected == "local")
            or (check["scope"] in {"slurm", "cluster"} and selected == "slurm")
        )
        if check["ok"]:
            status = "OK"
        elif not check["required"]:
            status = "OPTIONAL"
        elif scope_required:
            status = "FAIL"
        else:
            status = "INFO"
        check_rows.append((check["name"], status, check["detail"]))
    lines.append(_render_table(("CHECK", "STATUS", "DETAIL"), check_rows))
    if not result["repository_ready"]:
        next_steps = ["Fix the failed repository checks above."]
    elif selected == "slurm" and not slurm_ready:
        next_steps = [
            "Run expctl on a POSIX cluster host with the missing SLURM tools."
        ]
    elif selected == "local" and not local_ready:
        next_steps = [
            "Run expctl on a Linux compute node (fcntl, /proc), not a login node."
        ]
    elif selected is None and (not local_ready or not slurm_ready):
        next_steps = [
            "Repository is ready for authoring.",
            "On the execution host, run: expctl doctor --backend local|slurm",
        ]
    else:
        next_steps = []
    if next_steps:
        lines.extend(["", _render_next_steps(next_steps)])
    return "\n".join(lines)


def _format_node_envelope(verified: object, declared: object) -> str:
    verified_text = (
        "not derived from script" if verified is None else f"{verified} verified"
    )
    declared_text = "unlimited" if declared is None else f"{declared} declared"
    return f"{verified_text} / {declared_text}"


def _request_gpus(local: dict[str, Any]) -> str:
    """How many GPUs a [local] request claims, as its summaries show it."""
    gpus = local.get("gpus")
    return "every GPU on the host" if gpus is None else str(gpus)


def _format_gpus(gpus: object) -> str | None:
    """A local job's claimed GPUs; None when expctl did not manage them."""
    if not isinstance(gpus, list):
        return None
    return ",".join(str(gpu) for gpu in gpus) or "none"


def _render_submit_result(
    result: dict[str, Any],
    *,
    dry_run: bool,
    worktree_root: Path | None,
    skip_node_check: bool,
    backend: str | None = None,
    allow_login_node: bool = False,
) -> str:
    experiment_id = str(result["experiment_id"])
    result_backend = str(result.get("backend", "slurm"))
    emulated = result.get("emulated_backend")
    nodes = None
    if "verified_max_concurrent_nodes" in result:
        nodes = _format_node_envelope(
            result.get("verified_max_concurrent_nodes"),
            result.get("declared_max_concurrent_nodes"),
        )
    warnings = [str(warning) for warning in result.get("warnings", [])]
    fields: list[tuple[str, object]] = [
        ("Experiment", experiment_id),
        (
            "Backend",
            f"{result_backend} ({emulated} script)" if emulated else result_backend,
        ),
        ("Job", result.get("job_id")),
        ("Array", result.get("array")),
        ("PID", result.get("pid")),
        ("Host", result.get("hostname")),
        ("GPUs", _format_gpus(result.get("gpus"))),
        ("Commit", result.get("commit")),
        ("Worktree", result.get("worktree")),
        ("Log", result.get("log")),
        ("Nodes", nodes),
        ("Warning", "; ".join(warnings) if warnings else None),
    ]
    if dry_run:
        fields.append(("Command", shlex.join(result["command"])))
        submit_command = ["expctl", "submit", experiment_id]
        if backend is not None:
            submit_command.extend(["--backend", backend])
        if worktree_root is not None:
            submit_command.extend(["--worktree-root", str(worktree_root)])
        if skip_node_check:
            submit_command.append("--skip-node-check")
        if allow_login_node:
            submit_command.append("--allow-login-node")
        return _render_summary(
            "SUBMISSION PREVIEW",
            fields,
            next_steps=[shlex.join(submit_command)],
        )
    return _render_summary(
        "SUBMITTED",
        fields,
        next_steps=[shlex.join(["expctl", "status", experiment_id, "--watch"])],
    )


def _render_submit_batch_result(
    result: dict[str, Any],
    *,
    dry_run: bool,
    worktree_root: Path | None,
    skip_node_check: bool,
    backend: str | None = None,
    allow_login_node: bool = False,
    selection: list[str] | None = None,
) -> str:
    requested = list(result.get("requested", []))
    if not requested:
        return "No requested experiments without a receipt; nothing to submit."
    sections = [
        _render_submit_result(
            item,
            dry_run=dry_run,
            worktree_root=worktree_root,
            skip_node_check=skip_node_check,
            backend=backend,
            allow_login_node=allow_login_node,
        )
        for item in result.get("results", [])
    ]
    failed = [
        (str(item.get("experiment_id")), str(item.get("error")))
        for item in result.get("failed", [])
    ]
    done = len(sections)
    heading = "PREVIEWED" if dry_run else "SUBMITTED"
    summary = [f"{heading} {done} OF {len(requested)} REQUESTED"]
    if failed:
        summary.append(_render_table(("EXPERIMENT ID", "ERROR"), list(failed)))
    if dry_run and done:
        submit_command = ["expctl", "submit", *(selection or ["--all"])]
        if backend is not None:
            submit_command.extend(["--backend", backend])
        if worktree_root is not None:
            submit_command.extend(["--worktree-root", str(worktree_root)])
        if skip_node_check:
            submit_command.append("--skip-node-check")
        if allow_login_node:
            submit_command.append("--allow-login-node")
        summary.extend(["", _render_next_steps([shlex.join(submit_command)])])
    elif done:
        summary.extend(["", _render_next_steps(["expctl list"])])
    return "\n\n".join(sections + ["\n".join(summary)])


def _render_status_result(result: dict[str, Any], *, result_path: str) -> str:
    experiment_id = str(result["experiment_id"])
    receipt_status = str(result.get("receipt_status", "invalid"))
    counts = result.get("queue_counts", {})
    accounting = result.get("accounting", {})
    queue_rows = result.get("queue", [])
    cancellation = result.get("cancellation", {})
    closed = result.get("closed", {})
    state = _status_state(result)

    queue_summary = None
    if isinstance(counts, dict) and counts:
        queue_summary = ", ".join(
            f"{name}={count}" for name, count in sorted(counts.items())
        )
    reasons = sorted(
        {
            str(row.get("reason"))
            for row in queue_rows
            if isinstance(row, dict) and row.get("reason") not in (None, "", "None")
        }
    )
    exit_codes = (
        sorted(
            {
                str(row.get("exit_code"))
                for row in accounting.get("jobs", [])
                if isinstance(row, dict) and row.get("exit_code")
            }
        )
        if isinstance(accounting, dict)
        else []
    )
    detail = result.get("detail")
    if not detail and isinstance(accounting, dict):
        detail = accounting.get("detail")
    fields = [
        ("Experiment", experiment_id),
        ("Backend", result.get("backend", "slurm")),
        ("Status", state),
        ("Job", result.get("job_id")),
        ("PID", result.get("pid")),
        ("Host", result.get("hostname")),
        ("GPUs", _format_gpus(result.get("gpus"))),
        ("Receipt", receipt_status),
        ("Queue", queue_summary),
        ("Source", result.get("source")),
        ("Reason", ", ".join(reasons) if reasons else None),
        (
            "Execution",
            accounting.get("state")
            if (receipt_status == "collected" or closed)
            and isinstance(accounting, dict)
            else None,
        ),
        ("Exit", ", ".join(exit_codes) if exit_codes else None),
        ("Ran", _ran(accounting)),
        (
            "Finished",
            accounting.get("finished_at") if isinstance(accounting, dict) else None,
        ),
        (
            "Cancelled",
            " ".join(
                filter(
                    None,
                    [
                        str(cancellation.get("requested_at", "")),
                        (
                            f"by {cancellation['requested_by']}"
                            if cancellation.get("requested_by")
                            else ""
                        ),
                    ],
                )
            )
            if isinstance(cancellation, dict)
            else None,
        ),
        (
            "Cancel reason",
            cancellation.get("reason") if isinstance(cancellation, dict) else None,
        ),
        (
            "Closed",
            " ".join(
                [str(closed.get("closed_at") or "")]
                + ([f"by {closed['closed_by']}"] if closed.get("closed_by") else [])
            ).strip(),
        ),
        ("Close reason", closed.get("reason")),
        ("Checked", result.get("checked_at")),
        ("Detail", detail),
    ]
    if state == "CLOSED":
        next_steps = None
    elif not result.get("job_id"):
        next_steps = [f"Inspect {result_path}/receipt.json before retrying."]
    elif receipt_status == "collected" and result.get("report"):
        next_steps = [f"Review {result['report']}"]
    elif receipt_status == "collected":
        next_steps = [shlex.join(["expctl", "report", experiment_id])]
    elif not _status_is_terminal(result):
        next_steps = [shlex.join(["expctl", "status", experiment_id, "--watch"])]
    else:
        next_steps = [shlex.join(["expctl", "collect", experiment_id])]
    return _render_summary("EXPERIMENT STATUS", fields, next_steps=next_steps)


def _render_cancel_result(result: dict[str, Any]) -> str:
    experiment_id = str(result["experiment_id"])
    if result.get("dry_run"):
        cancel_command = ["expctl", "cancel", experiment_id]
        if result.get("reason"):
            cancel_command.extend(["--reason", str(result["reason"])])
        return _render_summary(
            "CANCELLATION PREVIEW",
            [
                ("Experiment", experiment_id),
                ("Backend", result.get("backend", "slurm")),
                ("Job", result["job_id"]),
                ("PID", result.get("pid")),
                ("Host", result.get("hostname")),
                ("Reason", result.get("reason")),
                ("Command", shlex.join(result["command"])),
            ],
            next_steps=[shlex.join(cancel_command)],
        )
    return _render_summary(
        "CANCELLATION REQUESTED",
        [
            ("Experiment", experiment_id),
            ("Backend", result.get("backend", "slurm")),
            ("Job", result["job_id"]),
            ("PID", result.get("pid")),
            ("Host", result.get("hostname")),
            ("Reason", result.get("reason")),
            ("Requested", result.get("requested_at")),
            ("By", result.get("requested_by")),
        ],
        next_steps=[shlex.join(["expctl", "status", experiment_id, "--watch"])],
    )


def _render_collect_result(result: dict[str, Any], *, experiment_id: str) -> str:
    scheduler = result.get("scheduler", {})
    scheduler_state = (
        scheduler.get("state") if isinstance(scheduler, dict) else scheduler
    )
    missing = result.get("missing_metrics", [])
    return _render_summary(
        "RESULTS COLLECTED",
        [
            ("Experiment", experiment_id),
            ("Backend", result.get("backend", "slurm")),
            ("Execution", scheduler_state),
            ("Ran", _ran(scheduler)),
            ("Logs", len(result.get("logs", []))),
            ("Metrics", result.get("metrics_file")),
            ("Missing", ", ".join(missing) if missing else "none"),
        ],
        next_steps=[shlex.join(["expctl", "report", experiment_id])],
    )


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'s' if count != 1 else ''}"


# More requests than this are listed by title only.
RUN_PLAN_DETAILS = 6
RUN_NOTE_LENGTH = 300


def _render_run_request(experiment_id: str, request: dict[str, Any]) -> list[str]:
    """What somebody who runs a request for another person has to know first."""
    backend, execution = _execution_table(request)
    code = request["code"]
    facts = [
        f"{execution['script']} ({backend})",
        *(
            f"up to {_plural(execution[key], noun)}"
            for key, noun in (("max_concurrent_nodes", "node"), ("gpus", "GPU"))
            if key in execution
        ),
        f"code {code['branch']} @ {code['commit'][:10]}",
    ]
    lines = [
        f"{experiment_id}  {_safe_list_cell(request['title'])}",
        f"  {_safe_list_cell(', '.join(facts))}",
    ]
    notes = request.get("notes", {})
    cut = False
    for name, value in notes.items():
        if name == "requirements" or not isinstance(value, str) or not value.strip():
            continue  # submitting checks the requirements
        note = _safe_list_cell(value)
        if len(note) > RUN_NOTE_LENGTH:
            note, cut = f"{note[:RUN_NOTE_LENGTH].rstrip()} ...", True
        lines.extend(
            textwrap.wrap(
                f"{name}: {note}",
                max(40, min(100, shutil.get_terminal_size().columns - 2)),
                initial_indent="  ",
                subsequent_indent="    ",
            )
        )
    if cut:
        lines.append(f"  The whole notes: expctl show {experiment_id}")
    return lines


def _render_run_plan(plan: dict[str, Any], *, target: str | None) -> str:
    """Describe what `run` is about to do; `target` is where results are pushed."""
    blocks: list[str] = []
    if submit := plan["submit"]:
        blocks.append(f"TO SUBMIT ({len(submit)})")
        if len(submit) > RUN_PLAN_DETAILS:
            rows = [
                (str(number), item["experiment_id"], item["request"]["title"])
                for number, item in enumerate(submit, 1)
            ]
            blocks.append(_render_table(("#", "EXPERIMENT ID", "TITLE"), rows))
        else:
            for number, item in enumerate(submit, 1):
                text = "\n".join(
                    _render_run_request(item["experiment_id"], item["request"])
                )
                # The numbers are for the answer to the question that follows.
                blocks.append(f"{number}. {text}" if len(submit) > 1 else text)
    if follow := plan["follow"]:
        rows = [(item["experiment_id"], item["job_id"]) for item in follow]
        blocks.append(
            "SUBMITTED BEFORE, TO COLLECT\n"
            + _render_table(("EXPERIMENT ID", "JOB ID"), rows)
        )
    if refused := plan["refused"]:
        rows = [(item["experiment_id"], item["error"]) for item in refused]
        blocks.append("CANNOT RUN\n" + _render_table(("EXPERIMENT ID", "WHY"), rows))
    if plan["elsewhere"]:
        blocks.append(
            "Not for this host: "
            + ", ".join(
                f"{_plural(count, 'experiment')} to be handled {place}"
                for place, count in plan["elsewhere"].items()
            )
        )
    if not submit and not follow:
        blocks.append("No request to submit here, and no job to collect.")
    elif target:
        blocks.append(
            f"Receipts, logs, and metrics are pushed to {target} as soon as they "
            "exist.\nNobody reads the logs before that; --no-push keeps them here."
        )
    return "\n\n".join(blocks)


def _render_run_result(result: dict[str, Any], *, target: str | None) -> str:
    rows = [
        (item["experiment_id"], item["state"], _ran(item) or "")
        for item in result["collected"]
    ]
    blocks = []
    if rows:
        blocks.append(_render_table(("EXPERIMENT ID", "RESULT", "RAN"), rows))
    if result["failed"]:
        failed = [(item["experiment_id"], item["error"]) for item in result["failed"]]
        blocks.append(_render_table(("EXPERIMENT ID", "ERROR"), failed))
    if not result["collected"]:
        blocks.append("No results were collected.")
    elif result["pushed"]:
        blocks.append(f"Done. The results are on {target}.")
    elif target:
        blocks.append("The results are here, but not pushed. Try again: expctl run")
    else:
        blocks.append("Done. The results are here; commit and push them yourself.")
    return "\n\n".join(blocks)


def _render_collect_batch_result(
    result: dict[str, Any],
    *,
    worktree_root: Path | None,
    selection: list[str] | None = None,
) -> str:
    uncollected = list(result.get("uncollected", []))
    if not uncollected:
        return "No submitted experiments awaiting collection; nothing to collect."
    sections = [
        _render_collect_result(item, experiment_id=str(item.get("experiment_id")))
        for item in result.get("results", [])
    ]
    pending = [
        (str(item.get("experiment_id")), str(item.get("detail")))
        for item in result.get("pending", [])
    ]
    failed = [
        (str(item.get("experiment_id")), str(item.get("error")))
        for item in result.get("failed", [])
    ]
    done = len(sections)
    summary = [f"COLLECTED {done} OF {len(uncollected)} SUBMITTED"]
    if pending:
        summary.append(_render_table(("EXPERIMENT ID", "NOT FINISHED"), pending))
    if failed:
        if pending:
            summary.append("")
        summary.append(_render_table(("EXPERIMENT ID", "ERROR"), failed))
    next_steps: list[str] = []
    if pending:
        collect_command = ["expctl", "collect", *(selection or ["--all"])]
        if worktree_root is not None:
            collect_command.extend(["--worktree-root", str(worktree_root)])
        next_steps.append(shlex.join(collect_command))
    if done:
        next_steps.append("expctl list")
    if next_steps:
        summary.extend(["", _render_next_steps(next_steps)])
    return "\n\n".join(sections + ["\n".join(summary)])


def _render_report_result(result: dict[str, Any]) -> str:
    experiment_id = str(result["experiment_id"])
    path = str(result["path"])
    found = result.get("metrics", [])
    missing = result.get("missing_metrics", [])
    return _render_summary(
        "REPORT CREATED",
        [
            ("Experiment", experiment_id),
            ("Backend", result.get("backend", "slurm")),
            ("Path", path),
            ("Execution", result.get("scheduler")),
            ("Metrics", ", ".join(found) if found else "none extracted"),
            ("Missing", ", ".join(missing) if missing else None),
        ],
        next_steps=[
            *(
                []
                if result.get("conclusion")
                else [f"Fill in Observations and Conclusion in {path}"]
            ),
            shlex.join(["git", "add", str(result["result_path"])]) + " && git commit",
        ],
    )


def _render_rerun_result(result: dict[str, Any]) -> str:
    experiment_id = str(result["experiment_id"])
    path = str(result["path"])
    return _render_summary(
        "RERUN REQUEST CREATED",
        [
            ("Experiment", experiment_id),
            ("Backend", result.get("backend", "slurm")),
            ("Rerun of", result["rerun_of"]),
            ("Path", path),
            ("Commit", result["commit"]),
            ("Worktree", result["worktree"]),
        ],
        next_steps=[
            shlex.join(["git", "add", path]),
            shlex.join(["git", "commit", "-m", f"Add rerun request {experiment_id}"]),
            shlex.join(["expctl", "submit", experiment_id]),
        ],
    )


def _render_clean_result(result: dict[str, Any]) -> str:
    experiment_id = str(result["experiment_id"])
    next_steps = None
    if result.get("dry_run"):
        heading = "CLEANUP PREVIEW"
        action = "would remove" if result.get("worktree_exists") else "already absent"
        if result.get("worktree_exists"):
            next_steps = [shlex.join(["expctl", "clean", experiment_id])]
    elif result.get("removed"):
        heading = "WORKTREE REMOVED"
        action = "removed"
    else:
        heading = "WORKTREE ALREADY CLEAN"
        action = "already absent"
    return _render_summary(
        heading,
        [
            ("Experiment", experiment_id),
            ("Worktree", result["worktree"]),
            ("Action", action),
        ],
        next_steps=next_steps,
    )


def _print_command_result(
    result: dict[str, Any], human_output: str, *, force_json: bool
) -> bool:
    """Print one command result; return whether human output was selected."""
    human = sys.stdout.isatty() and not force_json
    if human:
        print(_stdout_safe(human_output))
    else:
        print(json.dumps(result, indent=2, sort_keys=True))
    return human


LIST_HEADERS = ("EXPERIMENT ID", "STATUS", "TITLE")
LIST_LONG_COLUMNS = (
    ("id", "EXPERIMENT ID"),
    ("status", "STATUS"),
    ("backend", "BACKEND"),
    ("job_id", "JOB ID"),
    ("submitted_at", "SUBMITTED"),
    ("host", "HOST"),
    ("title", "TITLE"),
)
STATUS_COLORS = {
    "requested": "\x1b[36m",
    "preparing": "\x1b[33m",
    "submitting": "\x1b[33m",
    "submission_unknown": "\x1b[31m",
    "submitted": "\x1b[34m",
    "cancel_requested": "\x1b[35m",
    "collected": "\x1b[32m",
    "reviewed": "\x1b[32m",
    "closed": "\x1b[2m",
    "invalid": "\x1b[31m",
    "PENDING": "\x1b[33m",
    "CONFIGURING": "\x1b[33m",
    "REQUEUED": "\x1b[33m",
    "RUNNING": "\x1b[34m",
    "COMPLETING": "\x1b[34m",
    "SUSPENDED": "\x1b[35m",
    "MIXED": "\x1b[35m",
    "COMPLETED": "\x1b[32m",
    "FAILED": "\x1b[31m",
    "CANCELLED": "\x1b[31m",
    "TIMEOUT": "\x1b[31m",
    "OUT_OF_MEMORY": "\x1b[31m",
    "NODE_FAIL": "\x1b[31m",
    "BOOT_FAIL": "\x1b[31m",
    "PREEMPTED": "\x1b[31m",
}
ANSI_RESET = "\x1b[0m"


def _safe_list_cell(value: object) -> str:
    """Keep one request field on one terminal line without control sequences."""
    output: list[str] = []
    for character in str(value):
        if character in "\t\r\n":
            output.append(" ")
        elif unicodedata.category(character).startswith("C"):
            output.append("?")
        else:
            output.append(character)
    return "".join(output)


def _display_width(value: str) -> int:
    width = 0
    for character in value:
        if unicodedata.combining(character) or unicodedata.category(character) in {
            "Mn",
            "Me",
        }:
            continue
        width += 2 if unicodedata.east_asian_width(character) in {"W", "F"} else 1
    return width


def _stdout_safe(value: str) -> str:
    encoding = sys.stdout.encoding or "utf-8"
    try:
        value.encode(encoding)
        return value
    except LookupError:
        return value
    except UnicodeEncodeError:
        return value.encode(encoding, errors="replace").decode(encoding)


def _list_rule_character() -> str:
    return "─" if _stdout_safe("─") == "─" else "-"


def _fit_list_cell(value: str, width: int) -> str:
    if width < 1:
        return ""
    if _display_width(value) <= width:
        return value + " " * (width - _display_width(value))
    if width == 1:
        return "…"
    output: list[str] = []
    used = 0
    for character in value:
        character_width = _display_width(character)
        if used + character_width > width - 1:
            break
        output.append(character)
        used += character_width
    return "".join(output) + "…" + " " * (width - used - 1)


def _list_table_widths(
    rows: list[dict[str, str]], terminal_width: int
) -> tuple[int, int, int]:
    terminal_width = max(12, terminal_width)
    id_natural = max(
        _display_width(LIST_HEADERS[0]),
        *(_display_width(row["id"]) for row in rows),
    )
    status_natural = max(
        _display_width(LIST_HEADERS[1]),
        *(_display_width(row["status"]) for row in rows),
    )
    title_natural = max(
        _display_width(LIST_HEADERS[2]),
        *(_display_width(row["title"]) for row in rows),
    )
    gap_width = 4
    minimum_title = max(1, min(8, terminal_width // 4))
    fixed_space = max(2, terminal_width - gap_width - minimum_title)
    status_width = min(
        status_natural, max(1, min(terminal_width // 4, fixed_space - 1))
    )
    id_width = min(id_natural, max(1, fixed_space - status_width))
    title_width = max(
        1, min(title_natural, terminal_width - gap_width - id_width - status_width)
    )
    return id_width, status_width, title_width


def _render_list_table(
    rows: list[dict[str, str]], *, terminal_width: int, color: bool
) -> str:
    if not rows:
        return "No experiment requests."
    safe_rows = [
        {key: _safe_list_cell(row[key]) for key in ("id", "status", "title")}
        for row in rows
    ]
    widths = _list_table_widths(safe_rows, terminal_width)
    header = "  ".join(
        _fit_list_cell(value, width)
        for value, width in zip(LIST_HEADERS, widths, strict=True)
    ).rstrip()
    rule = _list_rule_character()
    separator = "  ".join(rule * width for width in widths).rstrip()
    lines = [header, separator]
    for row in safe_rows:
        identifier = _fit_list_cell(row["id"], widths[0])
        status = _fit_list_cell(row["status"], widths[1])
        title = _fit_list_cell(row["title"], widths[2]).rstrip()
        if color and row["status"] in STATUS_COLORS:
            status = f"{STATUS_COLORS[row['status']]}{status}{ANSI_RESET}"
        lines.append(f"{identifier}  {status}  {title}".rstrip())
    return "\n".join(lines)


def _local_timestamp(value: str) -> str:
    """Show a recorded ISO timestamp as local minutes; keep anything else as is."""
    try:
        moment = dt.datetime.fromisoformat(value)
    except ValueError:
        return value
    if moment.tzinfo is not None:
        moment = moment.astimezone()
    return moment.strftime("%Y-%m-%d %H:%M")


def _render_long_list_table(
    rows: list[dict[str, str]], *, terminal_width: int, color: bool
) -> str:
    """Render `list --long`, dropping detail columns that are empty in every row."""
    if not rows:
        return "No experiment requests."
    cells = [
        {
            key: _safe_list_cell(
                _local_timestamp(row[key])
                if key == "submitted_at" and row[key]
                else row[key]
            )
            for key, _ in LIST_LONG_COLUMNS
        }
        for row in rows
    ]
    columns = [
        (key, header)
        for key, header in LIST_LONG_COLUMNS
        if key in {"id", "status", "title"} or any(cell[key] for cell in cells)
    ]
    widths = {
        key: max(_display_width(header), *(_display_width(cell[key]) for cell in cells))
        for key, header in columns
    }
    # Every other column keeps its natural width; the title takes what is
    # left, but never shrinks below ten columns.
    fixed = sum(width + 2 for key, width in widths.items() if key != "title")
    widths["title"] = max(
        min(widths["title"], 10), min(widths["title"], terminal_width - fixed)
    )
    rule = _list_rule_character()
    lines = [
        "  ".join(
            _fit_list_cell(header, widths[key]) for key, header in columns
        ).rstrip(),
        "  ".join(rule * widths[key] for key, _ in columns).rstrip(),
    ]
    for cell in cells:
        rendered = []
        for key, _ in columns:
            value = _fit_list_cell(cell[key], widths[key])
            if key == "status" and color and cell[key] in STATUS_COLORS:
                value = f"{STATUS_COLORS[cell[key]]}{value}{ANSI_RESET}"
            rendered.append(value)
        lines.append("  ".join(rendered).rstrip())
    return "\n".join(lines)


def _render_list_tsv(rows: list[dict[str, str]], *, details: bool = False) -> str:
    keys = (
        [key for key, _ in LIST_LONG_COLUMNS] if details else ["id", "status", "title"]
    )
    return "\n".join(
        "\t".join(_safe_list_cell(row[key]) for key in keys) for row in rows
    )


def _list_color_enabled() -> bool:
    return (
        sys.stdout.isatty()
        and "NO_COLOR" not in os.environ
        and os.environ.get("TERM") != "dumb"
    )


LIST_STATUS_SCAN_BATCH_SIZE = 50


def _brief_receipt_error(error: ExpctlError) -> str:
    """Short list-row title for a receipt that could not be loaded.

    The row already names the request, so the receipt path and the raw
    exception text only push the useful part off the end of the table.
    """
    cause = error.__cause__
    if isinstance(cause, PermissionError):
        return "unreadable receipt: permission denied"
    if isinstance(cause, OSError):
        return f"unreadable receipt: {cause.strerror or cause}"
    if isinstance(cause, (UnicodeError, json.JSONDecodeError)):
        return "unreadable receipt: not valid JSON"
    return "invalid receipt: expected a JSON object"


def _stored_request_state(
    repo: Path, config: Config, experiment_id: str
) -> dict[str, Any]:
    """What the result directory records about a request, without asking a backend."""
    state = _receipt_state(repo, config, experiment_id)
    closure = _load_closure(repo, config, experiment_id)
    if closure is not None and state["status"] != "reviewed":
        state["status"] = "closed"
        if isinstance(closure.get("reason"), str):
            state["closed_reason"] = closure["reason"]
    return state


def _receipt_state(repo: Path, config: Config, experiment_id: str) -> dict[str, Any]:
    receipt_path = result_dir(repo, config, experiment_id) / "receipt.json"
    if not receipt_path.is_file():
        # A report without a receipt was written for a run outside expctl.
        reported = report_path(repo, config, experiment_id).is_file()
        return {"status": "reviewed" if reported else "requested"}
    try:
        receipt = _load_receipt(receipt_path)
    except ExpctlError as exc:
        return {"status": "invalid", "detail": _brief_receipt_error(exc)}
    status = receipt.get("status")
    if not isinstance(status, str) or not status:
        status = "invalid"
    elif status == "collected" and report_path(repo, config, experiment_id).is_file():
        status = "reviewed"
    state: dict[str, Any] = {"status": status}
    for key in (
        "backend",
        "emulated_backend",
        "job_id",
        "submitted_at",
        "submitted_by",
        "hostname",
    ):
        if isinstance(receipt.get(key), str) and receipt[key]:
            state[key] = receipt[key]
    if problem := _lookup(receipt, ("collection_error", "error")):
        state["problem"] = str(problem)
    return state


def _has_receipt(repo: Path, config: Config, experiment_id: str) -> bool:
    """Whether a request was ever submitted (its receipt exists)."""
    return (result_dir(repo, config, experiment_id) / "receipt.json").is_file()


def _awaits_submission(repo: Path, config: Config, experiment_id: str) -> bool:
    """Whether a request can still be submitted.

    It cannot once it has a receipt, has been closed, or has a report, which
    without a receipt means that it was run outside expctl.
    """
    return not (
        _has_receipt(repo, config, experiment_id)
        or closure_path(repo, config, experiment_id).is_file()
        or report_path(repo, config, experiment_id).is_file()
    )


def _refuse_finished_request(repo: Path, config: Config, experiment_id: str) -> None:
    """Raise for a request that was closed or reported without a receipt."""
    closure = _load_closure(repo, config, experiment_id)
    if closure is not None:
        reason = f" ({closure['reason']})" if closure.get("reason") else ""
        raise ExpctlError(
            f"{experiment_id} is closed{reason}; to reopen it: "
            f"expctl close {experiment_id} --undo"
        )
    report = report_path(repo, config, experiment_id)
    if report.is_file() and not _has_receipt(repo, config, experiment_id):
        raise ExpctlError(
            f"{experiment_id} has a report but no receipt, so it was run without "
            f"expctl: {report}. To run it again: expctl rerun {experiment_id}"
        )


def _is_finished(config: Config, status: str) -> bool:
    """Whether nothing is left to do for an experiment with this status."""
    return status in {"reviewed", "closed"} or (
        status == "collected" and not config.report_required
    )


def _list_row_status(
    repo: Path, config: Config, experiment_id: str
) -> tuple[str, str | None]:
    """Return a request's displayed state and, for pending SLURM jobs, its ID.

    Local jobs are refreshed immediately; SLURM job IDs are returned so the
    caller can refresh them together with one scheduler query.
    """
    receipt = result_dir(repo, config, experiment_id) / "receipt.json"
    if not receipt.is_file() or closure_path(repo, config, experiment_id).is_file():
        return _stored_request_state(repo, config, experiment_id)["status"], None
    try:
        receipt_data = _load_receipt(receipt)
    except ExpctlError as exc:
        raise ExpctlError(_brief_receipt_error(exc)) from exc
    stored_status = receipt_data.get("status")
    status = (
        stored_status if isinstance(stored_status, str) and stored_status else "invalid"
    )
    job_id = receipt_data.get("job_id")
    if (
        status in {"submitted", "cancel_requested"}
        and isinstance(job_id, str)
        and job_id
    ):
        if _receipt_backend(receipt_data) == "local":
            live = _local_status_request(
                repo,
                config,
                experiment_id,
                receipt_data,
                checked_at=dt.datetime.now(dt.UTC).isoformat(),
            )
            return _status_state(live), None
        return status, job_id
    if status == "collected" and report_path(repo, config, experiment_id).is_file():
        return "reviewed", None
    return status, None


def _list_row_details(
    repo: Path, config: Config, experiment_id: str, request: dict[str, Any]
) -> dict[str, str]:
    """The `list --long` columns: where and when a request ran, if it did."""
    state = _stored_request_state(repo, config, experiment_id)
    backend = state.get("backend") or _execution_table(request)[0]
    if state.get("emulated_backend"):
        backend = f"{backend} ({state['emulated_backend']})"
    return {
        "backend": backend,
        "job_id": state.get("job_id", ""),
        "submitted_at": state.get("submitted_at", ""),
        "host": state.get("hostname", ""),
    }


def _request_title(path: Path) -> str | None:
    """The title of a request file that need not be valid otherwise."""
    try:
        title = tomllib.loads(path.read_text(encoding="utf-8")).get("title")
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return None
    return title if isinstance(title, str) else None


def _list_request_batch(
    repo: Path,
    config: Config,
    paths: list[Path],
    *,
    commit_cache: dict[str, str | None],
    script_cache: dict[tuple[str, str, str], _ScriptCacheEntry],
    details: bool = False,
) -> tuple[list[dict[str, str]], str | None]:
    """Validate and refresh one bounded batch of request paths.

    Requests are parsed first so their pinned commits and scripts can be
    verified with a couple of batched Git queries instead of one Git process
    per request. Only requests that can still be submitted are verified against
    the pinned Git content: a submitted request can never be submitted again,
    so a later policy change (such as a new required script line) must not turn
    its recorded state into ``invalid``. A closed request keeps that state even
    when its file does not parse.
    """
    rows: list[dict[str, str]] = []
    loaded: list[tuple[int, str, dict[str, Any], bool]] = []
    for path in paths:
        experiment_id = path.stem
        try:
            data, _ = load_request(repo, config, experiment_id, check_git=False)
        except ExpctlError as exc:
            closed = closure_path(repo, config, experiment_id).is_file()
            rows.append(
                {
                    "id": experiment_id,
                    "status": "closed" if closed else "invalid",
                    "title": (closed and _request_title(path)) or str(exc),
                }
            )
            continue
        unsubmitted = _awaits_submission(repo, config, experiment_id)
        loaded.append((len(rows), experiment_id, data, unsubmitted))
        rows.append(
            {"id": experiment_id, "status": "requested", "title": data["title"]}
        )

    _prefill_git_caches(
        repo,
        config,
        [data for _, _, data, unsubmitted in loaded if unsubmitted],
        commit_cache=commit_cache,
        script_cache=script_cache,
    )

    submitted_rows: dict[str, list[dict[str, str]]] = {}
    for index, experiment_id, data, unsubmitted in loaded:
        try:
            if unsubmitted:
                _validate_request_git(
                    repo,
                    config,
                    data,
                    commit_cache=commit_cache,
                    script_cache=script_cache,
                )
            status, job_id = _list_row_status(repo, config, experiment_id)
        except ExpctlError as exc:
            rows[index] = {"id": experiment_id, "status": "invalid", "title": str(exc)}
            continue
        rows[index]["status"] = status
        if details:
            rows[index].update(_list_row_details(repo, config, experiment_id, data))
        if job_id is not None:
            submitted_rows.setdefault(job_id, []).append(rows[index])

    warning = None
    if submitted_rows:
        live_statuses, warning = _live_scheduler_statuses(repo, list(submitted_rows))
        for job_id, live_status in live_statuses.items():
            for row in submitted_rows.get(job_id, []):
                row["status"] = live_status
    return rows, warning


def _request_creation_times(repo: Path, config: Config) -> dict[str, int]:
    """Map request IDs to the committer time that first added their file.

    Returns an empty mapping when Git cannot answer (for example in an
    uninitialized repository); callers then fall back to lexical ordering.
    """
    pathspec = str(PurePosixPath(config.root) / "requests" / "*.toml")
    try:
        output = _git_text(
            repo,
            "log",
            "--diff-filter=A",
            "--format=%ct",
            "--name-only",
            "--",
            pathspec,
        )
    except ExpctlError:
        return {}
    times: dict[str, int] = {}
    timestamp: int | None = None
    for line in output.splitlines():
        if not line:
            continue
        if line.isdigit():
            timestamp = int(line)
        elif timestamp is not None:
            # The log is newest-first, so the last value seen for a path is
            # the earliest commit that added it.
            times[PurePosixPath(line).stem] = timestamp
    return times


def _list_sort_key(
    experiment_id: str, creation_times: dict[str, int]
) -> tuple[str, float, str]:
    """Order by ID date, then Git creation time, then the full ID.

    An uncommitted request file has no Git time and counts as the newest of
    its day.
    """
    return (
        experiment_id[:8],
        creation_times.get(experiment_id, float("inf")),
        experiment_id,
    )


def list_requests(
    repo: Path,
    config: Config,
    *,
    statuses: set[str] | None = None,
    sort_order: str = "oldest",
    limit: int | None = None,
    details: bool = False,
) -> list[dict[str, str]]:
    """List requests while avoiding work for rows that cannot be displayed.

    Rows are ordered by the ID's date part; same-day requests are ordered by
    the commit time that first added their file. Unfiltered limited listings
    process exactly the requested paths. A limited status-filtered listing
    scans in bounded batches and stops once enough matching rows have been
    resolved. Unlimited listings retain one full batch so SLURM status
    refreshes stay consolidated.
    """
    statuses = set() if statuses is None else statuses
    requests_dir = repo / config.root / "requests"
    paths = list(requests_dir.glob("*.toml"))
    creation_times = (
        _request_creation_times(repo, config)
        if len({path.stem[:8] for path in paths}) < len(paths)
        else {}
    )
    paths.sort(
        key=lambda path: _list_sort_key(path.stem, creation_times),
        reverse=sort_order == "newest",
    )
    if limit is not None and not statuses:
        paths = paths[:limit]

    batch_size = len(paths)
    if statuses and limit is not None:
        batch_size = max(LIST_STATUS_SCAN_BATCH_SIZE, limit)
    if batch_size == 0:
        return []

    selected: list[dict[str, str]] = []
    warnings: list[str] = []
    commit_cache: dict[str, str | None] = {}
    script_cache: dict[tuple[str, str, str], _ScriptCacheEntry] = {}
    for offset in range(0, len(paths), batch_size):
        rows, warning = _list_request_batch(
            repo,
            config,
            paths[offset : offset + batch_size],
            commit_cache=commit_cache,
            script_cache=script_cache,
            details=details,
        )
        if warning and warning not in warnings:
            warnings.append(warning)
        selected.extend(
            row for row in rows if not statuses or row["status"].casefold() in statuses
        )
        if limit is not None and len(selected) >= limit:
            break

    if warnings:
        print(f"warning: {'; '.join(warnings)}", file=sys.stderr)
    if details:
        for row in selected:  # invalid rows have no details to show
            for key, _ in LIST_LONG_COLUMNS:
                row.setdefault(key, "")
    return selected[:limit] if limit is not None else selected


# Lifecycle stages of an open experiment, in the order the overview lists them.
OVERVIEW_STAGES = (
    "share",
    "pull",
    "submit",
    "running",
    "collect",
    "waiting",
    "elsewhere",
    "report",
    "attention",
)
OVERVIEW_HEADERS = ("EXPERIMENT ID", "STATUS", "NEXT")


def _short_references(experiment_ids: list[str]) -> dict[str, str]:
    """Map each ID to the shortest reference that resolves back to it.

    That is the short name after the date when no other request shares it,
    since `resolve_experiment_id` matches a short name exactly before trying
    substrings, and the full ID otherwise.
    """
    short_names = {
        experiment_id: experiment_id.split("-", 1)[1]
        for experiment_id in experiment_ids
        if ID_RE.fullmatch(experiment_id)
    }
    counts = Counter(short_names.values())
    return {
        experiment_id: (
            short_name
            if (short_name := short_names.get(experiment_id))
            and counts[short_name] == 1
            and not ID_RE.fullmatch(short_name)
            else experiment_id
        )
        for experiment_id in experiment_ids
    }


def _job_elsewhere(repo: Path, config: Config, experiment_id: str) -> str | None:
    """Where a submitted job has to be checked, when that is not this host.

    A local job can only be checked on the host its receipt records, and a
    SLURM job only where the scheduler answers.
    """
    state = _stored_request_state(repo, config, experiment_id)
    if state["status"] in {"requested", "invalid"}:
        return None
    if state.get("backend", "slurm") == "local":
        host = state.get("hostname")
        return host if host and host != socket.gethostname() else None
    if shutil.which("squeue") is None and shutil.which("sacct") is None:
        return "the cluster"
    return None


def _submission_place(repo: Path, config: Config, experiment_id: str) -> str | None:
    """Where a request has to be submitted, when that is not this host."""
    request, _ = load_request(repo, config, experiment_id, check_git=False)
    if _execution_table(request)[0] == "slurm":
        ready = fcntl is not None and shutil.which("sbatch") is not None
        return None if ready else "the cluster"
    # A local job is tracked by its process start time, which needs Linux.
    ready = fcntl is not None and _process_start_token(os.getpid()) is not None
    return None if ready else "a Linux host"


@dataclasses.dataclass(frozen=True)
class SharedState:
    """What this checkout and its upstream branch do not have in common.

    Everything is read from local refs, so it is as recent as the last fetch.
    """

    upstream: str | None = None
    behind: int = 0
    # Requests with uncommitted changes, and those only in unpushed commits.
    uncommitted: frozenset[str] = frozenset()
    unpushed: frozenset[str] = frozenset()
    # The upstream receipts that changed since this checkout pulled, by experiment.
    newer: dict[str, dict[str, Any]] = dataclasses.field(default_factory=dict)


def _upstream_receipts(
    repo: Path, tracking: str, names: list[str]
) -> dict[str, dict[str, Any]]:
    """Read receipts from the upstream branch; an unreadable one is empty."""
    paths = [name for name in names if PurePosixPath(name).name == "receipt.json"]
    objects = _git_cat_file_batch(
        repo, "--batch", [f"{tracking}:{path}" for path in paths]
    )
    receipts: dict[str, dict[str, Any]] = {}
    for index, path in enumerate(paths):
        content = objects[index][1] if objects and index < len(objects) else None
        try:
            receipt = json.loads(content or b"{}")
        except ValueError:
            receipt = {}
        receipts[PurePosixPath(path).parent.name] = (
            receipt if isinstance(receipt, dict) else {}
        )
    return receipts


def _shared_state(repo: Path, config: Config) -> SharedState:
    root = PurePosixPath(config.root)
    requests = str(root / "requests")

    def request_ids(names: list[str]) -> frozenset[str]:
        paths = map(PurePosixPath, names)
        return frozenset(path.stem for path in paths if path.suffix == ".toml")

    try:
        uncommitted = request_ids(
            [
                *_git_names(repo, "diff", "--name-only", "-z", "HEAD", "--", requests),
                *_git_names(repo, "ls-files", "-z", "--others", "--", requests),
            ]
        )
    except ExpctlError:
        # Not a repository, or one without a commit.
        return SharedState()
    try:
        upstream = _upstream(repo)
        behind = int(
            _git_text(repo, "rev-list", "--count", f"HEAD..{upstream.tracking}")
        )
        unpushed = request_ids(
            _git_names(
                repo,
                "diff",
                "--name-only",
                "-z",
                f"{upstream.tracking}...HEAD",
                "--",
                requests,
            )
        )
        newer = (
            _git_names(
                repo,
                "diff",
                "--name-only",
                "-z",
                f"HEAD...{upstream.tracking}",
                "--",
                str(root / "results"),
            )
            if behind
            else []
        )
    except ExpctlError:
        # Without an upstream there is nobody known to share with.
        return SharedState(uncommitted=uncommitted)
    return SharedState(
        upstream=upstream.name,
        behind=behind,
        uncommitted=uncommitted,
        unpushed=unpushed,
        newer=_upstream_receipts(repo, upstream.tracking, newer),
    )


def _elapsed(since: dt.datetime) -> str:
    minutes = max(0, int((dt.datetime.now(dt.UTC) - since).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes} min"
    hours = minutes // 60
    return f"{hours} h" if hours < 48 else f"{hours // 24} days"


def _duration(seconds: float) -> str:
    minutes = int(seconds) // 60
    if minutes < 1:
        return f"{max(0, int(seconds))} s"
    hours, minutes = divmod(minutes, 60)
    if not hours:
        return f"{minutes} min"
    if hours < 48:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} days {hours} h" if hours else f"{days} days"


def _ran(execution: object) -> str | None:
    """How long a job took, if its accounting says when it began and ended."""
    if not isinstance(execution, dict):
        return None
    try:
        started, finished = (
            dt.datetime.fromisoformat(execution[key])
            for key in ("started_at", "finished_at")
        )
        return _duration((finished - started).total_seconds())
    except (KeyError, TypeError, ValueError):
        return None


def _submission_note(state: dict[str, Any]) -> str:
    """Who submitted a job and how long ago, as far as its receipt says."""
    job_id, who = state.get("job_id", "unknown"), state.get("submitted_by")
    note = f"{who} submitted job {job_id}" if who else f"Submitted as job {job_id}"
    try:
        submitted_at = dt.datetime.fromisoformat(state.get("submitted_at", ""))
    except ValueError:
        return note
    if submitted_at.tzinfo is None:
        return note
    return f"{note} {_elapsed(submitted_at)} ago"


def _pull_step(shared: SharedState, experiment_id: str) -> str:
    collected = shared.newer[experiment_id].get("status") == "collected"
    return (
        f"git pull; {shared.upstream} has its {'results' if collected else 'receipt'}"
    )


def _overview_step(
    repo: Path,
    config: Config,
    row: dict[str, str],
    reference: str,
    shared: SharedState,
    creation_times: dict[str, int],
) -> tuple[str, str] | None:
    """Return the lifecycle stage of a `list` row and the action it needs next.

    A finished experiment has nothing left to do and returns None.
    """
    experiment_id, status = row["id"], row["status"]
    folded = status.casefold()
    if _is_finished(config, folded):
        return None
    if folded == "requested":
        if experiment_id in shared.newer:
            return "pull", _pull_step(shared, experiment_id)
        place = _submission_place(repo, config, experiment_id)
        if place is None:
            return "submit", shlex.join(["expctl", "submit", reference])
        if experiment_id in shared.uncommitted:
            return "share", "Commit and push it; others cannot see this version yet"
        if experiment_id in shared.unpushed:
            return "share", "git push; others cannot see this version yet"
        note = f"Waiting to be submitted on {place}"
        if experiment_id in creation_times:
            created = dt.datetime.fromtimestamp(creation_times[experiment_id], dt.UTC)
            note += f", {_elapsed(created)} so far"
        return "waiting", note
    if folded == "collected":
        return "report", shlex.join(["expctl", "report", reference])
    if folded == "invalid":
        if _stored_request_state(repo, config, experiment_id)["status"] != "invalid":
            return "attention", shlex.join(["expctl", "validate", reference])
        receipt = result_dir(repo, config, experiment_id) / "receipt.json"
        return "attention", f"Inspect {receipt.relative_to(repo).as_posix()}"
    if folded in {"preparing", "submitting", "submission_unknown"}:
        return "attention", shlex.join(["expctl", "status", reference])
    if place := _job_elsewhere(repo, config, experiment_id):
        if experiment_id in shared.newer:
            return "pull", _pull_step(shared, experiment_id)
        # This host cannot tell whether the job has finished, so point to
        # where `status` can, and where `collect` will have to run.
        state = _stored_request_state(repo, config, experiment_id)
        if "problem" in state:
            return "elsewhere", (
                f"Job {state.get('job_id', 'unknown')} ended, but its results could "
                f"not be collected on {place}: {state['problem']}"
            )
        return "elsewhere", f"{_submission_note(state)}; check it on {place}"
    states = {_slurm_state_name(part) for part in status.split(",")}
    if None in states or folded in {"submitted", "cancel_requested"}:
        # No live state, typically because the scheduler did not answer.
        return "running", shlex.join(["expctl", "status", reference])
    if states <= TERMINAL_SLURM_STATES:
        return "collect", shlex.join(["expctl", "collect", reference])
    return "running", shlex.join(["expctl", "status", reference, "--watch"])


def _handoff_facts(
    repo: Path, config: Config, experiment_id: str, creation_times: dict[str, int]
) -> dict[str, str]:
    """What is on record about who has an experiment, since when, and how it ended.

    Unknown facts are left out.
    """
    path = result_dir(repo, config, experiment_id) / "receipt.json"
    if not path.is_file():
        if experiment_id not in creation_times:
            return {}
        created = dt.datetime.fromtimestamp(creation_times[experiment_id], dt.UTC)
        return {"requested_at": created.isoformat()}
    try:
        return _receipt_facts(_load_receipt(path))
    except ExpctlError:
        return {}


def _receipt_facts(receipt: dict[str, Any]) -> dict[str, str]:
    facts = {
        "job_id": receipt.get("job_id"),
        "submitted_by": receipt.get("submitted_by"),
        "submitted_at": receipt.get("submitted_at"),
        "host": receipt.get("hostname"),
        "collected_at": _lookup(receipt, ("collection", "collected_at")),
        "execution": _lookup(receipt, ("collection", "scheduler", "state")),
        "started_at": _lookup(receipt, ("collection", "scheduler", "started_at")),
        "finished_at": _lookup(receipt, ("collection", "scheduler", "finished_at")),
        "problem": _lookup(receipt, ("collection_error", "error")),
    }
    return {key: fact for key, fact in facts.items() if fact and isinstance(fact, str)}


def overview(repo: Path, config: Config) -> dict[str, Any]:
    """List every experiment that is not finished yet with its next action.

    States are refreshed exactly as `list` refreshes them. Rows are ordered by
    lifecycle stage, oldest ID first within a stage. `batch` has the command
    that takes care of all the jobs on a host that can run them.
    """
    rows = list_requests(repo, config, sort_order="oldest")
    references = _short_references([row["id"] for row in rows])
    shared, creation_times = _shared_state(repo, config), {}
    if any(row["status"] == "requested" for row in rows):
        creation_times = _request_creation_times(repo, config)
    experiments: list[dict[str, str]] = []
    for row in rows:
        step = _overview_step(
            repo, config, row, references[row["id"]], shared, creation_times
        )
        if step is not None:
            facts = (
                _receipt_facts(shared.newer[row["id"]])
                if step[0] == "pull"
                else _handoff_facts(repo, config, row["id"], creation_times)
            )
            experiments.append({**row, **facts, "stage": step[0], "next": step[1]})
    experiments.sort(key=lambda row: OVERVIEW_STAGES.index(row["stage"]))
    stages = Counter(row["stage"] for row in experiments)
    batch = (
        ["expctl run"]
        if stages["submit"] + stages["running"] + stages["collect"]
        else []
    )
    statuses = Counter(row["status"] for row in rows)
    return {
        "experiments": experiments,
        "batch": batch,
        "reviewed": statuses["reviewed"],
        "closed": statuses["closed"],
        # Collected experiments only count as finished without a report rule.
        "collected": 0 if config.report_required else statuses["collected"],
        "total": len(rows),
        "upstream": shared.upstream,
        "behind": shared.behind,
        "root": config.root,
        "push_results": config.push_results,
    }


def status_rows(
    repo: Path, config: Config, experiment_ids: list[str]
) -> dict[str, Any]:
    """The live state and next action of several requests.

    Rows carry what `list --long` shows plus the overview's `stage` and `next`
    (`done` and an empty string for a finished experiment). All SLURM jobs are
    refreshed with one scheduler query, so watching many stays cheap.
    """
    paths = [request_path(repo, config, item) for item in experiment_ids]
    for path in paths:
        if not path.is_file():
            raise ExpctlError(f"request not found: {path}")
    rows, warning = _list_request_batch(
        repo, config, paths, commit_cache={}, script_cache={}, details=True
    )
    references = _short_references(_existing_request_ids(repo, config))
    shared, creation_times = SharedState(), {}
    if any(row["status"] == "requested" for row in rows):
        shared = _shared_state(repo, config)
        creation_times = _request_creation_times(repo, config)
    for row in rows:
        for key, _ in LIST_LONG_COLUMNS:
            row.setdefault(key, "")
        step = _overview_step(
            repo, config, row, references[row["id"]], shared, creation_times
        )
        row["stage"], row["next"] = step or ("done", "")
    result: dict[str, Any] = {"experiments": rows}
    if warning:
        result["warning"] = warning
    return result


def _render_status_rows(result: dict[str, Any]) -> str:
    rows = result["experiments"]
    if not rows:
        return "No experiment requests."
    lines = [
        _render_table(
            ("EXPERIMENT ID", "STATUS", "JOB ID", "NEXT"),
            [(row["id"], row["status"], row["job_id"], row["next"]) for row in rows],
        )
    ]
    if result.get("warning"):
        lines.extend(["", f"Warning: {result['warning']}"])
    return "\n".join(lines)


def _render_overview(result: dict[str, Any]) -> str:
    experiments = result["experiments"]
    finished = {
        status: result[status]
        for status in ("reviewed", "closed", "collected")
        if result.get(status)
    }
    start = 'expctl new <name> --title "<title>"'
    if not experiments and finished:
        *others, last = finished
        states = f"{', '.join(others)} or {last}" if others else last
        lines = [
            f"Nothing to do: every experiment is {states}.",
            f"Start another with: {start}",
        ]
    elif not experiments:
        lines = ["No experiment requests yet.", f"Start one with: {start}"]
    else:
        lines = [
            "OPEN EXPERIMENTS",
            _render_table(
                OVERVIEW_HEADERS,
                [(row["id"], row["status"], row["next"]) for row in experiments],
            ),
            "",
        ]
        if result["batch"]:
            lines.append(
                f"Submit, wait, collect, and push, all at once: {result['batch'][0]}"
            )
        if finished:
            counts = ", ".join(f"{count} {name}" for name, count in finished.items())
            lines.append(
                f"{counts} experiment{'s' if sum(finished.values()) != 1 else ''} "
                f"not shown: expctl list --status {','.join(finished)}"
            )
    if behind := result.get("behind"):
        lines.append(
            f"{result['upstream']} has {behind} commit{'s' if behind != 1 else ''} "
            "that this checkout lacks: git pull"
        )
    lines.append("Every command, by workflow stage: expctl --help")
    return "\n".join(lines)


def _status_filter_argument(value: str) -> tuple[str, ...]:
    statuses = tuple(status.strip().casefold() for status in value.split(","))
    if not statuses or any(not status for status in statuses):
        raise argparse.ArgumentTypeError(
            "statuses must be a comma-separated list, for example running,failed"
        )
    return statuses


def _field_argument(value: str) -> tuple[str, str | None]:
    name, separator, text = value.partition("=")
    if not separator or not name.strip():
        raise argparse.ArgumentTypeError(
            f"{value!r} must look like NAME=VALUE, for example env.SEED=1"
        )
    return name.strip(), text


def _unset_argument(value: str) -> tuple[str, str | None]:
    return value.strip(), None


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def _nonnegative_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a non-negative integer") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be a non-negative integer")
    return parsed


def _positive_seconds(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive number") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive number")
    return parsed


def _select_list_rows(
    rows: list[dict[str, str]],
    *,
    statuses: set[str],
    sort_order: str,
    limit: int | None,
    creation_times: dict[str, int] | None = None,
) -> list[dict[str, str]]:
    selected = [
        row for row in rows if not statuses or row["status"].casefold() in statuses
    ]
    selected.sort(
        key=lambda row: _list_sort_key(row["id"], creation_times or {}),
        reverse=sort_order == "newest",
    )
    return selected[:limit] if limit is not None else selected


# How `expctl --help` groups the subcommands. A command missing here is listed
# under "Other" rather than hidden.
COMMAND_GROUPS = (
    ("Everyday, in order", ("new", "run", "report")),
    ("Run step by step", ("submit", "status", "logs", "cancel", "collect")),
    ("Inspect", ("list", "show", "validate")),
    ("Change, repeat, finish", ("set", "pin", "rerun", "close", "clean")),
    ("Set up", ("init", "doctor")),
)


def _command_listing(summaries: dict[str, str], width: int) -> str:
    """Render subcommand summaries grouped by workflow stage."""
    grouped = {name for _, names in COMMAND_GROUPS for name in names}
    groups = [
        *(
            (title, [name for name in names if name in summaries])
            for title, names in COMMAND_GROUPS
        ),
        ("Other", [name for name in summaries if name not in grouped]),
    ]
    column = max(map(len, summaries)) + 4
    blocks = []
    for title, names in groups:
        if names:
            lines = [f"{title}:"]
            lines.extend(
                textwrap.fill(
                    summaries[name],
                    width,
                    initial_indent=f"  {name:<{column - 2}}",
                    subsequent_indent=" " * column,
                )
                for name in names
            )
            blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _add_no_push(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--no-push",
        action="store_true",
        help="do not push the results, whatever git.push_results says",
    )


def _add_experiment_ids(
    command: argparse.ArgumentParser, purpose: str, *, nargs: str = "*"
) -> None:
    command.add_argument(
        "experiment_ids",
        metavar="ID",
        nargs=nargs,
        help=f"request to {purpose}; several IDs and quoted patterns such as "
        "'lr-*' are allowed",
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="expctl",
        usage="%(prog)s [-h] [--version] [COMMAND ...]",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description="Manage repository-backed asynchronous experiment handoffs.",
        epilog=(
            "An ID argument naming an existing request may be shortened to its "
            "short name or any part that matches one request; @ names the newest. "
            "run, validate, submit, status, collect, pin, and close take several "
            "IDs and quoted patterns such as 'lr-*'."
        ),
    )
    parser.add_argument("--version", action="version", version=f"expctl {__version__}")
    # The grouped listing in the description replaces argparse's flat one.
    subparsers = parser.add_subparsers(
        dest="command", metavar="COMMAND", help=argparse.SUPPRESS
    )

    subparsers.add_parser(
        "init", help=f"create {CONFIG_NAME} and the configured data skeleton"
    )

    doctor = subparsers.add_parser(
        "doctor", help="check repository and execution-backend dependencies"
    )
    doctor_mode = doctor.add_mutually_exclusive_group()
    doctor_mode.add_argument(
        "--cluster",
        action="store_true",
        help="require the SLURM checks (legacy alias for --backend slurm)",
    )
    doctor_mode.add_argument(
        "--backend",
        choices=("slurm", "local"),
        help="require dependencies for this execution backend",
    )
    doctor.add_argument(
        "--json", action="store_true", help="emit JSON even in an interactive terminal"
    )

    new = subparsers.add_parser(
        "new", help="create a request from the repository template"
    )
    new.add_argument(
        "experiment_id",
        metavar="ID",
        help="new request ID; a bare short name is prefixed with today's date",
    )
    new.add_argument("--title", metavar="TEXT", help="fill in the request title")
    new.add_argument(
        "--from",
        dest="source_id",
        metavar="ID",
        help="copy every setting from this request instead of the template",
    )
    new.add_argument(
        "--set",
        dest="fields",
        action="append",
        default=[],
        type=_field_argument,
        metavar="NAME=VALUE",
        help="change a setting, such as env.SEED=1 or metrics='loss accuracy'; "
        "may be repeated",
    )
    new.add_argument(
        "--unset",
        dest="fields",
        action="append",
        type=_unset_argument,
        metavar="NAME",
        help="leave out a setting, such as env.SEED; may be repeated",
    )
    new.add_argument(
        "--allow-dirty",
        action="store_true",
        help="create the request even when changes are not included in HEAD",
    )
    new.add_argument(
        "--json", action="store_true", help="emit JSON even in an interactive terminal"
    )

    listing = subparsers.add_parser(
        "list", help="list requests and their repository state"
    )
    list_formats = listing.add_mutually_exclusive_group()
    list_formats.add_argument(
        "--table",
        dest="list_format",
        action="store_const",
        const="table",
        help="force an aligned table even when output is redirected",
    )
    list_formats.add_argument(
        "--tsv",
        dest="list_format",
        action="store_const",
        const="tsv",
        help="force stable tab-separated output",
    )
    list_formats.add_argument(
        "--json",
        dest="list_format",
        action="store_const",
        const="json",
        help="emit a JSON array",
    )
    listing.set_defaults(list_format="auto")
    listing.add_argument(
        "--no-color", action="store_true", help="disable status colors in table output"
    )
    listing.add_argument(
        "-l",
        "--long",
        action="store_true",
        help="add backend, job ID, submission time, and execution host columns",
    )
    listing.add_argument(
        "--status",
        action="append",
        default=[],
        type=_status_filter_argument,
        metavar="STATUS[,STATUS...]",
        help="include only these stored or live statuses; may be repeated",
    )
    listing.add_argument(
        "--sort",
        choices=("newest", "oldest"),
        default="newest",
        help="sort by ID date, then by Git creation time (default: newest)",
    )
    list_count = listing.add_mutually_exclusive_group()
    list_count.add_argument(
        "--limit",
        type=_positive_int,
        metavar="N",
        help="override display.list_limit for this command",
    )
    list_count.add_argument(
        "--all",
        action="store_true",
        help="show all matching experiments, ignoring display.list_limit",
    )

    change = subparsers.add_parser(
        "set", help="change settings of a request that was not submitted yet"
    )
    change.add_argument("experiment_id", metavar="ID")
    change.add_argument(
        "fields",
        nargs="*",
        type=_field_argument,
        metavar="NAME=VALUE",
        help="a new value, such as env.SEED=1, title='...', or metrics='loss accuracy'",
    )
    change.add_argument(
        "--unset",
        action="append",
        default=[],
        type=_unset_argument,
        metavar="NAME",
        help="remove a setting, such as env.SEED; may be repeated",
    )
    change.add_argument(
        "--json", action="store_true", help="emit JSON even in an interactive terminal"
    )

    pin = subparsers.add_parser(
        "pin", help="move requests that were not submitted yet to the current HEAD"
    )
    _add_experiment_ids(pin, "pin", nargs="+")
    pin.add_argument(
        "--allow-dirty",
        action="store_true",
        help="pin even when changes outside the requests are not included in HEAD",
    )
    pin.add_argument(
        "--json", action="store_true", help="emit JSON even in an interactive terminal"
    )

    validate = subparsers.add_parser(
        "validate", help="validate one request, or every request"
    )
    _add_experiment_ids(validate, "validate")
    validate.add_argument(
        "--all",
        action="store_true",
        help="validate every request, oldest ID first; exit non-zero if any fails",
    )
    validate.add_argument(
        "--json", action="store_true", help="emit JSON even in an interactive terminal"
    )

    show = subparsers.add_parser(
        "show", help="describe one validated request (JSON when redirected)"
    )
    shown = show.add_mutually_exclusive_group(required=True)
    shown.add_argument("experiment_id", metavar="ID", nargs="?")
    shown.add_argument(
        "--template",
        action="store_true",
        help="print the template of new requests as JSON instead",
    )
    show.add_argument(
        "--no-validate",
        action="store_true",
        help="print the request as JSON even when it is not valid",
    )
    show.add_argument(
        "--json",
        action="store_true",
        help="print the request as JSON even in an interactive terminal",
    )

    run = subparsers.add_parser(
        "run",
        help="pull, submit the requests, wait, collect, and push the results",
        description=(
            "Do everything that running experiments for somebody takes: pull, show "
            "the requests and ask before submitting them, push the receipts, wait "
            "for the jobs, and collect and push each result as soon as its job has "
            "ended. The worktrees of successful jobs are removed after that. Start "
            "it again after an interruption and it continues."
        ),
    )
    _add_experiment_ids(run, "run (default: all that this host can run)")
    run.add_argument(
        "-y", "--yes", action="store_true", help="submit without asking first"
    )
    run.add_argument(
        "--backend",
        choices=("slurm", "local"),
        help="as in submit; --backend local runs [slurm] requests on this host",
    )
    run.add_argument(
        "--allow-login-node", action="store_true", help="as in submit, for local jobs"
    )
    run.add_argument(
        "--no-push",
        action="store_true",
        help="keep receipts and results in this checkout instead of pushing them",
    )
    run.add_argument(
        "--json", action="store_true", help="emit JSON even in an interactive terminal"
    )

    submit = subparsers.add_parser(
        "submit", help="start one request, or every request without a receipt"
    )
    _add_experiment_ids(submit, "submit")
    submit.add_argument(
        "--all",
        action="store_true",
        help="submit every request that has no receipt yet, oldest ID first",
    )
    submit.add_argument(
        "--backend",
        choices=("slurm", "local"),
        help=(
            "override the backend a [slurm] request runs on; --backend local "
            "runs its pinned script on this host instead of calling sbatch"
        ),
    )
    submit.add_argument(
        "--dry-run",
        action="store_true",
        help="validate and preview without creating a worktree or starting the job",
    )
    submit.add_argument(
        "--skip-node-check",
        action="store_true",
        help="skip the SLURM node-budget check; requires operator authorization",
    )
    submit.add_argument(
        "--allow-login-node",
        action="store_true",
        help=(
            "run a local job even though this host looks like a SLURM login "
            "node (sbatch on PATH, no slurmd)"
        ),
    )
    submit.add_argument(
        "--worktree-root",
        type=Path,
        help=(
            "parent directory for detached experiment worktrees "
            f"(default: ${WORKTREE_ROOT_ENV}, else worktree.root)"
        ),
    )
    submit.add_argument(
        "--json", action="store_true", help="emit JSON even in an interactive terminal"
    )
    _add_no_push(submit)

    status = subparsers.add_parser(
        "status", help="report queue and accounting state for a submitted request"
    )
    _add_experiment_ids(status, "report on", nargs="+")
    status.add_argument(
        "--watch",
        nargs="?",
        const=5.0,
        type=_positive_seconds,
        metavar="SECONDS",
        help="refresh until every job reaches a terminal state (default: every 5s)",
    )
    status.add_argument(
        "--json", action="store_true", help="emit JSON even in an interactive terminal"
    )

    cancel = subparsers.add_parser(
        "cancel", help="cancel a submitted SLURM or local job and record the request"
    )
    cancel.add_argument("experiment_id", metavar="ID")
    cancel.add_argument("--reason", metavar="TEXT", help="record why it was cancelled")
    cancel.add_argument(
        "--dry-run",
        action="store_true",
        help="show the cancellation command without signalling the job",
    )
    cancel.add_argument(
        "--json", action="store_true", help="emit JSON even in an interactive terminal"
    )
    _add_no_push(cancel)

    logs = subparsers.add_parser("logs", help="show or follow execution log files")
    logs.add_argument("experiment_id", metavar="ID")
    logs.add_argument(
        "--tail",
        type=_nonnegative_int,
        default=100,
        metavar="N",
        help="show the last N lines from each log (default: 100)",
    )
    logs.add_argument(
        "--follow",
        action="store_true",
        help="continue printing data appended to matching logs",
    )
    logs.add_argument(
        "--worktree-root",
        type=Path,
        help=(
            "require the submitted worktree to be in this directory "
            "(default: use the worktree recorded in the receipt)"
        ),
    )

    collect = subparsers.add_parser(
        "collect",
        help="copy logs and extract metrics for one request, or every finished one",
    )
    _add_experiment_ids(collect, "collect")
    collect.add_argument(
        "--all",
        action="store_true",
        help=(
            "collect every submitted request that is not collected yet, oldest ID "
            "first; jobs still queued or running are reported and skipped"
        ),
    )
    collect.add_argument(
        "--worktree-root",
        type=Path,
        help=(
            "require the submitted worktree to be in this directory "
            "(default: use the worktree recorded in the receipt)"
        ),
    )
    collect.add_argument(
        "--json", action="store_true", help="emit JSON even in an interactive terminal"
    )
    _add_no_push(collect)

    close = subparsers.add_parser(
        "close", help="mark experiments that will not go any further, with a reason"
    )
    _add_experiment_ids(close, "close", nargs="+")
    close_action = close.add_mutually_exclusive_group(required=True)
    close_action.add_argument(
        "--reason", metavar="TEXT", help="why it ends here, recorded in closed.json"
    )
    close_action.add_argument(
        "--undo", action="store_true", help="reopen closed experiments"
    )
    close.add_argument(
        "--json", action="store_true", help="emit JSON even in an interactive terminal"
    )

    clean = subparsers.add_parser(
        "clean", help="remove a verified worktree after results are collected"
    )
    clean.add_argument("experiment_id", metavar="ID")
    clean.add_argument(
        "--dry-run",
        action="store_true",
        help="verify and preview without removing the worktree",
    )
    clean.add_argument(
        "--worktree-root",
        type=Path,
        help=(
            "require the submitted worktree to be in this directory "
            "(default: use the worktree recorded in the receipt)"
        ),
    )
    clean.add_argument(
        "--json", action="store_true", help="emit JSON even in an interactive terminal"
    )

    report = subparsers.add_parser(
        "report",
        help="scaffold results/<id>/report.md from the request, receipt, and metrics",
    )
    report.add_argument("experiment_id", metavar="ID")
    report.add_argument(
        "--conclusion",
        metavar="TEXT",
        help="write this conclusion instead of sections to fill in",
    )
    report.add_argument(
        "--json", action="store_true", help="emit JSON even in an interactive terminal"
    )

    rerun = subparsers.add_parser(
        "rerun",
        help="copy a submitted request to a new ID so it can be submitted again",
    )
    rerun.add_argument("experiment_id", metavar="ID")
    rerun.add_argument(
        "--as",
        dest="new_id",
        metavar="NEW_ID",
        help=(
            "ID for the copy, or a short name to prefix with today's date "
            "(default: <id>-r2, then -r3, ...)"
        ),
    )
    rerun.add_argument(
        "--reason",
        metavar="TEXT",
        help='recorded in the copy as rerun_reason, e.g. "preempted"',
    )
    rerun.add_argument(
        "--json", action="store_true", help="emit JSON even in an interactive terminal"
    )

    width = max(40, min(79, shutil.get_terminal_size().columns - 2))
    summaries = {action.dest: action.help for action in subparsers._choices_actions}
    for name, summary in summaries.items():
        command = subparsers.choices[name]
        if command.description is None:
            command.description = f"{summary[0].upper()}{summary[1:]}."
    parser.description = "\n\n".join(
        [
            textwrap.fill(
                f"{parser.description} Run expctl with no command to see what "
                "each open experiment needs next.",
                width,
            ),
            _command_listing(summaries, width),
        ]
    )
    parser.epilog = "\n\n".join(
        textwrap.fill(text, width)
        for text in (
            'Run "expctl COMMAND --help" for the options of one command.',
            parser.epilog,
        )
    )
    return parser


def _watch_status_command(
    repo: Path,
    config: Config,
    experiment_id: str,
    *,
    interval: float,
    force_json: bool,
) -> int:
    human = sys.stdout.isatty() and not force_json
    first = True
    while True:
        result = status_request(repo, config, experiment_id)
        if human:
            if not first and os.environ.get("TERM") != "dumb":
                sys.stdout.write("\x1b[2J\x1b[H")
            result_path = str(
                result_dir(repo, config, experiment_id).relative_to(repo)
            ).replace("\\", "/")
            print(_stdout_safe(_render_status_result(result, result_path=result_path)))
        else:
            print(json.dumps(result, ensure_ascii=True, sort_keys=True), flush=True)
        if _status_is_terminal(result):
            return 0
        first = False
        time.sleep(interval)


def _watch_status_rows(
    repo: Path,
    config: Config,
    experiment_ids: list[str],
    *,
    interval: float,
    force_json: bool,
) -> int:
    human = sys.stdout.isatty() and not force_json
    first = True
    while True:
        result = status_rows(repo, config, experiment_ids)
        if human:
            if not first and os.environ.get("TERM") != "dumb":
                sys.stdout.write("\x1b[2J\x1b[H")
            print(_stdout_safe(_render_status_rows(result)))
        else:
            print(json.dumps(result, ensure_ascii=True, sort_keys=True), flush=True)
        if not any(row["stage"] == "running" for row in result["experiments"]):
            return 0
        first = False
        time.sleep(interval)


def _choose_requests(waiting: list[str]) -> list[str]:
    """Ask which requests to submit: all, none, or some by their numbers."""
    many = len(waiting) > 1
    question = (
        f"Submit all {len(waiting)} experiments? [y/N, or numbers to pick some] "
        if many
        else "Submit 1 experiment? [y/N] "
    )
    print(f"\n{question}", end="", file=sys.stderr, flush=True)
    answer = sys.stdin.readline().strip().casefold()
    if answer in {"y", "yes"}:
        return waiting
    numbers = answer.replace(",", " ").split() if many else []
    known = {str(number): name for number, name in enumerate(waiting, 1)}
    if numbers and known.keys() >= set(numbers):
        return [name for number, name in known.items() if number in numbers]
    print(
        "Nothing was submitted."
        + (
            f" Answer y for all, or numbers from 1 to {len(waiting)}."
            if many and answer not in {"", "n", "no"}
            else ""
        ),
        file=sys.stderr,
    )
    return []


def _run_command(repo: Path, args: argparse.Namespace) -> int:
    if fcntl is None:
        raise ExpctlError(
            "expctl run works on the Linux host that runs the jobs, not on this one"
        )
    keep = "Or keep the results in this checkout with --no-push"
    upstream = None
    try:
        upstream = _upstream(repo)
    except ExpctlError as exc:
        if not args.no_push:
            raise ExpctlError(f"{exc}\n{keep}") from exc
    if upstream is not None:
        # First of all, because it brings the requests and the receipts of others.
        _update_checkout(repo, upstream)
        if not args.no_push:
            try:
                _check_push(repo, upstream)
            except ExpctlError as exc:
                raise ExpctlError(f"{exc}\n{keep}") from exc
    config = load_config(repo)
    plan = plan_run(
        repo,
        config,
        args.experiment_ids,
        backend=args.backend,
        allow_login_node=args.allow_login_node,
    )
    target = upstream.name if upstream is not None and not args.no_push else None
    for note in plan["notes"]:
        print(f"expctl: {note}", file=sys.stderr)
    print(_stdout_safe(_render_run_plan(plan, target=target)), file=sys.stderr)
    waiting = [item["experiment_id"] for item in plan["submit"]]
    following = [item["experiment_id"] for item in plan["follow"]]
    if waiting and not args.yes:
        if not sys.stdin.isatty():
            raise ExpctlError("nothing was submitted; confirm with expctl run --yes")
        waiting = _choose_requests(waiting)
        if not waiting:
            return 1
        if upstream is not None:
            # Somebody else may have submitted one while the question was open.
            _update_checkout(repo, upstream)
    if waiting or following:
        print(file=sys.stderr)
        result = ExperimentRun(
            repo,
            config,
            waiting=waiting,
            following=following,
            push=target is not None,
            backend=args.backend,
            allow_login_node=args.allow_login_node,
        ).finish()
        result["failed"] = [*plan["refused"], *result["failed"]]
        _print_command_result(
            result,
            "\n" + _render_run_result(result, target=target),
            force_json=args.json,
        )
        if target is not None and not result["pushed"]:
            return 2
        return 2 if result["failed"] else 0
    return 2 if plan["refused"] else 0


def _finish_batch(args: argparse.Namespace, result: dict[str, Any], what: str) -> int:
    """Report the failures of a command that handled several requests."""
    if not result["failed"]:
        return 0
    if not args.several:  # one named request: its error is the outcome
        raise ExpctlError(result["failed"][0]["error"])
    print(
        f"error: {len(result['failed'])} of {len(result['requested'])} {what}",
        file=sys.stderr,
    )
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        repo = find_repo_root()
        if args.command == "init":
            created = init_repo(repo)
            for entry in created:
                print(f"created {entry}")
            if created:
                print(f"Edit {CONFIG_NAME} to set your execution policy.")
            else:
                print("Nothing to do; expctl files already exist.")
            return 0
        if args.command == "doctor":
            result = doctor_repo(repo)
            required_backend = "slurm" if args.cluster else args.backend
            _print_command_result(
                result,
                _render_doctor_result(result, required_backend=required_backend),
                force_json=args.json,
            )
            ready = result["repository_ready"]
            if required_backend == "slurm":
                ready = bool(result.get("slurm_ready", result["cluster_ready"]))
            elif required_backend == "local":
                ready = bool(result.get("local_ready", result["cluster_ready"]))
            return 0 if ready else 1
        if args.command == "run":
            try:
                return _run_command(repo, args)
            except KeyboardInterrupt:
                print(
                    "\nStopped. Submitted jobs go on; expctl run continues from here.",
                    file=sys.stderr,
                )
                return 130
        config = load_config(repo)
        if args.command is None:
            result = overview(repo, config)
            _print_command_result(result, _render_overview(result), force_json=False)
            return 0
        references = getattr(args, "experiment_ids", None)
        if references is not None:
            if "all" in args and args.all == bool(references):
                raise ExpctlError(
                    f"{args.command} needs exactly one of experiment IDs or --all"
                )
            selecting = args.command
            if selecting == "close" and args.undo:
                selecting = "reopen"
            args.experiment_ids, notes = select_experiment_ids(
                repo, config, references, command=selecting
            )
            for note in notes:
                print(f"expctl: {note}", file=sys.stderr)
            # One plain reference keeps the single-request output; anything
            # else gets the batch output, however many requests it selects.
            args.several = len(references) > 1 or any(map(_is_pattern, references))
            args.experiment_id = (
                args.experiment_ids[0] if references and not args.several else None
            )
        id_argument = "source_id" if args.command == "new" else "experiment_id"
        reference = getattr(args, id_argument, None)
        if references is None and reference is not None:
            resolved = resolve_experiment_id(repo, config, reference)
            setattr(args, id_argument, resolved)
            if resolved != reference:
                print(f"expctl: {reference} -> {resolved}", file=sys.stderr)
        if args.command == "new":
            result = new_request(
                repo,
                config,
                args.experiment_id,
                allow_dirty=args.allow_dirty,
                title=args.title,
                source_id=args.source_id,
                fields=args.fields,
            )
            _print_command_result(
                result, _render_new_result(result), force_json=args.json
            )
        elif args.command == "list":
            statuses = {status for group in args.status for status in group}
            effective_limit = (
                None
                if args.all
                else args.limit
                if args.limit is not None
                else config.list_limit
            )
            rows = list_requests(
                repo,
                config,
                statuses=statuses,
                sort_order=args.sort,
                limit=effective_limit,
                details=args.long,
            )
            output_format = args.list_format
            if output_format == "auto":
                output_format = "table" if sys.stdout.isatty() else "tsv"
            if output_format == "json":
                output = json.dumps(rows, indent=2, ensure_ascii=True, sort_keys=True)
            elif output_format == "table":
                render = _render_long_list_table if args.long else _render_list_table
                output = render(
                    rows,
                    terminal_width=shutil.get_terminal_size(fallback=(120, 24)).columns,
                    color=_list_color_enabled() and not args.no_color,
                )
            else:
                output = _render_list_tsv(rows, details=args.long)
            if output:
                print(_stdout_safe(output))
        elif args.command == "set":
            if not (fields := [*args.unset, *args.fields]):
                raise ExpctlError(
                    "nothing to change; give NAME=VALUE or --unset NAME, for "
                    f"example: expctl set {args.experiment_id} env.SEED=1"
                )
            result = set_fields(repo, config, args.experiment_id, fields)
            _print_command_result(
                result, _render_set_result(result), force_json=args.json
            )
        elif args.command == "pin":
            result = pin_requests(
                repo, config, args.experiment_ids, allow_dirty=args.allow_dirty
            )
            if result["pinned"] or args.several:
                _print_command_result(
                    result,
                    _render_pin_result(result, selection=references),
                    force_json=args.json,
                )
            return _finish_batch(args, result, "requests could not be pinned")
        elif args.command == "close":
            if args.undo:
                result = reopen_requests(repo, config, args.experiment_ids)
                human_output = _render_reopen_result(result)
                done, what = result["reopened"], "experiments could not be reopened"
            else:
                result = close_requests(
                    repo, config, args.experiment_ids, reason=args.reason
                )
                human_output = _render_close_result(result, selection=references)
                done, what = result["closed"], "experiments could not be closed"
            if done or args.several:
                _print_command_result(result, human_output, force_json=args.json)
            return _finish_batch(args, result, what)
        elif args.command == "validate":
            if args.all or args.several:
                batch = validate_requests(
                    repo, config, None if args.all else args.experiment_ids
                )
                _print_command_result(
                    batch, _render_validate_batch_result(batch), force_json=args.json
                )
                if batch["invalid"]:
                    print(
                        f"error: {len(batch['invalid'])} of {len(batch['checked'])} "
                        "requests are invalid",
                        file=sys.stderr,
                    )
                    return 2
                return 0
            request, _ = load_request(repo, config, args.experiment_id, check_git=False)
            verified_nodes = _validate_request_git(repo, config, request)
            if args.json:
                print(
                    json.dumps(
                        {
                            "experiment_id": args.experiment_id,
                            "backend": _execution_table(request)[0],
                            "verified_max_concurrent_nodes": verified_nodes,
                        },
                        indent=2,
                        sort_keys=True,
                    )
                )
            elif sys.stdout.isatty():
                print(
                    _stdout_safe(
                        _render_validate_summary(
                            args.experiment_id, request, verified_nodes=verified_nodes
                        )
                    )
                )
            else:
                print(f"valid: {args.experiment_id}")
        elif args.command == "show" and args.template:
            _, template = _read_toml(_template_path(repo, config))
            print(json.dumps(template, indent=2, ensure_ascii=True))
        elif args.command == "show" and args.no_validate:
            _, request = _read_toml(request_path(repo, config, args.experiment_id))
            print(json.dumps(request, indent=2, ensure_ascii=True))
        elif args.command == "show":
            request, _ = load_request(repo, config, args.experiment_id)
            if sys.stdout.isatty() and not args.json:
                state = _stored_request_state(repo, config, args.experiment_id)
                print(
                    _stdout_safe(
                        _render_show_result(args.experiment_id, request, state)
                    )
                )
            else:
                print(json.dumps(request, indent=2, sort_keys=True))
        elif args.command == "submit":
            with _pushing_results(repo, config, args):
                if args.all or args.several:
                    batch = submit_requested(
                        repo,
                        config,
                        dry_run=args.dry_run,
                        skip_node_check=args.skip_node_check,
                        worktree_root=args.worktree_root,
                        backend=args.backend,
                        allow_login_node=args.allow_login_node,
                        experiment_ids=None if args.all else args.experiment_ids,
                    )
                    _print_command_result(
                        batch,
                        _render_submit_batch_result(
                            batch,
                            dry_run=args.dry_run,
                            worktree_root=args.worktree_root,
                            skip_node_check=args.skip_node_check,
                            backend=args.backend,
                            allow_login_node=args.allow_login_node,
                            selection=references,
                        ),
                        force_json=args.json,
                    )
                    if batch["failed"]:
                        print(
                            f"error: {len(batch['failed'])} of {len(batch['requested'])} "
                            "requested experiments failed",
                            file=sys.stderr,
                        )
                        return 2
                    return 0
                result = submit_request(
                    repo,
                    config,
                    args.experiment_id,
                    dry_run=args.dry_run,
                    skip_node_check=args.skip_node_check,
                    worktree_root=args.worktree_root,
                    backend=args.backend,
                    allow_login_node=args.allow_login_node,
                )
                _print_command_result(
                    result,
                    _render_submit_result(
                        result,
                        dry_run=args.dry_run,
                        worktree_root=args.worktree_root,
                        skip_node_check=args.skip_node_check,
                        backend=args.backend,
                        allow_login_node=args.allow_login_node,
                    ),
                    force_json=args.json,
                )
        elif args.command == "status":
            if args.several and args.watch is None:
                result = status_rows(repo, config, args.experiment_ids)
                _print_command_result(
                    result, _render_status_rows(result), force_json=args.json
                )
                return 0
            if args.watch is not None:
                try:
                    if args.several:
                        return _watch_status_rows(
                            repo,
                            config,
                            args.experiment_ids,
                            interval=args.watch,
                            force_json=args.json,
                        )
                    return _watch_status_command(
                        repo,
                        config,
                        args.experiment_id,
                        interval=args.watch,
                        force_json=args.json,
                    )
                except KeyboardInterrupt:
                    print("\nStatus watch stopped.", file=sys.stderr)
                    return 130
            result = status_request(repo, config, args.experiment_id)
            result_path = str(
                result_dir(repo, config, args.experiment_id).relative_to(repo)
            ).replace("\\", "/")
            _print_command_result(
                result,
                _render_status_result(result, result_path=result_path),
                force_json=args.json,
            )
        elif args.command == "cancel":
            with _pushing_results(repo, config, args):
                result = cancel_request(
                    repo,
                    config,
                    args.experiment_id,
                    reason=args.reason,
                    dry_run=args.dry_run,
                )
                _print_command_result(
                    result,
                    _render_cancel_result(result),
                    force_json=args.json,
                )
        elif args.command == "logs":
            if args.follow:
                try:
                    _follow_logs(
                        repo,
                        config,
                        args.experiment_id,
                        tail=args.tail,
                        worktree_root=args.worktree_root,
                    )
                except KeyboardInterrupt:
                    print("\nLog follow stopped.", file=sys.stderr)
                    return 130
            else:
                result = logs_request(
                    repo,
                    config,
                    args.experiment_id,
                    tail=args.tail,
                    worktree_root=args.worktree_root,
                )
                sys.stdout.write(_stdout_safe(_render_logs(result)))
        elif args.command == "collect":
            with _pushing_results(repo, config, args):
                if args.all or args.several:
                    batch = collect_submitted(
                        repo,
                        config,
                        worktree_root=args.worktree_root,
                        experiment_ids=None if args.all else args.experiment_ids,
                    )
                    _print_command_result(
                        batch,
                        _render_collect_batch_result(
                            batch,
                            worktree_root=args.worktree_root,
                            selection=references,
                        ),
                        force_json=args.json,
                    )
                    if batch["failed"]:
                        print(
                            f"error: {len(batch['failed'])} of "
                            f"{len(batch['uncollected'])} submitted experiments failed",
                            file=sys.stderr,
                        )
                        return 2
                    return 0
                result = collect_request(
                    repo,
                    config,
                    args.experiment_id,
                    worktree_root=args.worktree_root,
                )
                _print_command_result(
                    result,
                    _render_collect_result(
                        result,
                        experiment_id=args.experiment_id,
                    ),
                    force_json=args.json,
                )
        elif args.command == "clean":
            result = clean_request(
                repo,
                config,
                args.experiment_id,
                dry_run=args.dry_run,
                worktree_root=args.worktree_root,
            )
            _print_command_result(
                result,
                _render_clean_result(result),
                force_json=args.json,
            )
        elif args.command == "report":
            result = report_request(
                repo, config, args.experiment_id, conclusion=args.conclusion
            )
            _print_command_result(
                result, _render_report_result(result), force_json=args.json
            )
        elif args.command == "rerun":
            result = rerun_request(
                repo,
                config,
                args.experiment_id,
                new_id=args.new_id,
                reason=args.reason,
            )
            human = _print_command_result(
                result, _render_rerun_result(result), force_json=args.json
            )
            if not human:
                print(
                    f"next: git add {result['path']} && git commit, "
                    f"then expctl submit {result['experiment_id']}",
                    file=sys.stderr,
                )
        return 0
    except ExpctlError as exc:
        if args.command is None:
            # Outside an initialized repository there is no overview to show,
            # so show what expctl offers instead.
            parser.print_help()
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
