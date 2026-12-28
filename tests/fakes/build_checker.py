"""Scripted offline BuildChecker fake for unit and graph tests (Decision D8)."""

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

from gradle_healer.core.schemas import BuildResult


@dataclass(frozen=True, slots=True)
class RecordedBuildCall:
    """Recorded arguments of one ``FakeBuildChecker`` invocation."""

    project_dir: Path
    task: str
    target_package: str
    timeout_seconds: float
    extra_args: tuple[str, ...]


class FakeBuildChecker:
    """Fake ``BuildChecker`` that replays scripted ``BuildResult`` values and records calls."""

    def __init__(self, results: Iterable[BuildResult]) -> None:
        self._results: Iterator[BuildResult] = iter(results)
        self.calls: list[RecordedBuildCall] = []

    async def __call__(
        self,
        project_dir: Path,
        task: str,
        *,
        target_package: str,
        timeout_seconds: float,
        extra_args: Sequence[str] = (),
    ) -> BuildResult:
        self.calls.append(
            RecordedBuildCall(
                project_dir=project_dir,
                task=task,
                target_package=target_package,
                timeout_seconds=timeout_seconds,
                extra_args=tuple(extra_args),
            )
        )
        return next(self._results)


def make_green_build(task: str = ":core:test", *, duration_seconds: float = 0.5) -> BuildResult:
    """Build a valid successful ``BuildResult`` for offline tests."""
    return BuildResult(
        task=task,
        exit_code=0,
        timed_out=False,
        duration_seconds=duration_seconds,
        failed_task=None,
        failure_kind=None,
        errors=[],
        summary=None,
        stdout="",
        stderr="",
    )
