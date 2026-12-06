"""Pure lumora.sdk Git operations using argv-only SubprocessRunner (zero core Git coupling)."""

from collections.abc import Mapping
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from lumora.sdk import (
    Contract,
    Effects,
    Mediation,
    OperationContext,
    Plugin,
    ReconcileOutcome,
    ReconcileResult,
    SubprocessRunner,
    contract,
    operation_type,
)


class GitRepoInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repo_path: str = Field(default=".", min_length=1)


class GitStatusOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    branch: str
    head_sha: str
    clean: bool
    changed_files: tuple[str, ...] = ()


@contract("git.status@1", family="git", title="Git Status")
class GitStatusContract(Contract[GitRepoInput, GitStatusOutput]):
    """Read-only Git repository status contract."""


class GitDiffInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repo_path: str = Field(default=".", min_length=1)
    base_ref: str = Field(default="HEAD", min_length=1)


class GitDiffOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    diff: str
    head_sha: str


@contract("git.diff@1", family="git", title="Git Diff")
class GitDiffContract(Contract[GitDiffInput, GitDiffOutput]):
    """Read-only Git diff contract."""


class GitCommitInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repo_path: str = Field(default=".", min_length=1)
    message: str = Field(min_length=1)
    intent_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9._:-]+$")
    paths: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _reject_flag_paths(self) -> GitCommitInput:
        for path in self.paths:
            if not path.strip() or path.startswith("-"):
                raise ValueError(f"Invalid Git path {path!r}")
        return self


class GitCommitOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    commit_sha: str
    branch: str
    intent_id: str


@contract("git.commit@1", family="git", title="Git Commit")
class GitCommitContract(Contract[GitCommitInput, GitCommitOutput]):
    """Immutable Git commit contract with stable intent_id for reconciliation."""


class GitConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    author_name: str = Field(default="Lumora Bot", min_length=1)
    author_email: str = Field(default="lumora@local.invalid", min_length=1)
    timeout_seconds: float = Field(default=30.0, gt=0, le=300.0)


async def _run_git(
    subprocess: SubprocessRunner,
    args: tuple[str, ...],
    *,
    cwd: str,
    timeout: float,
    env: Mapping[str, str] | None = None,
) -> str:
    res = await subprocess.run(("git", *args), cwd=cwd, env=env, timeout_seconds=timeout)
    if res.timed_out:
        raise TimeoutError(f"git {' '.join(args[:2])} timed out")
    if res.exit_code != 0:
        raise RuntimeError(
            f"git {' '.join(args[:2])} failed (exit={res.exit_code}): {res.stderr.strip()}"
        )
    return res.stdout


async def _find_commit_by_exact_intent(
    subprocess: SubprocessRunner,
    *,
    repo_path: str,
    intent_id: str,
    timeout: float,
    max_commits: int = 20,
) -> str | None:
    log_out = await _run_git(
        subprocess,
        (
            "log",
            f"-n{max_commits}",
            "--format=%H%x1f%(trailers:key=Lumora-Intent,valueonly=true)%x1e",
        ),
        cwd=repo_path,
        timeout=timeout,
    )
    for record in log_out.split("\x1e"):
        if "\x1f" not in record:
            continue
        sha, trailers = record.split("\x1f", 1)
        if any(val.strip() == intent_id for val in trailers.splitlines()):
            return sha.strip()
    return None


@operation_type(
    "git.status@1",
    implements=GitStatusContract,
    config=GitConfig,
    effects=Effects.PURE,
    mediation=Mediation.FULL,
    host_ports=(SubprocessRunner,),
    tags=("git", "read"),
    title="Git Status",
)
class GitStatusOperation:
    """Inspect current Git branch, HEAD SHA, and dirty paths (Effects.PURE)."""

    @staticmethod
    async def execute(
        input_data: GitRepoInput,
        cfg: GitConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        subprocess: SubprocessRunner,
    ) -> GitStatusOutput:
        ctx.cancel.check_cancelled()
        branch = (
            await _run_git(
                subprocess,
                ("rev-parse", "--abbrev-ref", "HEAD"),
                cwd=input_data.repo_path,
                timeout=cfg.timeout_seconds,
            )
        ).strip()
        head_sha = (
            await _run_git(
                subprocess,
                ("rev-parse", "HEAD"),
                cwd=input_data.repo_path,
                timeout=cfg.timeout_seconds,
            )
        ).strip()
        porcelain = await _run_git(
            subprocess,
            ("status", "--porcelain"),
            cwd=input_data.repo_path,
            timeout=cfg.timeout_seconds,
        )
        changed = tuple(line[3:] for line in porcelain.splitlines() if len(line) > 3)
        return GitStatusOutput(
            branch=branch,
            head_sha=head_sha,
            clean=len(changed) == 0,
            changed_files=changed,
        )


@operation_type(
    "git.diff@1",
    implements=GitDiffContract,
    config=GitConfig,
    effects=Effects.PURE,
    mediation=Mediation.FULL,
    host_ports=(SubprocessRunner,),
    tags=("git", "read"),
    title="Git Diff",
)
class GitDiffOperation:
    """Capture unified diff against a base ref (Effects.PURE)."""

    @staticmethod
    async def execute(
        input_data: GitDiffInput,
        cfg: GitConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        subprocess: SubprocessRunner,
    ) -> GitDiffOutput:
        ctx.cancel.check_cancelled()
        if input_data.base_ref.startswith("-"):
            raise ValueError("base_ref cannot start with '-'")
        head_sha = (
            await _run_git(
                subprocess,
                ("rev-parse", "HEAD"),
                cwd=input_data.repo_path,
                timeout=cfg.timeout_seconds,
            )
        ).strip()
        diff = await _run_git(
            subprocess,
            ("diff", input_data.base_ref, "--"),
            cwd=input_data.repo_path,
            timeout=cfg.timeout_seconds,
        )
        return GitDiffOutput(diff=diff, head_sha=head_sha)


@operation_type(
    "git.commit@1",
    implements=GitCommitContract,
    config=GitConfig,
    effects=Effects.RECONCILABLE,
    mediation=Mediation.FULL,
    host_ports=(SubprocessRunner,),
    tags=("git", "write"),
    title="Git Commit",
)
class GitCommitOperation:
    """Create a Git commit tagged with a Lumora-Intent trailer and reconcile by exact trailer."""

    @staticmethod
    async def execute(
        input_data: GitCommitInput,
        cfg: GitConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        subprocess: SubprocessRunner,
    ) -> GitCommitOutput:
        ctx.cancel.check_cancelled()
        full_msg = f"{input_data.message.rstrip()}\n\nLumora-Intent: {input_data.intent_id}\n"
        git_env = {
            "GIT_AUTHOR_NAME": cfg.author_name,
            "GIT_AUTHOR_EMAIL": cfg.author_email,
            "GIT_COMMITTER_NAME": cfg.author_name,
            "GIT_COMMITTER_EMAIL": cfg.author_email,
        }
        if input_data.paths:
            await _run_git(
                subprocess,
                ("add", "--", *input_data.paths),
                cwd=input_data.repo_path,
                timeout=cfg.timeout_seconds,
            )
            commit_args = ("commit", "--only", "-m", full_msg, "--", *input_data.paths)
        else:
            await _run_git(
                subprocess,
                ("add", "-A"),
                cwd=input_data.repo_path,
                timeout=cfg.timeout_seconds,
            )
            commit_args = ("commit", "-m", full_msg)
        await _run_git(
            subprocess,
            commit_args,
            cwd=input_data.repo_path,
            timeout=cfg.timeout_seconds,
            env=git_env,
        )
        commit_sha = await _find_commit_by_exact_intent(
            subprocess,
            repo_path=input_data.repo_path,
            intent_id=input_data.intent_id,
            timeout=cfg.timeout_seconds,
        )
        if commit_sha is None:
            raise RuntimeError("Created Git commit could not be verified by Lumora-Intent trailer")
        branch = (
            await _run_git(
                subprocess,
                ("rev-parse", "--abbrev-ref", "HEAD"),
                cwd=input_data.repo_path,
                timeout=cfg.timeout_seconds,
            )
        ).strip()
        return GitCommitOutput(commit_sha=commit_sha, branch=branch, intent_id=input_data.intent_id)

    @staticmethod
    async def reconcile(
        input_data: GitCommitInput,
        cfg: GitConfig,
        deps: Mapping[str, Any],
        ctx: OperationContext,
        *,
        subprocess: SubprocessRunner,
    ) -> ReconcileResult:
        """Verify exact Lumora-Intent trailer line; return STILL_UNKNOWN if unconfirmed."""
        sha = await _find_commit_by_exact_intent(
            subprocess,
            repo_path=input_data.repo_path,
            intent_id=input_data.intent_id,
            timeout=cfg.timeout_seconds,
        )
        if sha is None:
            return ReconcileResult(
                outcome=ReconcileOutcome.STILL_UNKNOWN,
                message="No commit matched exact Lumora-Intent trailer",
            )
        branch = (
            await _run_git(
                subprocess,
                ("rev-parse", "--abbrev-ref", "HEAD"),
                cwd=input_data.repo_path,
                timeout=cfg.timeout_seconds,
            )
        ).strip()
        out = GitCommitOutput(commit_sha=sha, branch=branch, intent_id=input_data.intent_id)
        return ReconcileResult(
            outcome=ReconcileOutcome.SUCCEEDED,
            output=out.model_dump(mode="json"),
            message="Matched existing commit by exact Lumora-Intent trailer",
        )


PLUGIN = Plugin(
    key="git",
    version="1.0.0",
    contracts=(GitStatusContract, GitDiffContract, GitCommitContract),
    operations=(GitStatusOperation, GitDiffOperation, GitCommitOperation),
)
