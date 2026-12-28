"""LangGraph state, intermediate node artifacts, and pipeline error contracts."""

from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import NotRequired, Self, TypedDict

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from gradle_healer.core.schemas import (
    GRADLE_MODULE_PATH_PATTERN,
    PATH_MAX_CHARS,
    BuildResult,
    CodePatchPlan,
    ModuleKind,
    SourceLocation,
    TargetClassContext,
    validate_relative_path,
    validate_source_path,
)
from gradle_healer.core.validation import PlanIssue, describe_dir, module_dir

_MESSAGE_MAX_CHARS = 500
_MODEL_OUTPUT_MAX_CHARS = 20_000
_GENERATED_CONTENT_MAX_CHARS = 100_000


# --- AgentStage ---
class AgentStage(StrEnum):
    """Pipeline stage where a node runs or an error originated."""

    INGESTION = "ingestion"
    ANALYZER = "analyzer"
    PLANNER = "planner"
    CODER = "coder"
    VERIFIER = "verifier"


# --- AgentErrorCode ---
class AgentErrorCode(StrEnum):
    """Specific reason a pipeline stage stopped without producing its artifact."""

    # Ingestion
    TARGET_NOT_FOUND = "target_not_found"
    NOT_MAIN_SOURCE = "not_main_source"
    NO_GRADLE_WRAPPER = "no_gradle_wrapper"
    MODULE_NOT_FOUND = "module_not_found"

    # Analyzer
    SOURCE_SYNTAX_ERROR = "source_syntax_error"
    NO_TARGET_CLASS = "no_target_class"
    SOURCE_TOO_LARGE = "source_too_large"

    # Planner
    NO_PLAN = "no_plan"
    INVALID_PLAN = "invalid_plan"
    INCONSISTENT_PLAN = "inconsistent_plan"

    # Coder
    NO_CODE_BLOCK = "no_code_block"
    AMBIGUOUS_CODE_BLOCK = "ambiguous_code_block"
    CODE_MISMATCH = "code_mismatch"
    TEST_FILE_EXISTS = "test_file_exists"
    UNSAFE_PATH = "unsafe_path"

    # Shared by Planner and Coder
    OUTPUT_TRUNCATED = "output_truncated"


# Explicit code-to-stage mapping: every AgentErrorCode appears once as a key.
ERROR_CODE_STAGES: Mapping[AgentErrorCode, frozenset[AgentStage]] = MappingProxyType(
    {
        AgentErrorCode.TARGET_NOT_FOUND: frozenset({AgentStage.INGESTION}),
        AgentErrorCode.NOT_MAIN_SOURCE: frozenset({AgentStage.INGESTION}),
        AgentErrorCode.NO_GRADLE_WRAPPER: frozenset({AgentStage.INGESTION}),
        AgentErrorCode.MODULE_NOT_FOUND: frozenset({AgentStage.INGESTION}),
        AgentErrorCode.SOURCE_SYNTAX_ERROR: frozenset({AgentStage.ANALYZER}),
        AgentErrorCode.NO_TARGET_CLASS: frozenset({AgentStage.ANALYZER}),
        AgentErrorCode.SOURCE_TOO_LARGE: frozenset({AgentStage.ANALYZER}),
        AgentErrorCode.NO_PLAN: frozenset({AgentStage.PLANNER}),
        AgentErrorCode.INVALID_PLAN: frozenset({AgentStage.PLANNER}),
        AgentErrorCode.INCONSISTENT_PLAN: frozenset({AgentStage.PLANNER}),
        AgentErrorCode.NO_CODE_BLOCK: frozenset({AgentStage.CODER}),
        AgentErrorCode.AMBIGUOUS_CODE_BLOCK: frozenset({AgentStage.CODER}),
        AgentErrorCode.CODE_MISMATCH: frozenset({AgentStage.CODER}),
        AgentErrorCode.TEST_FILE_EXISTS: frozenset({AgentStage.CODER}),
        AgentErrorCode.UNSAFE_PATH: frozenset({AgentStage.CODER}),
        AgentErrorCode.OUTPUT_TRUNCATED: frozenset({AgentStage.PLANNER, AgentStage.CODER}),
    }
)


# --- AgentError ---
class AgentError(BaseModel):
    """Structured pipeline failure recorded in the state when a node cannot produce its artifact."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    stage: AgentStage = Field(
        description="Pipeline stage that produced the error.",
    )
    code: AgentErrorCode = Field(
        description="Machine-readable error code belonging to stage.",
    )
    message: str = Field(
        min_length=1,
        max_length=_MESSAGE_MAX_CHARS,
        description="Human-readable explanation of why the stage stopped.",
    )
    locations: list[SourceLocation] = Field(
        default_factory=list,
        max_length=10,
        description="Source positions associated with the error, such as syntax error locations.",
    )
    plan_issues: list[PlanIssue] = Field(
        default_factory=list,
        max_length=20,
        description="Cross-check issues from validate_plan_against_context; non-empty only when "
        "code is 'inconsistent_plan'.",
    )
    model_output: str | None = Field(
        default=None,
        max_length=_MODEL_OUTPUT_MAX_CHARS,
        description="Raw LLM output when the error came from a Planner or Coder call; None "
        "otherwise.",
    )

    @model_validator(mode="after")
    def check_invariants(self) -> Self:
        allowed_stages = ERROR_CODE_STAGES[self.code]
        if self.stage not in allowed_stages:
            allowed = ", ".join(stage.value for stage in sorted(allowed_stages))
            raise ValueError(
                f"error code {self.code.value!r} belongs to stage {allowed}, "
                f"got {self.stage.value!r}"
            )
        if self.plan_issues and self.code is not AgentErrorCode.INCONSISTENT_PLAN:
            raise ValueError(
                f"plan_issues is only allowed when code is 'inconsistent_plan', "
                f"got {self.code.value!r}"
            )
        if self.code is AgentErrorCode.INCONSISTENT_PLAN and not self.plan_issues:
            raise ValueError("code 'inconsistent_plan' requires at least one PlanIssue")
        return self


# --- TargetLocation ---
class TargetLocation(BaseModel):
    """Gradle module and source-set paths resolved by Ingestion for the target file."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    module: str = Field(
        max_length=PATH_MAX_CHARS,
        pattern=GRADLE_MODULE_PATH_PATTERN,
        description="Gradle module path: ':' for the root project, otherwise one or more "
        "':'-prefixed segments of letters, digits, '_', '-' or '.', e.g. ':core'.",
    )
    module_kind: ModuleKind = Field(
        description="Whether the module is a pure JVM or an Android module.",
    )
    source_file: str = Field(
        max_length=PATH_MAX_CHARS,
        description="Kotlin file declaring the target class, relative to the Gradle project root, "
        "inside a 'src/main/' directory.",
    )
    test_source_root: str = Field(
        max_length=PATH_MAX_CHARS,
        description="Unit test source root relative to the Gradle project root, ending with "
        "'src/test/kotlin' or 'src/test/java' in the same module directory as source_file.",
    )

    @property
    def test_task(self) -> str:
        task_name = "test" if self.module_kind is ModuleKind.JVM else "testDebugUnitTest"
        prefix = "" if self.module == ":" else self.module
        return f"{prefix}:{task_name}"

    @field_validator("source_file")
    @classmethod
    def require_main_source_file(cls, value: str) -> str:
        return validate_source_path(value, "main")

    @field_validator("test_source_root")
    @classmethod
    def require_test_source_root(cls, value: str) -> str:
        parts = validate_relative_path(value).split("/")
        if "androidTest" in parts:
            raise ValueError(f"path must not be in an androidTest source set, got {value!r}")
        if len(parts) < 3 or parts[-3:-1] != ["src", "test"] or parts[-1] not in ("kotlin", "java"):
            raise ValueError(
                f"test_source_root must end with 'src/test/kotlin' or 'src/test/java', "
                f"got {value!r}"
            )
        return value

    @model_validator(mode="after")
    def require_same_module_directory(self) -> Self:
        expected_dir = module_dir(self.source_file, "main")
        found_dir = "/".join(self.test_source_root.split("/")[:-3])
        if found_dir != expected_dir:
            raise ValueError(
                f"test_source_root must be in the same module directory as source_file: "
                f"expected {describe_dir(expected_dir)}, found {describe_dir(found_dir)}"
            )
        return self


# --- GeneratedTest ---
class GeneratedTest(BaseModel):
    """Complete Kotlin unit test file generated and written by the Coder."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str = Field(
        max_length=PATH_MAX_CHARS,
        description="Generated unit test file path, relative to the Gradle project root, "
        "inside a 'src/test/' directory.",
    )
    content: str = Field(
        min_length=1,
        max_length=_GENERATED_CONTENT_MAX_CHARS,
        description="Complete UTF-8 Kotlin source code written to the test file.",
    )

    @field_validator("path")
    @classmethod
    def require_test_source_file(cls, value: str) -> str:
        return validate_source_path(value, "test")


# --- AgentState ---
class AgentState(TypedDict):
    """LangGraph state for a single GradleHealer run."""

    project_dir: Path
    target_file: str
    target: NotRequired[TargetLocation]
    context: NotRequired[TargetClassContext]
    plan: NotRequired[CodePatchPlan]
    generated_test: NotRequired[GeneratedTest]
    build_result: NotRequired[BuildResult]
    error: NotRequired[AgentError]


class AgentStateUpdate(TypedDict, total=False):
    """Partial state update returned by a graph node."""

    target: TargetLocation
    context: TargetClassContext
    plan: CodePatchPlan
    generated_test: GeneratedTest
    build_result: BuildResult
    error: AgentError
