# GradleHealer

[![CI](https://github.com/Brg92/gradle-healer/actions/workflows/ci.yml/badge.svg)](https://github.com/Brg92/gradle-healer/actions/workflows/ci.yml)
[![Platform: Linux | macOS | Windows](https://img.shields.io/badge/platform-Linux%20%7C%20macOS%20%7C%20Windows-blue)](#supported-platforms)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

An autonomous agent being built to write unit tests for legacy Kotlin/Android
code and repair them until the real Gradle build passes.

## Table of contents

- [Overview](#overview)
- [Project status](#project-status)
- [Supported platforms](#supported-platforms)
- [Requirements](#requirements)
- [Installation](#installation)
- [Usage](#usage)
- [Configuration](#configuration)
- [Execution model and safety](#execution-model-and-safety)
- [How it works](#how-it-works)
- [Known limitations and troubleshooting](#known-limitations-and-troubleshooting)
- [Contributing](#contributing)
- [License](#license)

## Overview

GradleHealer is being built as a Python agent on LangGraph. Given a class in a
multi-module Kotlin/Android Gradle project, it will analyze the class, plan a
set of test cases and generate unit tests with MockK, kotlinx-coroutines-test
and Turbine. It will then run the real build: when compilation or a test
fails, the build output will be parsed into a short, structured error and fed
back to the model, which will retry within a bounded budget. When the budget
runs out, the agent will roll back only the files it touched. The single-pass
LangGraph test-generation and verification pipeline now runs end to end; the
self-healing reflection/retry loop and git rollback arrive in Sprint 3. See
[Project status](#project-status).

It is meant for Android and Kotlin teams that want test coverage on code
written before tests were a habit, without trusting a model's claim that the
tests "should pass".

**Core principle: generation is probabilistic, verification is deterministic.**
Every model output is a hypothesis until the Gradle wrapper (`gradlew` on Linux
and macOS, `gradlew.bat` on Windows) exits with code 0. The agent never guesses
the outcome of a build; it runs it.

## Project status

GradleHealer is in early development. The agent is being built sprint by
sprint, and each completed sprint is tagged as a release.

| Sprint | Scope | Status |
|---|---|---|
| 1 | CLI tooling and schemas: Gradle runner, log parser, data contracts | Done (v0.1.0) |
| 1.5 | Cross-platform: macOS and Windows | Done (v0.2.0) |
| 2 | LangGraph core: analyzer, planner, coder and verifier nodes | Done (v0.3.1) |
| 3 | Reflection and self-healing: reflector, retry routing, git rollback | Next |
| 4 | Evals, tracing (Langfuse) and packaging (CLI) | Planned |

**Usable today:** the Python library for both standalone build verification and
the single-pass LangGraph test-generation pipeline:

- `create_agent_deps`, `build_graph`, and `run_agent` (`gradle_healer.graph`):
  run the linear `Ingestion → Analyzer → Planner → Coder → Verifier` pipeline
  with stop-on-error routing and in-memory checkpointing.
- `run_gradle` (`gradle_healer.tools.gradle_runner`): runs one task through the
  project's wrapper with a timeout, kills the whole process tree on stall and
  returns the sanitized output.
- `parse_build` (`gradle_healer.tools.log_parser`): turns that raw output into a
  `BuildResult`, with no I/O.
- `check_build` and `verify_tests` (`gradle_healer.tools.build_check`): run and
  parse a Gradle verification task in one call.

**Not available yet:** the reflection/retry self-healing loop with git rollback
(Sprint 3), and Langfuse tracing, container isolation, and a command-line
interface (Sprint 4).

## Supported platforms

| Platform | Status |
|---|---|
| Linux | Supported, tested in CI |
| macOS | Supported, tested in CI |
| Windows | Supported, tested in CI |

## Requirements

- Python 3.12 or later.
- [uv](https://docs.astral.sh/uv/).
- The JDK that the target project's Gradle build needs. GradleHealer only
  launches the project's own Gradle wrapper (`gradlew` on Linux and macOS,
  `gradlew.bat` on Windows); the bundled sandbox project uses JDK 17.

## Installation

GradleHealer is not published on PyPI. Install it from source:

```bash
git clone https://github.com/Brg92/gradle-healer.git
cd gradle-healer
uv sync
```

## Usage

### End-to-end test generation and verification

Set the configured provider's API key (`ANTHROPIC_API_KEY` for `anthropic:...`,
`GEMINI_API_KEY` for `gemini:...`, or `KIMI_API_KEY` for `kimi:...`; see
[Configuration](#configuration)) and run the linear pipeline against a Gradle
project:

```python
import asyncio
import sys
from pathlib import Path

from gradle_healer.graph import create_agent_deps, run_agent


async def main(project_dir: Path) -> None:
    deps = create_agent_deps()
    state = await run_agent(
        project_dir,
        "core/src/main/kotlin/com/example/sandbox/UserViewModel.kt",
        deps=deps,
    )
    if "error" in state:
        error = state["error"]
        print(f"Stopped at {error.stage} ({error.code}): {error.message}")
        return

    result = state["build_result"]
    if result.success:
        print(f"Generated {state['generated_test'].path} and {result.task} passed")
    else:
        print(f"Generated {state['generated_test'].path} but build failed: {result.failure_kind}")


asyncio.run(main(Path(sys.argv[1])))
```

### Standalone build verification

Save this as `check.py` to run a test task and print what failed:

```python
import asyncio
import sys
from pathlib import Path

from gradle_healer.tools.build_check import check_build


async def main(project_dir: Path) -> None:
    result = await check_build(
        project_dir,
        ":core:test",
        target_package="com.example.sandbox",
        timeout_seconds=600,
    )
    if result.success:
        print(f"{result.task} passed in {result.duration_seconds:.0f}s")
        return

    print(f"{result.failure_kind} in {result.failed_task or result.task}")
    if result.summary:
        print(f"  {result.summary}")
    for error in result.errors:
        marker = "*" if error.is_primary else "-"
        where = f"{error.location.file}:{error.location.line}" if error.location else "?"
        print(f"{marker} [{error.kind}] {where} {error.message}")


asyncio.run(main(Path(sys.argv[1])))
```

Run it from the repository against a Gradle project, for example a copy of the
bundled sandbox with the `compile_error` scenario applied (see
[`evals/fixtures/scenarios`](evals/fixtures/scenarios/README.md)):

```bash
uv run python check.py path/to/sandbox-copy
```

```text
compile_error in :core:compileTestKotlin
* [compilation] core/src/test/kotlin/com/example/sandbox/BrokenTest.kt:11 Unresolved reference 'UserService'.
- [compilation] core/src/test/kotlin/com/example/sandbox/BrokenTest.kt:11 Cannot infer type for type parameter 'T'. Specify it explicitly.
- [compilation] core/src/test/kotlin/com/example/sandbox/BrokenTest.kt:18 Argument type mismatch: actual type is 'Int', but 'String' was expected.
```

With the `assertion_failure` scenario instead:

```text
test_failure in :core:test
* [test_failure] core/src/test/kotlin/com/example/sandbox/GetUserUseCaseFailingTest.kt:20 expected: <Grace> but was: <Ada>
```

On an unmodified copy it prints `:core:test passed in 4s`.

Use `:<module>:test` for a pure JVM module and `:<module>:testDebugUnitTest` for
an Android module. `target_package` is the package of the code under test: it
selects which stack trace frames are kept.

### Reading a `BuildResult`

- `success` is true only when Gradle exited with 0 within the timeout.
- `failure_kind` is `compile_error`, `test_failure`, `timeout` or
  `infrastructure` (Gradle could not start, the wrapper is missing, the daemon
  crashed or the output was not recognized). Compile errors and test failures
  both exit with code 1, so use this field rather than `exit_code`.
- `errors` holds a few `CompilationError` or `FailedTestError` entries, told
  apart by `kind`; when there are any, exactly one has `is_primary` set and is
  the one to fix first. Locations are relative to the project root and use
  forward slashes (`/`) on every platform.
- `failed_task` is the Gradle task that failed, e.g. `:core:compileTestKotlin`.
- `summary` is a one-line description, set for `timeout` and `infrastructure`
  and when a failure has no individual errors to report.
- `stdout` and `stderr` hold the full sanitized output, for logging only.

Invalid arguments (a malformed task path or package name) raise `ValueError`
before Gradle starts; every build outcome, including timeouts, is returned as
data.

## Configuration

Runtime configuration is loaded by `gradle_healer.core.config.load_settings()`
and validated before the graph starts:

Supported providers (checked fail-fast in `create_agent_deps()` /
`resolve_chat_model()`):

- `anthropic:<model-id>` (default `anthropic:claude-sonnet-5-5`): requires
  `ANTHROPIC_API_KEY`.
- `gemini:<model-id>` (e.g. `gemini:gemini-helium` or `gemini:gemini-4-neon`):
  requires `GEMINI_API_KEY`.
- `kimi:<model-id>` (e.g. `kimi:kimi-k3` or `kimi:kimi-k3.1-pro`, via Moonshot
  AI's Anthropic-compatible endpoint): requires `KIMI_API_KEY`, with optional
  `KIMI_BASE_URL` (default `https://api.moonshot.ai/anthropic`).

Optional environment variables:

| Variable | Default | Description |
|---|---|---|
| `GRADLE_HEALER_MODEL` | `anthropic:claude-sonnet-5-5` | Model identifier in `provider:model-id` format. |
| `GRADLE_HEALER_MAX_TOKENS` | `8192` | Maximum tokens generated per LLM call (`1` to `200000`). |
| `GRADLE_HEALER_LLM_TIMEOUT` | `120` | Timeout in seconds for each LLM request (finite, `> 0`). |
| `GRADLE_HEALER_BUILD_TIMEOUT` | `600` | Timeout in seconds for each Gradle invocation (finite, `> 0`). |
| `KIMI_BASE_URL` | `https://api.moonshot.ai/anthropic` | Optional Anthropic-compatible endpoint URL for the `kimi` provider. |

## Execution model and safety

GradleHealer verifies LLM-generated Kotlin test code by executing the target
project's real Gradle wrapper on the host machine.

Active safeguards:

- Creates at most one new `.kt` file inside the resolved module's `src/test/`
  directory (never overwrites existing test files or follows symlinks outside
  the project root).
- Enforces project-root path confinement in Ingestion, Analyzer, and Coder
  (rejecting absolute paths, drive prefixes, `..` segments, and symlink escapes).
- Runs Gradle with `--no-daemon`, an explicit timeout, and process-tree
  termination on timeout or cancellation.

Because Gradle still compiles and executes generated test code with the current
user's permissions, run GradleHealer on a **clean git working tree** and use a
container or VM for untrusted or unattended runs. Built-in container isolation
is planned for Sprint 4.

## How it works

The planned agent is a graph of nodes:

```mermaid
flowchart TD
    Ingestion[Ingestion / Target Scanner] --> Analyzer
    Analyzer --> Planner
    Planner --> PatchGenerator
    PatchGenerator --> Verifier[Verifier: Gradle Runner]
    Verifier -->|success| Report
    Verifier -->|compile_error / test_failure, retries left| Reflector
    Reflector --> PatchGenerator
    Verifier -->|timeout / infrastructure, or retries exhausted| Fallback[Fallback: git rollback + report]
```

Only errors a model can fix (`compile_error`, `test_failure`) go back through
the Reflector; timeouts and infrastructure failures go straight to the
fallback.

The linear pipeline (`Ingestion → Analyzer → Planner → Coder → Verifier`, with
stop-on-error conditional routing and an in-memory checkpointer) is implemented
in `v0.3.1`. The `Reflector` retry loop and `Fallback` git rollback arrive in
Sprint 3.

The Verifier runs in two steps:

1. `run_gradle` runs `gradlew <task> --console=plain --no-daemon` (`gradlew.bat`
   on Windows) inside an isolated process tree (a POSIX process group on Linux
   and macOS, or a Job Object on Windows), kills the whole tree on timeout or
   cancellation, and returns a `RunOutcome`: exit code, timeout flag, duration,
   and stdout/stderr with ANSI codes and progress bars stripped.
2. `parse_build` turns the `RunOutcome` into a `BuildResult`: it classifies the
   failure, extracts Kotlin compiler errors (`e: file:///…:line:col`) and failed
   tests (first exception, expected/actual values), and keeps only the stack
   frames of the target package.

## Known limitations and troubleshooting

- **Windows has no graceful stop.** On timeout or cancellation the whole process
  tree is terminated immediately through the Job Object. Linux and macOS send
  `SIGTERM`, wait a grace period, then `SIGKILL` the process group.
- **Test details come from the console.** Failed tests are read from Gradle's
  console output, which includes messages and stack traces only when the
  project sets `testLogging { exceptionFormat = FULL }`. Projects that don't,
  including most Android projects, report only "N tests completed, M failed",
  and the result is a `test_failure` with no individual errors. Reading the
  JUnit XML reports is not implemented yet.
- **Java compiler errors are not parsed.** Only Kotlin compiler errors are
  extracted; a failing `javac` task is reported as `compile_error` without
  individual errors.
- **The first run is slow.** Each call starts Gradle without a daemon, and a
  cold build also downloads Gradle and the dependencies: allow several minutes
  and set `timeout_seconds` accordingly (in CI, the sandbox's cold build takes
  about two minutes on Linux and macOS, and about four minutes on Windows).
- **`infrastructure` with `"gradlew not found in project directory"` (Linux and
  macOS) or `"gradlew.bat not found in project directory"` (Windows)**: pass the
  Gradle root directory, the one that contains `gradlew` (`gradlew.bat` on
  Windows), not a module directory.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

Apache License 2.0. See [LICENSE](LICENSE).
