# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.3.1] - 2026-12-29

Sprint 2 hardening patch.

### Changed

- `.github/workflows/ci.yml` and `.github/workflows/record-logs.yml`: switched
  macOS jobs from `macos-latest` (`arm64`) to `macos-26-intel` (`x64`) to avoid
  hosted `arm64` runner queue timeouts while staying on macOS 26.

### Fixed

- `core/config.py`: exported `DEFAULT_LLM_MAX_RETRIES = 2` and applied it
  consistently across `"anthropic"`, `"gemini"`, and `"kimi"` providers
  (matching retry budgets instead of `ChatGoogleGenerativeAI`'s default of 6).
- `core/config.py`: wrapped `"anthropic"` with an internal
  `_AnthropicChatModel` subclass that defaults `with_structured_output` to
  native `method="json_schema"` (avoiding `UserWarning` and unforced tool
  calls), while keeping `"kimi"` on `method="function_calling"`.
- `generation/planner.py`: classified empty responses (no tool activity and
  blank text) as `AgentErrorCode.NO_PLAN` even when a `json_schema` output
  parser populates `parsing_error`.
- `generation/coder.py`: required planned test methods in D23 verification to
  carry a `@Test` annotation (including qualified and constructor-call forms
  such as `@org.junit.Test(timeout = 100L)` and `@org.junit.jupiter.api.Test`).
- `analysis/_kts.py`, `analysis/ingestion.py`, and `analysis/analyzer.py`:
  ignored inline `line_comment` / `block_comment` nodes when traversing
  `tree-sitter-kotlin` AST children (preserving type extraction,
  `is_flow`/`returns_flow`, and `related_types` with inline comments).
- `analysis/analyzer.py`: excluded `private`/`protected` nested `sealed`
  subtypes and their non-public constructor parameters from 1-hop
  `related_types` expansion.
- `core/validation.py`: stripped leading Kotlin type annotations in `_base_type`
  and accepted simple names for qualified constructor parameter types without
  weakening mismatched qualified mock checks.

## [0.3.0] - 2026-12-27

Linear LangGraph pipeline running end to end from target file to real Gradle
verification (Sprint 2).

### Added

- Pipeline state and error contracts in `core/state.py`: `AgentState`,
  `AgentStateUpdate`, `AgentStage`, `AgentErrorCode`, `ERROR_CODE_STAGES`,
  `AgentError`, `TargetLocation`, and `GeneratedTest`.
- Runtime configuration in `core/config.py`: `ConfigurationError`, `Settings`
  (`GRADLE_HEALER_MODEL`, `GRADLE_HEALER_MAX_TOKENS`,
  `GRADLE_HEALER_LLM_TIMEOUT`, `GRADLE_HEALER_BUILD_TIMEOUT`), `load_settings`,
  and `resolve_chat_model` with built-in `"anthropic"` (`ANTHROPIC_API_KEY`),
  `"gemini"` (`GEMINI_API_KEY`, via `langchain-google-genai`), and `"kimi"`
  (`KIMI_API_KEY`, optional `KIMI_BASE_URL` defaulting to
  `https://api.moonshot.ai/anthropic`) providers and fail-fast API key
  validation.
- Static `tree-sitter-kotlin` and `tomllib` analysis under `analysis/`:
  - `analysis/ingestion.py`: resolves `target_file` to `TargetLocation`
    (wrapper check, confinement and symlink escape checks, Windows drive-prefix
    rejection, `settings.gradle.kts` `include` and `projectDir` overrides,
    plugin/catalog `ModuleKind` detection including infix/chained `version` and
    `apply false`, and `test_source_root` precedence).
  - `analysis/analyzer.py`: extracts `TargetClassContext` (UTF-8 character
    column syntax-error locations, declaration selection, 20,000-char source
    excerpt fallback, constructor/member/visibility filtering, unknown-type
    handling, Flow detection, direct + 1-hop `related_types` including same-file
    top-level `sealed` subtypes, `existing_test_file`, and `test_libraries`).
- Versioned prompts under `prompts/`: `planner-v1` (`build_planner_messages`)
  and `coder-v1` (`build_coder_messages`) with untrusted `<kotlin_source>`
  framing and library-aware Kotlin/Coroutines/Turbine/MockK rules.
- LLM-backed stages under `generation/`:
  - `generation/planner.py`: `plan_tests` using structured output with
    truncation, malformed tool-call JSON (`invalid_tool_calls`), schema, and
    cross-check error classification.
  - `generation/coder.py`: `generate_test_file` with pre-flight path and
    overwrite safety, closed `kotlin`/`kt` fenced block extraction, D23
    structural checks (`package`, test class modifiers, backticked public test
    methods), and atomic exclusive-create UTF-8 LF writes.
- Verifier interface in `tools/build_check.py`: `BuildChecker` protocol and
  `verify_tests`, passing `--tests <package>.<test_class_name>` and returning
  every `BuildResult` outcome as data.
- LangGraph orchestration under `graph/`: `AgentDeps`, thin async nodes,
  `route_on_error`, `create_checkpointer` (`InMemorySaver` with explicit
  `JsonPlusSerializer` msgpack allowlist for all `gradle_healer.core` types and
  `pathlib` paths), `create_agent_deps`, `build_graph`, and `run_agent`.
- Offline test doubles under `tests/fakes/` (`ScriptedChatModel`,
  `tool_call_reply`, `text_reply`, `FakeBuildChecker`, `RecordedBuildCall`,
  `make_green_build`) and `@pytest.mark.llm` marker (excluded by default and
  from CI).
- README documentation for end-to-end usage, configuration environment
  variables, and execution model / host safety safeguards.

### Changed

- `TargetClassContext` now represents types that cannot be determined from
  signature syntax alone as `null` (`return_type`/`returns_flow` and
  `type`/`is_flow` paired).
- `tools/gradle_runner.py` exports `WRAPPER_NAME` so Ingestion and the runner
  share a single platform wrapper constant.
- Shared `sandbox_template` and `sandbox_project` fixtures moved from
  `tests/tools/conftest.py` to root `tests/conftest.py`.
- Default pytest `addopts` and CI `checks` job exclude both `integration` and
  `llm` markers (`-m "not integration and not llm"`).

## [0.2.0] - 2026-10-17

Cross-platform support for macOS and Windows alongside Linux (Sprint 1.5).

### Added

- Native macOS and Windows support alongside Linux.
- `tools/process_control.py`: `ProcessController` abstraction with POSIX process
  groups (`os.killpg`) on Linux and macOS and Windows Job Objects
  (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) on Windows.
- Parsing of Windows and macOS paths in compiler output (`tools/log_parser.py`:
  drive letters, backslashes, `file:///C:/...` URIs and case-insensitive
  project-root stripping).
- Per-OS recorded Gradle log fixtures under
  `tests/fixtures/logs/{linux,macos,windows}/` and the
  `.github/workflows/record-logs.yml` workflow to re-record them across all
  three platforms.

### Changed

- `run_gradle` resolves `gradlew.bat` on Windows (`gradlew` on Linux and macOS)
  and validates each `extra_args` entry against a whitelist of safe characters
  (letters, digits and `_ . / : = + * $ , @ -`). Spaces and shell/batch
  metacharacters (`& | < > ^ % ! " ( )`) are rejected, so an argument
  containing a space is now refused; pass separate arguments instead.
- The missing-wrapper infrastructure error names the platform wrapper (`gradlew`
  on Linux and macOS, `gradlew.bat` on Windows).
- CI runs on Linux, macOS and Windows (`ubuntu-latest`, `macos-latest`,
  `windows-latest`), with `ci-ok` as the single required check.
- CI triggers run on pull requests targeting `main` and pushes to `main` (unit
  checks on all pull requests; integration tests on non-draft pull requests and
  `main`).
- README tagline clarifies that the agent is still in development.

### Fixed

- A cancellation during subprocess startup could orphan a grandchild; the
  process tree is now terminated before re-raising `CancelledError`.
- `PermissionError` (`EPERM`) from `os.killpg` on zombie-only process groups on
  macOS is now suppressed during cleanup.

## [0.1.0] - 2026-10-16

First release: the deterministic tooling of the Verifier and the data
contracts the agent will be built on (Sprint 1).

### Added

- Data contracts in `core/schemas.py`: `BuildResult` with typed compilation and
  test errors, `TargetClassContext` and `CodePatchPlan`, plus
  `core/validation.py` to cross-check a plan against its target class.
- `tools/gradle_runner.py`: async Gradle runner with an explicit timeout,
  process-group kill on stall, separate stdout/stderr capture and stripping of
  ANSI codes and progress bars.
- `tools/log_parser.py`: turns a raw run into a `BuildResult`, extracting
  Kotlin compiler errors, failed tests and the stack frames of the target
  package.
- `tools/build_check.py`: `check_build`, which runs a task and parses its output
  in one call.
- `evals/fixtures/sandbox-jvm`, a Kotlin/JVM Gradle project, with
  `compile_error` and `assertion_failure` scenarios.
- Recorded Gradle logs in `tests/fixtures/logs` for offline parser tests.
- GitHub Actions CI: lint, format, type check and unit tests on every push;
  integration tests with real Gradle on pull requests to `main`.
- pre-commit hooks for Ruff, mypy and basic file hygiene.
- README, CONTRIBUTING, CHANGELOG and LICENSE.
- Apache-2.0 license.
- Security policy (SECURITY.md).

### Known limitations

- Linux only; macOS and Windows are planned for Sprint 1.5.
- Failed tests are read from Gradle's console output, so their details need
  `testLogging { exceptionFormat = FULL }`; JUnit XML reports, which most
  Android projects rely on, are not parsed yet.
- Java compiler errors are reported as `compile_error` without individual
  errors.
- No end-to-end agent and no command-line interface yet.

[Unreleased]: https://github.com/Brg92/gradle-healer/compare/v0.3.1...HEAD
[0.3.1]: https://github.com/Brg92/gradle-healer/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/Brg92/gradle-healer/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Brg92/gradle-healer/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Brg92/gradle-healer/releases/tag/v0.1.0
