"""Deterministic, strictly confined Git and filesystem rollback for touched files."""

import asyncio
import logging
from collections.abc import Sequence
from pathlib import Path, PureWindowsPath
from typing import Protocol

from gradle_healer.core.state import (
    FileRollbackOutcome,
    RollbackBackend,
    RollbackResult,
    TouchedFile,
)
from gradle_healer.tools.gradle_runner import RunOutcome, run_process

logger = logging.getLogger(__name__)

DEFAULT_GIT_TIMEOUT_SECONDS = 30.0
_DETAIL_MAX_CHARS = 300
_MAX_ROLLBACK_FILES = 20
_ELLIPSIS = "…"


class ProcessRunner(Protocol):
    """Callable protocol matching ``run_process`` for executing git commands."""

    async def __call__(
        self,
        args: Sequence[str],
        *,
        cwd: Path,
        timeout_seconds: float,
    ) -> RunOutcome: ...


def _truncate(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max_chars - len(_ELLIPSIS)] + _ELLIPSIS


def _sanitize_detail(text: str, project_root: Path) -> str:
    cleaned = text.replace(str(project_root), "<project_root>")
    cleaned = cleaned.replace(project_root.as_posix(), "<project_root>").strip()
    cleaned = " ".join(cleaned.splitlines())
    return _truncate(cleaned, _DETAIL_MAX_CHARS)


def _format_failure(action: str, outcome: RunOutcome, project_root: Path) -> str:
    if outcome.launch_error:
        reason = outcome.launch_error
    elif outcome.timed_out:
        reason = "timed out"
    elif outcome.stderr.strip():
        reason = outcome.stderr.strip()
    elif outcome.stdout.strip():
        reason = outcome.stdout.strip()
    else:
        reason = f"exit code {outcome.exit_code}"
    return _sanitize_detail(f"{action}: {reason}", project_root)


def _deduplicate_touched(touched_files: Sequence[TouchedFile]) -> list[TouchedFile]:
    seen: set[str] = set()
    unique: list[TouchedFile] = []
    for item in touched_files:
        if item.path in seen:
            continue
        seen.add(item.path)
        unique.append(item)
    if len(unique) > _MAX_ROLLBACK_FILES:
        logger.warning(
            "Truncating touched_files from %d to %d items for rollback",
            len(unique),
            _MAX_ROLLBACK_FILES,
        )
        return unique[:_MAX_ROLLBACK_FILES]
    return unique


def _inspect_path(project_root: Path, rel_path: str) -> str | None:
    """Return an error detail if ``rel_path`` escapes ``project_root`` or is a symlink."""
    if PureWindowsPath(rel_path).drive:
        return "Path must not include a drive prefix"
    current = project_root
    for part in Path(rel_path).parent.parts:
        current = current / part
        if (current.exists() or current.is_symlink()) and (
            not current.resolve().is_relative_to(project_root) or not current.is_dir()
        ):
            return "Ancestor escapes project root or is not a directory"
    dest = project_root / rel_path
    if dest.is_symlink():
        return "Refusing to operate on symbolic link"
    return None


def _prune_empty_dirs(dest: Path, project_root: Path, stop_dir: str | None) -> None:
    if stop_dir is None or PureWindowsPath(stop_dir).drive:
        return
    stop_candidate = project_root / stop_dir
    if stop_candidate.is_symlink():
        return
    stop_path = stop_candidate.resolve()
    if not stop_path.is_relative_to(project_root) or not stop_path.is_dir():
        return

    current = dest.parent
    while current != stop_path:
        if current.is_symlink():
            break
        resolved = current.resolve()
        if resolved == stop_path or not resolved.is_relative_to(stop_path):
            break
        try:
            current.rmdir()
        except OSError:
            break
        current = current.parent


def _unlink_confined(dest: Path, project_root: Path, stop_dir: str | None) -> str | None:
    if dest.is_symlink():
        return "Refusing to operate on symbolic link"
    if not dest.parent.resolve().is_relative_to(project_root):
        return "Ancestor escapes project root or is not a directory"
    try:
        dest.unlink(missing_ok=True)
    except OSError as exc:
        return _sanitize_detail(f"filesystem unlink failed: {exc}", project_root)
    _prune_empty_dirs(dest, project_root, stop_dir)
    return None


async def _rollback_created_filesystem(
    item: TouchedFile,
    dest: Path,
    project_root: Path,
    stop_dir: str | None,
) -> FileRollbackOutcome:
    error_detail = await asyncio.to_thread(_unlink_confined, dest, project_root, stop_dir)
    if error_detail is not None:
        return FileRollbackOutcome(
            path=item.path,
            backend=RollbackBackend.NONE,
            restored=False,
            detail=error_detail,
        )
    return FileRollbackOutcome(
        path=item.path,
        backend=RollbackBackend.FILESYSTEM,
        restored=True,
    )


async def _rollback_single_in_git(
    item: TouchedFile,
    project_root: Path,
    stop_dir: str | None,
    timeout_seconds: float,
    runner: ProcessRunner,
) -> FileRollbackOutcome:
    dest = project_root / item.path
    ls_out = await runner(
        ("git", "ls-files", "--error-unmatch", "--", item.path),
        cwd=project_root,
        timeout_seconds=timeout_seconds,
    )
    if ls_out.exit_code == 0:
        co_out = await runner(
            ("git", "checkout", "--", item.path),
            cwd=project_root,
            timeout_seconds=timeout_seconds,
        )
        if co_out.exit_code == 0:
            return FileRollbackOutcome(
                path=item.path,
                backend=RollbackBackend.GIT,
                restored=True,
            )
        return FileRollbackOutcome(
            path=item.path,
            backend=RollbackBackend.GIT,
            restored=False,
            detail=_format_failure("git checkout failed", co_out, project_root),
        )

    if not item.created:
        return FileRollbackOutcome(
            path=item.path,
            backend=RollbackBackend.NONE,
            restored=False,
            detail="Cannot restore pre-existing untracked file",
        )

    exists_before = await asyncio.to_thread(dest.exists)
    if not exists_before:
        await asyncio.to_thread(_prune_empty_dirs, dest, project_root, stop_dir)
        return FileRollbackOutcome(
            path=item.path,
            backend=RollbackBackend.GIT,
            restored=True,
        )

    clean_out = await runner(
        ("git", "clean", "-f", "--", item.path),
        cwd=project_root,
        timeout_seconds=timeout_seconds,
    )
    exists_after = await asyncio.to_thread(dest.exists)
    if clean_out.exit_code == 0 and not exists_after:
        await asyncio.to_thread(_prune_empty_dirs, dest, project_root, stop_dir)
        return FileRollbackOutcome(
            path=item.path,
            backend=RollbackBackend.GIT,
            restored=True,
        )

    if exists_after:
        return await _rollback_created_filesystem(item, dest, project_root, stop_dir)

    await asyncio.to_thread(_prune_empty_dirs, dest, project_root, stop_dir)
    return FileRollbackOutcome(
        path=item.path,
        backend=RollbackBackend.GIT,
        restored=True,
    )


async def rollback_touched_files(
    project_dir: Path,
    touched_files: Sequence[TouchedFile],
    *,
    stop_dir: str | None = None,
    timeout_seconds: float = DEFAULT_GIT_TIMEOUT_SECONDS,
    runner: ProcessRunner = run_process,
) -> RollbackResult:
    """Roll back only the files in ``touched_files`` using Git or confined filesystem cleanup."""
    if not touched_files:
        return RollbackResult(files=[])

    unique = _deduplicate_touched(touched_files)
    project_root = await asyncio.to_thread(project_dir.resolve)
    if not await asyncio.to_thread(project_root.is_dir):
        return RollbackResult(
            files=[
                FileRollbackOutcome(
                    path=item.path,
                    backend=RollbackBackend.NONE,
                    restored=False,
                    detail="Project directory does not exist",
                )
                for item in unique
            ]
        )

    unsafe_details: dict[str, str] = {}
    safe_items: list[TouchedFile] = []
    for item in unique:
        detail = await asyncio.to_thread(_inspect_path, project_root, item.path)
        if detail is not None:
            unsafe_details[item.path] = detail
        else:
            safe_items.append(item)

    in_git_worktree = False
    if safe_items:
        probe = await runner(
            ("git", "rev-parse", "--is-inside-work-tree"),
            cwd=project_root,
            timeout_seconds=timeout_seconds,
        )
        in_git_worktree = probe.exit_code == 0 and probe.stdout.strip() == "true"

    outcomes: list[FileRollbackOutcome] = []
    for item in unique:
        if item.path in unsafe_details:
            outcomes.append(
                FileRollbackOutcome(
                    path=item.path,
                    backend=RollbackBackend.NONE,
                    restored=False,
                    detail=unsafe_details[item.path],
                )
            )
            continue

        dest = project_root / item.path
        if in_git_worktree:
            outcome = await _rollback_single_in_git(
                item, project_root, stop_dir, timeout_seconds, runner
            )
        elif item.created:
            outcome = await _rollback_created_filesystem(item, dest, project_root, stop_dir)
        else:
            outcome = FileRollbackOutcome(
                path=item.path,
                backend=RollbackBackend.NONE,
                restored=False,
                detail="Cannot restore pre-existing file outside a Git worktree",
            )
        outcomes.append(outcome)

    return RollbackResult(files=outcomes)
