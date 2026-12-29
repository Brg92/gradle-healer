"""Offline and local-Git unit tests for gradle_healer.tools.git_helpers."""

import shutil
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from gradle_healer.core.state import (
    FileRollbackOutcome,
    RollbackBackend,
    RollbackResult,
    TouchedFile,
)
from gradle_healer.tools.git_helpers import ProcessRunner, rollback_touched_files
from gradle_healer.tools.gradle_runner import RunOutcome, run_process


def _write_file(path: Path, content: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


def _outcome(
    args: Sequence[str],
    *,
    exit_code: int | None = 0,
    stdout: str = "",
    stderr: str = "",
    launch_error: str | None = None,
) -> RunOutcome:
    return RunOutcome(
        command=tuple(args),
        exit_code=exit_code,
        timed_out=False,
        launch_error=launch_error,
        duration_seconds=0.01,
        stdout=stdout,
        stderr=stderr,
    )


class _FakeRunner:
    def __init__(self, responses: list[RunOutcome]) -> None:
        self._responses = iter(responses)
        self.calls: list[tuple[str, ...]] = []

    async def __call__(
        self,
        args: Sequence[str],
        *,
        cwd: Path,
        timeout_seconds: float,
    ) -> RunOutcome:
        _ = (cwd, timeout_seconds)
        self.calls.append(tuple(args))
        return next(self._responses)


def test_run_process_satisfies_process_runner_protocol() -> None:
    runner: ProcessRunner = run_process
    assert callable(runner)


async def test_empty_touched_files_skips_runner(tmp_path: Path) -> None:
    fake = _FakeRunner([])
    result = await rollback_touched_files(tmp_path, [], runner=fake)
    assert result == RollbackResult(files=[])
    assert fake.calls == []


async def test_deduplicates_touched_files(tmp_path: Path) -> None:
    rel = "core/src/test/kotlin/com/example/FooTest.kt"
    _write_file(tmp_path / rel, "class FooTest\n")
    fake = _FakeRunner([_outcome(("git",), exit_code=128)])

    result = await rollback_touched_files(
        tmp_path,
        [TouchedFile(path=rel, created=True), TouchedFile(path=rel, created=False)],
        runner=fake,
    )

    assert len(result.files) == 1
    assert result.files[0].path == rel
    assert result.files[0].backend is RollbackBackend.FILESYSTEM
    assert result.files[0].restored is True


async def test_non_git_dir_unlinks_created_and_prunes_empty_dirs(tmp_path: Path) -> None:
    stop_dir = "core/src/test/kotlin"
    created_rel = f"{stop_dir}/com/example/sub/NewTest.kt"
    sibling_rel = f"{stop_dir}/KeepMe.kt"
    preexisting_rel = "core/src/main/kotlin/com/example/Existing.kt"

    _write_file(tmp_path / created_rel, "class NewTest\n")
    _write_file(tmp_path / sibling_rel, "class KeepMe\n")
    _write_file(tmp_path / preexisting_rel, "original\n")

    fake = _FakeRunner([_outcome(("git",), exit_code=128, stderr="not a git repository")])
    result = await rollback_touched_files(
        tmp_path,
        [
            TouchedFile(path=created_rel, created=True),
            TouchedFile(path=preexisting_rel, created=False),
        ],
        stop_dir=stop_dir,
        runner=fake,
    )

    assert result.files == [
        FileRollbackOutcome(path=created_rel, backend=RollbackBackend.FILESYSTEM, restored=True),
        FileRollbackOutcome(
            path=preexisting_rel,
            backend=RollbackBackend.NONE,
            restored=False,
            detail="Cannot restore pre-existing file outside a Git worktree",
        ),
    ]
    assert not (tmp_path / created_rel).exists()
    assert not (tmp_path / stop_dir / "com").exists()
    assert (tmp_path / stop_dir).is_dir()
    assert (tmp_path / sibling_rel).is_file()
    assert (tmp_path / preexisting_rel).read_text(encoding="utf-8") == "original\n"


async def test_git_tracked_file_checkout_success_and_failure(tmp_path: Path) -> None:
    rel = "core/src/test/kotlin/TrackedTest.kt"
    _write_file(tmp_path / rel, "modified\n")

    ok_runner = _FakeRunner(
        [
            _outcome(("git",), stdout="true\n"),
            _outcome(("git",), exit_code=0),
            _outcome(("git",), exit_code=0),
        ]
    )
    ok_result = await rollback_touched_files(
        tmp_path, [TouchedFile(path=rel, created=False)], runner=ok_runner
    )
    assert ok_result.files == [
        FileRollbackOutcome(path=rel, backend=RollbackBackend.GIT, restored=True)
    ]
    assert ("git", "checkout", "--", rel) in ok_runner.calls

    fail_runner = _FakeRunner(
        [
            _outcome(("git",), stdout="true\n"),
            _outcome(("git",), exit_code=0),
            _outcome(("git",), exit_code=1, stderr="checkout failed"),
        ]
    )
    fail_result = await rollback_touched_files(
        tmp_path, [TouchedFile(path=rel, created=False)], runner=fail_runner
    )
    assert fail_result.files[0].backend is RollbackBackend.GIT
    assert fail_result.files[0].restored is False
    assert fail_result.files[0].detail is not None
    assert "checkout failed" in fail_result.files[0].detail
    # Never unlink a tracked file even if checkout fails.
    assert (tmp_path / rel).is_file()


async def test_git_untracked_preexisting_file_is_not_deleted(tmp_path: Path) -> None:
    rel = "core/notes.txt"
    _write_file(tmp_path / rel, "user notes\n")
    fake = _FakeRunner(
        [
            _outcome(("git",), stdout="true\n"),
            _outcome(("git",), exit_code=1),
        ]
    )

    result = await rollback_touched_files(
        tmp_path, [TouchedFile(path=rel, created=False)], runner=fake
    )

    assert result.files[0].backend is RollbackBackend.NONE
    assert result.files[0].restored is False
    assert (tmp_path / rel).read_text(encoding="utf-8") == "user notes\n"


async def test_git_ignored_created_file_falls_back_to_filesystem(tmp_path: Path) -> None:
    rel = "core/src/test/kotlin/IgnoredTest.kt"
    _write_file(tmp_path / rel, "class IgnoredTest\n")
    fake = _FakeRunner(
        [
            _outcome(("git",), stdout="true\n"),
            _outcome(("git",), exit_code=1),
            _outcome(("git",), exit_code=0),  # git clean -f leaves ignored file untouched
        ]
    )

    result = await rollback_touched_files(
        tmp_path, [TouchedFile(path=rel, created=True)], runner=fake
    )

    assert result.files == [
        FileRollbackOutcome(path=rel, backend=RollbackBackend.FILESYSTEM, restored=True)
    ]
    assert not (tmp_path / rel).exists()


async def test_missing_git_binary_falls_back_to_filesystem(tmp_path: Path) -> None:
    rel = "core/src/test/kotlin/CreatedTest.kt"
    _write_file(tmp_path / rel, "class CreatedTest\n")
    fake = _FakeRunner(
        [
            _outcome(
                ("git",),
                exit_code=None,
                launch_error="cannot launch 'git': No such file or directory",
            )
        ]
    )

    result = await rollback_touched_files(
        tmp_path, [TouchedFile(path=rel, created=True)], runner=fake
    )

    assert result.files == [
        FileRollbackOutcome(path=rel, backend=RollbackBackend.FILESYSTEM, restored=True)
    ]
    assert not (tmp_path / rel).exists()


async def test_symlink_ancestor_escape_is_rejected(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    outside = tmp_path / "outside"
    outside_file = _write_file(outside / "EscapeTest.kt", "do not delete\n")
    link = project / "core" / "src" / "test" / "kotlin"
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if sys.platform == "win32":
            pytest.skip(f"Symlink creation unavailable on Windows: {exc}")
        raise

    fake = _FakeRunner([])
    result = await rollback_touched_files(
        project,
        [TouchedFile(path="core/src/test/kotlin/EscapeTest.kt", created=True)],
        runner=fake,
    )

    assert result.files[0].backend is RollbackBackend.NONE
    assert result.files[0].restored is False
    assert fake.calls == []
    assert outside_file.read_text(encoding="utf-8") == "do not delete\n"


async def test_symlink_target_file_is_rejected(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    outside_file = _write_file(tmp_path / "outside.kt", "keep me\n")
    link = project / "core" / "src" / "test" / "kotlin" / "LinkTest.kt"
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(outside_file)
    except OSError as exc:
        if sys.platform == "win32":
            pytest.skip(f"Symlink creation unavailable on Windows: {exc}")
        raise

    fake = _FakeRunner([])
    result = await rollback_touched_files(
        project,
        [TouchedFile(path="core/src/test/kotlin/LinkTest.kt", created=True)],
        runner=fake,
    )

    assert result.files[0].backend is RollbackBackend.NONE
    assert result.files[0].restored is False
    assert fake.calls == []
    assert link.is_symlink()
    assert outside_file.read_text(encoding="utf-8") == "keep me\n"


@pytest.mark.skipif(shutil.which("git") is None, reason="git executable not available")
async def test_real_local_git_rollback_preserves_unrelated_files(tmp_path: Path) -> None:
    async def _git(*args: str) -> None:
        outcome = await run_process(("git", *args), cwd=tmp_path, timeout_seconds=15.0)
        assert outcome.exit_code == 0, f"git {args} failed: {outcome.stderr}"

    tracked_rel = "core/src/main/kotlin/App.kt"
    created_rel = "core/src/test/kotlin/com/example/GeneratedTest.kt"
    unrelated_rel = "notes/user-scratch.txt"

    _write_file(tmp_path / tracked_rel, "class App // original\n")
    _write_file(tmp_path / ".gitignore", "build/\n")

    await _git("init")
    await _git("config", "user.email", "test@example.com")
    await _git("config", "user.name", "Test User")
    await _git("config", "commit.gpgsign", "false")
    await _git("add", ".")
    await _git("commit", "-m", "initial commit")

    _write_file(tmp_path / tracked_rel, "class App // modified\n")
    _write_file(tmp_path / created_rel, "class GeneratedTest\n")
    _write_file(tmp_path / unrelated_rel, "keep this note\n")

    result = await rollback_touched_files(
        tmp_path,
        [
            TouchedFile(path=tracked_rel, created=False),
            TouchedFile(path=created_rel, created=True),
        ],
        stop_dir="core/src/test/kotlin",
    )

    assert result.all_restored is True
    assert result.files == [
        FileRollbackOutcome(path=tracked_rel, backend=RollbackBackend.GIT, restored=True),
        FileRollbackOutcome(path=created_rel, backend=RollbackBackend.GIT, restored=True),
    ]
    assert (tmp_path / tracked_rel).read_text(encoding="utf-8") == "class App // original\n"
    assert not (tmp_path / created_rel).exists()
    assert not (tmp_path / "core" / "src" / "test" / "kotlin" / "com").exists()
    assert (tmp_path / "core" / "src" / "test" / "kotlin").is_dir()
    assert (tmp_path / unrelated_rel).read_text(encoding="utf-8") == "keep this note\n"
