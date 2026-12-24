"""Command-line entry point for configuration and the Agent-team harness."""

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import warnings
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import json5
from pydantic import BaseModel, ValidationError

from software_agent_team.artifacts import (
    AgentRole,
    CheckStatus,
    CommandEvidence,
    FinalReport,
    HandoffEnvelope,
    TaskBrief,
    parse_phase_artifact,
)
from software_agent_team.benchmark_seed import prepare_benchmark_seed
from software_agent_team.bounded_process import (
    BoundedProcessError,
    BoundedProcessTimeoutError,
    run_bounded_process,
)
from software_agent_team.budgets import (
    AgentBudget,
    AgentBudgetLedger,
    BudgetAuthority,
    ModelPricing,
)
from software_agent_team.configuration import validate_environment_configuration
from software_agent_team.control_console import TerminalControlConsole
from software_agent_team.controls import ControlCommandStore
from software_agent_team.decision_limits import validate_decision_limit_registry
from software_agent_team.docker_engine import bound_docker_engine
from software_agent_team.dynamic_workflow import (
    DynamicWorkflowCoordinator,
    DynamicWorkflowOutcome,
)
from software_agent_team.execution import OpenClawSubprocessExecutor
from software_agent_team.git_workspace import (
    GitWorkspace,
    GitWorkspaceError,
    GitWorkspaceManager,
)
from software_agent_team.managed_install import (
    MANAGED_MARKER_NAME,
    ManagedInstallError,
    ManagedInstallPaths,
    finalize_staged_sandbox_image_transition,
    install_managed_target,
    is_retired_managed_application,
    managed_foreground_task_lease,
    prepare_staged_sandbox_image_transition,
    promote_legacy_docker_engine_record,
    reconcile_pending_sandbox_image_transition,
    resolve_dev_target,
    target_from_stable_release,
)
from software_agent_team.model_costs import CachePricing
from software_agent_team.model_metadata import ModelMetadataSource
from software_agent_team.model_routing import (
    ModelProfile,
    resolve_bootstrap_model_profiles,
)
from software_agent_team.model_runtime import (
    ArtifactSubmissionPolicy,
    CredentialSource,
    ModelApi,
    ModelEndpointKind,
    ModelRuntimeProfile,
    ModelRuntimeProfileSource,
    openclaw_invocation_thinking_level,
    runtime_profile_for_model,
    runtime_profile_from_openclaw_configuration,
)
from software_agent_team.openclaw_runtime import (
    is_owned_openclaw_runtime,
    isolated_openclaw_environment,
)
from software_agent_team.paths import user_state_root
from software_agent_team.planning import (
    AdaptivePlanningCoordinator,
    ApprovedPlanningResult,
    CapabilityTimeoutPolicy,
    PlanningError,
    PlanningPolicy,
    PlanningRequest,
    PlanningRouteRuntime,
    PlanningStore,
    run_interactive_planning,
    summarize_planning_failure_evidence,
)
from software_agent_team.process_lifecycle import ProcessLeaseStore
from software_agent_team.product import (
    ProductFlowError,
    ProductStatePaths,
    StartupDiagnostics,
    deliver_product_workspace,
    ensure_product_state,
    generate_product_run_id,
    inspect_startup_environment,
    limit_concurrency_to_host_capacity,
    load_project_commands,
    prepare_product_source,
    render_startup_diagnostics,
    validate_project_destination,
)
from software_agent_team.progress import (
    ProgressDraftHandler,
    ProgressEvent,
    ProgressEventKind,
    ProgressHandler,
    RunEventVisibility,
    TerminalColorMode,
    TerminalProgressDisplay,
    TerminalProgressRenderer,
    terminal_color_enabled,
)
from software_agent_team.quality_gates import (
    DockerSandboxBackend,
    QualityGateConfiguration,
    QualityGateRunner,
    bind_run_task_brief_mount,
    load_quality_gate_configuration,
)
from software_agent_team.releases import (
    DEFAULT_LATEST_RELEASE_API_URL,
    ReleaseResolutionError,
    resolve_latest_stable_release,
)
from software_agent_team.run_control import RunPhase
from software_agent_team.runtime_configuration import (
    MODEL_INSPECTION_TIMEOUT_SECONDS,
    OpenClawModelInspection,
    RuntimeConfigurationError,
    RuntimePreflight,
    inspect_openclaw_model,
    inspect_runtime_preflight,
    inspect_sandbox_image,
    materialize_model_check_configuration,
    materialize_run_configuration,
    persist_runtime_preflight,
)
from software_agent_team.runtime_controls import RuntimeControlDecision
from software_agent_team.sandbox_lifecycle import (
    cleanup_run_sandbox_containers,
    cleanup_sat_sandbox_sessions,
)
from software_agent_team.schema_compatibility import (
    CandidateCompatibilityEnvelope,
    PersistedSchemaCompatibilityReport,
    SchemaCompatibilityError,
    inspect_candidate_persisted_state,
    inspect_persisted_schema_compatibility,
)
from software_agent_team.sdk_state_migration import (
    StateMigrationCleanupError,
    migrate_copied_provider_databases,
    preflight_provider_database_copy,
)
from software_agent_team.self_check import (
    TaskModelMetadata,
    TaskResourceAuthorization,
    TaskSelfCheckReport,
    TaskSelfCheckStore,
    render_self_check_report,
)
from software_agent_team.self_check_evaluation import (
    build_plan_execution_report,
    build_task_admission_report,
)
from software_agent_team.teams import (
    AgentCapability,
    ModelRoutingMode,
    ModelSwitchCondition,
    TeamManifest,
    TeamPlan,
    load_team_manifest,
)
from software_agent_team.terminal_input import DEFAULT_TERMINAL_INPUT
from software_agent_team.terminal_metrics import TerminalRunMetrics
from software_agent_team.terminal_presentation import display_text
from software_agent_team.updates import (
    ForegroundUpdateObservation,
    ManagedChangePlan,
    ManagedChangeStatus,
    inspect_task_admission_update,
    plan_managed_change,
    resolve_requested_target,
    validate_current_managed_install,
)
from software_agent_team.user_configuration import (
    UserConfiguration,
    load_user_configuration,
    save_user_configuration,
    user_configuration_path,
)
from software_agent_team.versioning import (
    IdentityStatus,
    ManagedChannel,
    SoftwareVersionReport,
    inspect_software_version,
    installation_record_path,
    render_short_version,
    render_version_report,
)
from software_agent_team.workflow import WorkflowCoordinator, WorkflowOutcome
from software_agent_team.workspace_mounts import (
    WorkspaceMountError,
    prepare_sandbox_skill_mountpoint,
    repair_legacy_openclaw_skill_workspaces,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TEAM_CONFIG = PROJECT_ROOT / "configs/teams.json"
DEFAULT_OPENCLAW_CONFIG = PROJECT_ROOT / "configs/openclaw.example.json5"
DEFAULT_RUN_POLICY = PROJECT_ROOT / "configs/run-policy.json"
DEFAULT_BENCHMARK = PROJECT_ROOT / "benchmarks/task_manager/benchmark.json"
DEFAULT_BENCHMARK_SEED = PROJECT_ROOT / "benchmarks/task_manager/seed"
DEFAULT_PRODUCT_POLICY = PROJECT_ROOT / "configs/product-policy.json"
DEFAULT_PRODUCT_PROFILE = PROJECT_ROOT / "profiles/python/quality.json"
DEFAULT_PRODUCT_SEED = PROJECT_ROOT / "profiles/python/seed"
DEFAULT_STATE_ROOT = user_state_root()
DEFAULT_RUNS_ROOT = DEFAULT_STATE_ROOT / "runs"
DEFAULT_WORKSPACES_ROOT = DEFAULT_STATE_ROOT / "workspaces"
DEFAULT_OPENCLAW_BINARY = PROJECT_ROOT / ".sat" / "openclaw" / "bin" / "openclaw"
EVALUATION_ITERATION_LIMIT = 2
# Finite product-path loop and repair bounds. These stop unbounded Planning or
# execution correction spend; they are not Agent, call, token, or iteration
# ceilings. The approved TeamPlan remains the authority for team size and the
# model-proposed iteration_limit. Callers may override any of these values,
# including restoring None for an unbounded loop.
PRODUCT_MAX_CLARIFICATION_ROUNDS = 3
PRODUCT_MAX_PROPOSAL_REVISIONS = 3
PRODUCT_RESPONSE_REPAIR_LIMIT = 2
PRODUCT_ARTIFACT_REPAIR_LIMIT = 1


@dataclass(frozen=True)
class _RuntimeLaunchOptions:
    """Resolved machine and provider inputs shared by runtime launchers."""

    source_repository: Path
    base_ref: str
    teams: Path
    openclaw: Path
    policy: Path
    quality_manifest: Path
    runs_root: Path
    workspaces_root: Path
    openclaw_binary: Path
    openclaw_state_dir: Path
    process_leases_root: Path
    sandbox_binary: str
    model: str
    input_cost_per_million_usd: Decimal | None
    output_cost_per_million_usd: Decimal | None
    cache_pricing: CachePricing | None = field(default=None, kw_only=True)
    model_runtime_profile: ModelRuntimeProfile | None = field(
        default=None,
        kw_only=True,
    )


@dataclass(frozen=True)
class _WorkflowLaunchOptions(_RuntimeLaunchOptions):
    """Compatibility-only options for a fixed evaluation workflow."""

    team_id: str
    stage_timeout_seconds: int | None
    artifact_repair_limit: int
    iteration_limit: int
    verification_concurrency: int
    progress_handler: ProgressHandler | None = None


@dataclass(frozen=True)
class _AdaptiveWorkflowLaunchOptions(_RuntimeLaunchOptions):
    """Resolved inputs for one user-approved dynamic workflow."""

    artifact_repair_limit: int | None = PRODUCT_ARTIFACT_REPAIR_LIMIT
    progress_handler: ProgressHandler | None = None
    budget_ledger: AgentBudgetLedger | None = None
    run_deadline_at: datetime | None = None


@dataclass(frozen=True)
class _RuntimeBoundary:
    """One frozen sandbox, runtime setup callback, and quality-gate factory."""

    configuration: QualityGateConfiguration
    manifest: TeamManifest
    executor: OpenClawSubprocessExecutor
    runtime_setup: Callable[[GitWorkspace, Path], None]
    quality_gate_factory: Callable[
        [Path, Path, ProgressDraftHandler],
        QualityGateRunner,
    ]


def _print_configuration(configuration: UserConfiguration, path: Path) -> None:
    print(f"configuration: {path}")
    print(f"model routing: {configuration.routing_mode.value}")
    print(f"default model profile: {configuration.default_model_profile_id}")
    print("model profiles:")
    print(
        "Input rates apply to uncached input; "
        "cache reads and writes are priced separately."
    )
    for profile in configuration.model_profiles:
        capabilities = ", ".join(item.value for item in profile.capabilities)
        pricing = (
            "pricing not configured"
            if profile.input_cost_per_million_usd is None
            else (
                f"${profile.input_cost_per_million_usd} input / "
                f"${profile.output_cost_per_million_usd} output per million tokens "
                f"({profile.pricing_source.value})"
            )
        )
        context = (
            "context length unknown"
            if profile.context_window_tokens is None
            else (
                f"{profile.context_window_tokens} context tokens "
                f"({profile.context_source.value})"
            )
        )
        cache = profile.cache_pricing
        pricing += (
            "; cache pricing unknown"
            if cache is None
            else f"; cache ${cache.read_cost_per_million_usd} read / "
            f"${cache.write_cost_per_million_usd} write per million "
            f"({cache.source.value})"
        )
        default = (
            " [default]" if profile.id == configuration.default_model_profile_id else ""
        )
        print(
            f"  - {profile.id}{default}: {profile.model}; priority "
            f"{profile.priority}; {capabilities}; {pricing}; {context}"
        )
        runtime = profile.runtime_profile
        transport = "OpenClaw native" if runtime.api is None else runtime.api.value
        endpoint = runtime.base_url or "OpenClaw-managed"
        print(
            f"    runtime: {transport}; {runtime.endpoint_kind.value}; "
            f"{endpoint}; profile {profile.runtime_profile_sha256[:12]}"
        )
        if runtime.credential_env is not None:
            print(f"    credential reference: env:{runtime.credential_env}")
    if configuration.capability_profile_overrides:
        print("capability routes:")
        for capability, profile_id in sorted(
            configuration.capability_profile_overrides.items(),
            key=lambda item: item[0].value,
        ):
            print(f"  - {capability.value}: {profile_id}")
    if configuration.stage_profile_overrides:
        print("stage routes:")
        for stage_id, profile_id in sorted(
            configuration.stage_profile_overrides.items()
        ):
            print(f"  - {stage_id}: {profile_id}")
    switches = ", ".join(
        condition.value for condition in configuration.authorized_switch_conditions
    )
    print(f"authorized model switches: {switches or 'none'}")
    print(f"maximum concurrent Agents: {configuration.max_concurrency}")
    print(f"progress visibility: {configuration.progress_visibility}")
    print(f"progress display: {configuration.progress_display}")
    print(f"progress color: {configuration.progress_color}")


def _load_user_configuration(path: Path | None = None) -> UserConfiguration | None:
    """Load defaults while making one-way configuration migration visible."""

    return load_user_configuration(
        path,
        on_migration=lambda message: print(f"configuration migration: {message}"),
    )


def _timeout_flag(args: argparse.Namespace) -> tuple[bool, int | None]:
    """Resolve new and deprecated timeout flags without parallel semantics."""

    if args.use_role_timeouts:
        return True, None
    if args.stage_timeout_seconds is not None:
        return True, args.stage_timeout_seconds
    if args.deprecated_agent_timeout_seconds is not None:
        print(
            "warning: --agent-timeout-seconds is deprecated; it now means one "
            "invocation timeout applied independently to a bounded response "
            "correction. Use "
            "--stage-timeout-seconds instead."
        )
        return True, args.deprecated_agent_timeout_seconds
    return False, None


def _prompt_value(label: str, current: object | None = None) -> str:
    suffix = "" if current is None else f" [{current}]"
    response = DEFAULT_TERMINAL_INPUT.read_line(f"{label}{suffix}: ").strip()
    if response:
        return response
    if current is None:
        raise ValueError(f"{label} is required")
    return str(current)


def _prompt_product_text(
    prompt: str,
    *,
    label: str,
    required: bool = False,
    maximum_length: int | None = None,
    multiline: bool = True,
) -> str:
    """Read editable product text without discarding a failed validation draft."""

    def validate(value: str) -> str | None:
        response = value.strip()
        try:
            response.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            return f"Invalid terminal text in {label}; please edit it."
        if required and not response:
            return f"{label.capitalize()} must not be blank; please edit it."
        if maximum_length is not None and len(response) > maximum_length:
            return (
                f"{label.capitalize()} must be at most {maximum_length} "
                "characters; please shorten it."
            )
        return None

    reader = (
        DEFAULT_TERMINAL_INPUT.read_text
        if multiline
        else DEFAULT_TERMINAL_INPUT.read_line
    )
    return reader(prompt, validate=validate).strip()


def _read_short(prompt: str) -> str:
    """Read one editable decision or scalar value."""

    return DEFAULT_TERMINAL_INPUT.read_line(prompt)


def _read_natural_text(prompt: str) -> str:
    """Read one editable multiline natural-language answer."""

    return DEFAULT_TERMINAL_INPUT.read_text(prompt).strip()


def _prompt_nonnegative_decimal(label: str) -> Decimal:
    """Read one explicit finite USD price without treating blank as zero."""

    while True:
        raw = _read_short(f"{label}: ").strip()
        try:
            value = Decimal(raw)
        except Exception:
            print("Enter a non-negative decimal amount in USD.")
            continue
        if not value.is_finite() or value < 0:
            print("Enter a finite non-negative USD amount.")
            continue
        return value


def _prompt_task_cost_ceiling() -> Decimal:
    """Ask for the one user-owned aggregate budget before any model call."""

    print("\nTask model budget")
    print("  This is a maximum authorized spend, not a predicted final cost.")
    print("  $5.00 is a starting suggestion for a small project; change it freely.")
    while True:
        raw = _read_short(
            "Maximum total model spend for this task (USD) [5.00]: "
        ).strip()
        if not raw:
            return Decimal("5.00")
        try:
            value = Decimal(raw)
        except Exception:
            print("Enter a non-negative decimal amount in USD.")
            continue
        if value.is_finite() and value >= 0:
            return value
        print("Enter a finite non-negative USD amount.")


def _prompt_optional_run_deadline() -> int | None:
    """Ask whether a real whole-run deadline exists; default to none."""

    print("\nWhole-run deadline")
    print("  No deadline is recommended unless you have an actual time limit.")
    if not _prompt_yes_no("Set a deadline for this task?", default=False):
        return None
    while True:
        raw = _read_short("Maximum whole-run time in minutes [120]: ").strip() or "120"
        if raw.isdecimal() and 1 <= int(raw) <= 525_600:
            return int(raw) * 60
        print("Enter a whole number of minutes between 1 and 525600.")


def _collect_task_resource_authorization(
    configuration: UserConfiguration,
    *,
    authorized_at: datetime | None = None,
) -> TaskResourceAuthorization | None:
    """Freeze known model facts and explicit cost/deadline authority for one task."""

    when = (authorized_at or datetime.now(UTC)).astimezone(UTC)
    snapshots: list[TaskModelMetadata] = []
    print("\nModels available to this task")
    for profile in configuration.model_profiles:
        if (
            profile.input_cost_per_million_usd is None
            or profile.output_cost_per_million_usd is None
            or profile.pricing_source is None
            or profile.cache_pricing is None
            or profile.context_window_tokens is None
            or profile.context_source is None
        ):
            raise RuntimeConfigurationError(
                f"model metadata is incomplete for profile {profile.id}; "
                "run task self-check remediation before Planning"
            )
        print(
            f"  - {profile.id}: {profile.model}; "
            f"${profile.input_cost_per_million_usd} input / "
            f"${profile.output_cost_per_million_usd} output per million tokens "
            f"({profile.pricing_source.value}); "
            f"${profile.cache_pricing.read_cost_per_million_usd} cache read / "
            f"${profile.cache_pricing.write_cost_per_million_usd} cache write "
            f"per million tokens ({profile.cache_pricing.source.value}); "
            f"context {profile.context_window_tokens} "
            f"({profile.context_source.value})"
        )
        snapshots.append(
            TaskModelMetadata(
                profile_id=profile.id,
                model=profile.model,
                input_cost_per_million_usd=(profile.input_cost_per_million_usd),
                output_cost_per_million_usd=(profile.output_cost_per_million_usd),
                pricing_source=profile.pricing_source,
                context_window_tokens=profile.context_window_tokens,
                context_source=profile.context_source,
                observed_at=when,
                cache_pricing=profile.cache_pricing,
            )
        )
    maximum_cost = _prompt_task_cost_ceiling()
    deadline = _prompt_optional_run_deadline()
    print("\nTask resource authorization")
    print(f"  Total model-spend ceiling: ${maximum_cost}")
    print(
        "  Whole-run deadline: "
        + (f"{deadline} seconds" if deadline is not None else "none")
    )
    print("  Call count, token count, Agent count, and iteration count are telemetry,")
    print("  not separate limits for this ordinary product task.")
    print("  SAT stops new calls after recorded estimated spend reaches this ceiling;")
    print("  an absolute billing cap requires a provider-side spending or quota limit.")
    if not _prompt_yes_no(
        "Authorize these model routes and task limits?",
        default=False,
    ):
        print("Build cancelled; no model request was made.")
        return None
    return TaskResourceAuthorization(
        maximum_estimated_cost_usd=maximum_cost,
        run_deadline_seconds=deadline,
        model_metadata=tuple(snapshots),
        authorized_at=when,
    )


def _prompt_context_window(model: str) -> int:
    """Ask only when the local runtime cannot discover model context length."""

    while True:
        raw = _read_short(
            f"Context-window tokens for {model} (provider-documented value): "
        ).strip()
        if raw.isdecimal() and int(raw) >= 1:
            return int(raw)
        print("Enter a positive integer.")


def _complete_model_metadata(
    configuration: UserConfiguration,
    inspections: Sequence[OpenClawModelInspection],
    *,
    offer_price_change: bool,
    observed_at: datetime | None = None,
) -> UserConfiguration:
    """Discover model metadata first, then ask only for unknowns or overrides."""

    when = (observed_at or datetime.now(UTC)).astimezone(UTC)
    by_model = {inspection.model: inspection for inspection in inspections}
    if len(by_model) != len(inspections):
        raise RuntimeConfigurationError("model metadata inspections are not unique")
    expected = {profile.model for profile in configuration.model_profiles}
    if set(by_model) != expected:
        raise RuntimeConfigurationError(
            "model metadata inspections do not cover the configured profiles"
        )

    profiles: list[ModelProfile] = []
    for profile in configuration.model_profiles:
        inspection = by_model[profile.model]
        if not inspection.available:
            profiles.append(profile)
            continue
        updates: dict[str, object] = {}
        print(f"\nModel metadata: {profile.id} ({profile.model})")

        if inspection.context_window_tokens is not None:
            context = inspection.context_window_tokens
            updates.update(
                context_window_tokens=context,
                context_source=ModelMetadataSource.RUNTIME_CATALOG,
                context_observed_at=when,
            )
            print(f"  Context: {context} tokens (runtime catalog)")
        elif profile.context_window_tokens is not None:
            print(
                f"  Context: {profile.context_window_tokens} tokens "
                f"({profile.context_source.value})"
            )
        else:
            print("  Context: not available from the runtime catalog")
            context = _prompt_context_window(profile.model)
            updates.update(
                context_window_tokens=context,
                context_source=ModelMetadataSource.USER_SUPPLIED,
                context_observed_at=when,
            )

        discovered_prices = (
            inspection.input_cost_per_million_usd,
            inspection.output_cost_per_million_usd,
        )
        saved_prices = (
            profile.input_cost_per_million_usd,
            profile.output_cost_per_million_usd,
        )
        use_discovered = all(
            value is not None for value in discovered_prices
        ) and profile.pricing_source not in {
            ModelMetadataSource.USER_SUPPLIED,
            ModelMetadataSource.CONFIRMED_ZERO,
        }
        if use_discovered:
            input_price, output_price = discovered_prices
            assert input_price is not None and output_price is not None
            print(
                "  Discovered price: "
                f"${input_price} input / ${output_price} output per million tokens"
            )
            change_prices = offer_price_change and not _prompt_yes_no(
                "Use the runtime-catalog prices for this model?",
                default=True,
            )
            if not change_prices:
                updates.update(
                    input_cost_per_million_usd=input_price,
                    output_cost_per_million_usd=output_price,
                    pricing_source=ModelMetadataSource.RUNTIME_CATALOG,
                    pricing_observed_at=when,
                )
                profiles.append(
                    ModelProfile.model_validate(
                        {**profile.model_dump(mode="json"), **updates}
                    )
                )
                continue
        elif all(value is not None for value in saved_prices):
            input_price, output_price = saved_prices
            assert input_price is not None and output_price is not None
            print(
                "  Saved price: "
                f"${input_price} input / ${output_price} output per million tokens "
                f"({profile.pricing_source.value})"
            )
            change_prices = offer_price_change and _prompt_yes_no(
                "Change these saved prices?",
                default=False,
            )
            if not change_prices:
                profiles.append(
                    ModelProfile.model_validate(
                        {**profile.model_dump(mode="json"), **updates}
                    )
                )
                continue
        else:
            print("  Price: not available from the runtime catalog")

        input_price = _prompt_nonnegative_decimal(
            "Input price per million tokens (USD)"
        )
        output_price = _prompt_nonnegative_decimal(
            "Output price per million tokens (USD)"
        )
        source = (
            ModelMetadataSource.CONFIRMED_ZERO
            if input_price == 0 and output_price == 0
            else ModelMetadataSource.USER_SUPPLIED
        )
        if source is ModelMetadataSource.CONFIRMED_ZERO and not _prompt_yes_no(
            "Confirm that this model route costs $0 for both input and output?",
            default=False,
        ):
            raise RuntimeConfigurationError("zero-price confirmation was declined")
        updates.update(
            input_cost_per_million_usd=input_price,
            output_cost_per_million_usd=output_price,
            pricing_source=source,
            pricing_observed_at=when,
        )
        profiles.append(
            ModelProfile.model_validate({**profile.model_dump(mode="json"), **updates})
        )

    complete_profiles = []
    for profile in profiles:
        discovered = by_model[profile.model].cache_pricing
        cache_prices = (
            profile.cache_pricing
            if profile.cache_pricing is not None
            and profile.cache_pricing.source
            in {
                ModelMetadataSource.USER_SUPPLIED,
                ModelMetadataSource.CONFIRMED_ZERO,
            }
            else discovered or profile.cache_pricing
        )
        if cache_prices is not None:
            print(
                f"  {profile.model} cache price: "
                f"${cache_prices.read_cost_per_million_usd} read / "
                f"${cache_prices.write_cost_per_million_usd} write per million tokens "
                f"({cache_prices.source.value})"
            )
            change = offer_price_change and _prompt_yes_no(
                "Change these cache prices?",
                default=False,
            )
        else:
            print(
                f"  {profile.model}: cache prices are unknown; "
                "they are not assumed free."
            )
            change = True
        if change:
            read_price = _prompt_nonnegative_decimal(
                "Cache read input price per million tokens (USD)"
            )
            write_price = _prompt_nonnegative_decimal(
                "Cache write input price per million tokens "
                "(USD; 0 if not separately billed)"
            )
            source = ModelMetadataSource.USER_SUPPLIED
            if read_price == 0 and write_price == 0:
                if not _prompt_yes_no(
                    "Confirm that both cache input buckets cost $0?", default=False
                ):
                    raise RuntimeConfigurationError(
                        "zero-cache-price confirmation was declined"
                    )
                source = ModelMetadataSource.CONFIRMED_ZERO
            cache_prices = CachePricing(
                read_cost_per_million_usd=read_price,
                write_cost_per_million_usd=write_price,
                source=source,
                observed_at=when,
            )
        complete_profiles.append(
            profile.model_copy(update={"cache_pricing": cache_prices})
        )

    return UserConfiguration.model_validate(
        {
            **configuration.model_dump(mode="json"),
            "model_profiles": tuple(complete_profiles),
        }
    )


def _split_configuration_assignment(value: str, *, label: str) -> tuple[str, str]:
    left, separator, right = value.partition("=")
    if (
        not separator
        or not left
        or not right
        or left != left.strip()
        or right != right.strip()
    ):
        raise ValueError(f"{label} must use NAME=VALUE")
    return left, right


def _replace_profile(
    profiles: list[ModelProfile],
    profile_id: str,
    **updates: object,
) -> None:
    for index, profile in enumerate(profiles):
        if profile.id == profile_id:
            profiles[index] = ModelProfile.model_validate(
                {**profile.model_dump(mode="json"), **updates}
            )
            return
    raise ValueError(f"unknown model profile: {profile_id}")


def _configuration_assignment_map(
    values: Sequence[str],
    *,
    label: str,
) -> dict[str, str]:
    """Parse repeatable profile assignments without last-write ambiguity."""

    assignments: dict[str, str] = {}
    for value in values:
        profile_id, assigned = _split_configuration_assignment(value, label=label)
        if profile_id in assignments:
            raise ValueError(f"{label} repeats profile {profile_id}")
        assignments[profile_id] = assigned
    return assignments


def _configuration_bool(value: str, *, label: str) -> bool:
    normalized = value.casefold()
    if normalized == "true":
        return True
    if normalized == "false":
        return False
    raise ValueError(f"{label} requires true or false")


def _apply_runtime_profile_arguments(
    profiles: list[ModelProfile],
    *,
    args: argparse.Namespace,
) -> None:
    """Apply transport-neutral provider fields to existing model profiles."""

    raw_fields = {
        "api": (args.profile_api, "--profile-api"),
        "endpoint_kind": (
            args.profile_endpoint_kind,
            "--profile-endpoint-kind",
        ),
        "base_url": (args.profile_base_url, "--profile-base-url"),
        "native_model_id": (
            args.profile_native_model_id,
            "--profile-native-model-id",
        ),
        "credential_env": (
            args.profile_credential_env,
            "--profile-credential-env",
        ),
        "context_window_tokens": (
            args.profile_context_window_tokens,
            "--profile-context-window-tokens",
        ),
        "max_output_tokens": (
            args.profile_max_output_tokens,
            "--profile-max-output-tokens",
        ),
        "input_modalities": (
            args.profile_input_modalities,
            "--profile-input-modalities",
        ),
        "supports_tools": (
            args.profile_supports_tools,
            "--profile-supports-tools",
        ),
        "provider_request_timeout_seconds": (
            args.profile_request_timeout_seconds,
            "--profile-request-timeout-seconds",
        ),
    }
    parsed = {
        field: _configuration_assignment_map(values, label=label)
        for field, (values, label) in raw_fields.items()
    }
    touched = {profile_id for values in parsed.values() for profile_id in values}
    known = {profile.id for profile in profiles}
    if unknown := touched - known:
        raise ValueError(
            "runtime profile fields reference unknown profiles: "
            + ", ".join(sorted(unknown))
        )

    for profile_id in sorted(touched):
        profile = next(item for item in profiles if item.id == profile_id)
        current = profile.runtime_profile
        values: dict[str, object] = current.model_dump(mode="json")
        if "api" in parsed and profile_id in parsed["api"]:
            values["api"] = ModelApi(parsed["api"][profile_id]).value
        if profile_id in parsed["endpoint_kind"]:
            values["endpoint_kind"] = ModelEndpointKind(
                parsed["endpoint_kind"][profile_id]
            ).value
        if profile_id in parsed["base_url"]:
            values["base_url"] = parsed["base_url"][profile_id]
        if profile_id in parsed["native_model_id"]:
            values["native_model_id"] = parsed["native_model_id"][profile_id]
        if profile_id in parsed["context_window_tokens"]:
            raw_context = parsed["context_window_tokens"][profile_id]
            if not raw_context.isdecimal() or int(raw_context) < 1:
                raise ValueError(
                    "--profile-context-window-tokens requires a positive integer"
                )
            values["context_window_tokens"] = int(raw_context)
        if profile_id in parsed["max_output_tokens"]:
            raw_maximum = parsed["max_output_tokens"][profile_id]
            if not raw_maximum.isdecimal() or int(raw_maximum) < 1:
                raise ValueError(
                    "--profile-max-output-tokens requires a positive integer"
                )
            values["max_output_tokens"] = int(raw_maximum)
        if profile_id in parsed["provider_request_timeout_seconds"]:
            raw_timeout = parsed["provider_request_timeout_seconds"][profile_id]
            if not raw_timeout.isdecimal() or int(raw_timeout) < 1:
                raise ValueError(
                    "--profile-request-timeout-seconds requires a positive integer"
                )
            values["provider_request_timeout_seconds"] = int(raw_timeout)
        if profile_id in parsed["input_modalities"]:
            modalities = tuple(
                item.strip()
                for item in parsed["input_modalities"][profile_id].split(",")
                if item.strip()
            )
            if not modalities:
                raise ValueError(
                    "--profile-input-modalities requires at least one modality"
                )
            values["input_modalities"] = modalities
        if profile_id in parsed["supports_tools"]:
            values["supports_tools"] = _configuration_bool(
                parsed["supports_tools"][profile_id],
                label="--profile-supports-tools",
            )

        endpoint_kind = ModelEndpointKind(values["endpoint_kind"])
        if endpoint_kind is ModelEndpointKind.OPENCLAW_NATIVE:
            raise ValueError(
                "runtime profile flags configure remote or local endpoints; "
                "omit them for an OpenClaw-native route"
            )
        values["source"] = ModelRuntimeProfileSource.USER_SUPPLIED.value
        if profile_id in parsed["credential_env"]:
            values["credential_source"] = CredentialSource.ENVIRONMENT.value
            values["credential_env"] = parsed["credential_env"][profile_id]
        elif endpoint_kind is ModelEndpointKind.LOCAL:
            values["credential_source"] = CredentialSource.NONE.value
            values["credential_env"] = None
        elif values.get("credential_source") != CredentialSource.ENVIRONMENT.value:
            raise ValueError(f"profile {profile_id} requires --profile-credential-env")
        if values.get("supports_tools") is not True:
            raise ValueError(
                f"profile {profile_id} must explicitly declare tool support"
            )
        if values.get("api") is None:
            raise ValueError(f"profile {profile_id} requires --profile-api")
        api = ModelApi(values["api"])
        values["artifact_submission_policy"] = (
            ArtifactSubmissionPolicy.OPENAI_REQUIRED.value
            if api
            in {
                ModelApi.OPENAI_COMPLETIONS,
                ModelApi.OPENAI_RESPONSES,
                ModelApi.AZURE_OPENAI_RESPONSES,
            }
            else ArtifactSubmissionPolicy.RUNTIME_DEFAULT.value
        )
        runtime_profile = ModelRuntimeProfile.model_validate(values)
        profile_updates: dict[str, object] = {
            "runtime_profile": runtime_profile.model_dump(mode="json")
        }
        if profile_id in parsed["context_window_tokens"]:
            profile_updates.update(
                context_window_tokens=runtime_profile.context_window_tokens,
                context_source=ModelMetadataSource.USER_SUPPLIED,
                context_observed_at=datetime.now(UTC),
            )
        _replace_profile(profiles, profile_id, **profile_updates)


def _configured_model_fields(
    *,
    current: UserConfiguration | None,
    model: str,
    input_cost: Decimal | None,
    output_cost: Decimal | None,
    args: argparse.Namespace,
) -> dict[str, object]:
    """Apply advanced profile flags without retaining duplicate scalar models."""

    preserve = current is not None and model == current.model
    if preserve:
        profiles = list(current.model_profiles)
        default_profile_id = current.default_model_profile_id
        routing_mode = current.routing_mode
        capability_overrides = dict(current.capability_profile_overrides)
        stage_overrides = dict(current.stage_profile_overrides)
        switch_conditions = current.authorized_switch_conditions
        _replace_profile(
            profiles,
            default_profile_id,
            input_cost_per_million_usd=input_cost,
            output_cost_per_million_usd=output_cost,
            pricing_source=(
                None
                if input_cost is None
                else ModelMetadataSource.CONFIRMED_ZERO
                if input_cost == 0 and output_cost == 0
                else ModelMetadataSource.USER_SUPPLIED
            ),
            pricing_observed_at=(None if input_cost is None else datetime.now(UTC)),
        )
    else:
        profiles = [
            ModelProfile(
                id="default",
                model=model,
                capabilities=tuple(AgentCapability),
                input_cost_per_million_usd=input_cost,
                output_cost_per_million_usd=output_cost,
                pricing_source=(
                    None
                    if input_cost is None
                    else ModelMetadataSource.CONFIRMED_ZERO
                    if input_cost == 0 and output_cost == 0
                    else ModelMetadataSource.USER_SUPPLIED
                ),
                pricing_observed_at=(None if input_cost is None else datetime.now(UTC)),
            )
        ]
        default_profile_id = "default"
        routing_mode = ModelRoutingMode.STRICT
        capability_overrides = {}
        stage_overrides = {}
        switch_conditions = ()

    if args.clear_model_routing:
        default = next(
            profile for profile in profiles if profile.id == default_profile_id
        )
        profiles = [
            ModelProfile.model_validate(
                {
                    **default.model_dump(mode="json"),
                    "capabilities": tuple(AgentCapability),
                }
            )
        ]
        capability_overrides = {}
        stage_overrides = {}
        switch_conditions = ()
        routing_mode = ModelRoutingMode.STRICT

    existing_ids = {profile.id for profile in profiles}
    for value in args.add_model_profile:
        profile_id, profile_model = _split_configuration_assignment(
            value,
            label="--add-model-profile",
        )
        if profile_id in existing_ids:
            raise ValueError(f"model profile already exists: {profile_id}")
        profiles.append(
            ModelProfile(
                id=profile_id,
                model=profile_model,
                capabilities=tuple(AgentCapability),
            )
        )
        existing_ids.add(profile_id)

    for profile_id in args.remove_model_profile:
        if profile_id == default_profile_id:
            raise ValueError("cannot remove the default model profile")
        if profile_id not in existing_ids:
            raise ValueError(f"unknown model profile: {profile_id}")
        profiles = [profile for profile in profiles if profile.id != profile_id]
        existing_ids.remove(profile_id)
        capability_overrides = {
            capability: selected
            for capability, selected in capability_overrides.items()
            if selected != profile_id
        }
        stage_overrides = {
            stage: selected
            for stage, selected in stage_overrides.items()
            if selected != profile_id
        }

    _apply_runtime_profile_arguments(profiles, args=args)

    for value in args.profile_capabilities:
        profile_id, raw_capabilities = _split_configuration_assignment(
            value,
            label="--profile-capabilities",
        )
        try:
            capabilities = tuple(
                AgentCapability(item.strip())
                for item in raw_capabilities.split(",")
                if item.strip()
            )
        except ValueError as error:
            raise ValueError(
                f"unknown Agent capability in --profile-capabilities: {value}"
            ) from error
        if not capabilities:
            raise ValueError("--profile-capabilities requires at least one capability")
        _replace_profile(profiles, profile_id, capabilities=capabilities)

    for value in args.profile_priority:
        profile_id, raw_priority = _split_configuration_assignment(
            value,
            label="--profile-priority",
        )
        if not raw_priority.isdigit():
            raise ValueError("--profile-priority requires a positive integer")
        _replace_profile(profiles, profile_id, priority=int(raw_priority))

    for value in args.profile_pricing:
        profile_id, raw_prices = _split_configuration_assignment(
            value,
            label="--profile-pricing",
        )
        parts = [part.strip() for part in raw_prices.split(",")]
        if len(parts) != 2:
            raise ValueError("--profile-pricing requires INPUT,OUTPUT")
        try:
            profile_input, profile_output = (Decimal(part) for part in parts)
        except Exception as error:
            raise ValueError("--profile-pricing requires decimal prices") from error
        _replace_profile(
            profiles,
            profile_id,
            input_cost_per_million_usd=profile_input,
            output_cost_per_million_usd=profile_output,
            pricing_source=(
                ModelMetadataSource.CONFIRMED_ZERO
                if profile_input == 0 and profile_output == 0
                else ModelMetadataSource.USER_SUPPLIED
            ),
            pricing_observed_at=datetime.now(UTC),
        )

    for value in args.profile_cache_pricing:
        profile_id, raw_prices = _split_configuration_assignment(
            value,
            label="--profile-cache-pricing",
        )
        parts = raw_prices.split(",")
        if len(parts) != 2:
            raise ValueError("--profile-cache-pricing requires READ,WRITE")
        try:
            read_price, write_price = (Decimal(part.strip()) for part in parts)
            cache = CachePricing(
                read_cost_per_million_usd=read_price,
                write_cost_per_million_usd=write_price,
                source=(
                    ModelMetadataSource.CONFIRMED_ZERO
                    if read_price == write_price == 0
                    else ModelMetadataSource.USER_SUPPLIED
                ),
                observed_at=datetime.now(UTC),
            )
        except (ValueError, ArithmeticError) as error:
            raise ValueError(
                "--profile-cache-pricing requires finite non-negative rates"
            ) from error
        _replace_profile(profiles, profile_id, cache_pricing=cache)

    if args.default_model_profile is not None:
        default_profile_id = args.default_model_profile
    if args.routing_mode is not None:
        routing_mode = ModelRoutingMode(args.routing_mode)

    for capability_name in args.clear_capability_route:
        capability_overrides.pop(AgentCapability(capability_name), None)
    for value in args.route_capability:
        capability_name, profile_id = _split_configuration_assignment(
            value,
            label="--route-capability",
        )
        capability_overrides[AgentCapability(capability_name)] = profile_id
    for stage_id in args.clear_stage_route:
        stage_overrides.pop(stage_id, None)
    for value in args.route_stage:
        stage_id, profile_id = _split_configuration_assignment(
            value,
            label="--route-stage",
        )
        stage_overrides[stage_id] = profile_id

    if args.allow_provider_switch:
        switch_conditions = (ModelSwitchCondition.PROVIDER_FAILURE,)
    elif args.disable_provider_switch:
        switch_conditions = ()

    return {
        "model_profiles": tuple(profiles),
        "default_model_profile_id": default_profile_id,
        "routing_mode": routing_mode,
        "capability_profile_overrides": capability_overrides,
        "stage_profile_overrides": stage_overrides,
        "authorized_switch_conditions": switch_conditions,
    }


def _configure(args: argparse.Namespace) -> int:
    """Create or replace non-secret user run defaults."""

    path = user_configuration_path()
    current = _load_user_configuration(path)
    supplied = (
        any(
            value is not None
            for value in (
                args.model,
                args.input_cost_per_million_usd,
                args.output_cost_per_million_usd,
                args.max_concurrency,
                args.progress_visibility,
                args.progress_display,
                args.progress_color,
            )
        )
        or any(
            (
                args.add_model_profile,
                args.remove_model_profile,
                args.profile_capabilities,
                args.profile_priority,
                args.profile_pricing,
                args.profile_cache_pricing,
                args.profile_api,
                args.profile_endpoint_kind,
                args.profile_base_url,
                args.profile_native_model_id,
                args.profile_credential_env,
                args.profile_context_window_tokens,
                args.profile_max_output_tokens,
                args.profile_input_modalities,
                args.profile_supports_tools,
                args.profile_request_timeout_seconds,
                args.route_capability,
                args.clear_capability_route,
                args.route_stage,
                args.clear_stage_route,
            )
        )
        or any(
            value is not None
            for value in (
                args.default_model_profile,
                args.routing_mode,
            )
        )
        or args.allow_provider_switch
        or args.disable_provider_switch
        or args.clear_model_routing
    )
    if args.show:
        if supplied:
            raise ValueError("--show cannot be combined with configuration values")
        if current is None:
            print(f"configuration: not configured ({path})")
            print("next: run sat in an interactive terminal")
        else:
            _print_configuration(current, path)
            print("next: enter a project parent directory and run sat")
        return 0

    interactive = not args.non_interactive and sys.stdin.isatty() and not supplied
    if not interactive and not supplied:
        raise ValueError(
            "interactive configuration requires a terminal; supply configuration "
            "flags or use --show"
        )
    state_paths = ProductStatePaths.below(user_state_root())
    ensure_product_state(state_paths)
    openclaw_config = state_paths.openclaw / "openclaw.json"
    _validate_optional_openclaw_configuration(openclaw_config)
    state_context = (
        _staged_openclaw_state(state_paths.openclaw)
        if interactive
        else nullcontext((state_paths.openclaw, openclaw_config))
    )
    provider_setup_changed = False
    with state_context as (candidate_state, candidate_config):
        if interactive:
            print("SAT uses its own isolated OpenClaw runtime and provider state.")
            print("Existing OpenClaw installations and configuration are never used.")
            provider_setup_changed = _prompt_yes_no(
                "Open SAT's isolated OpenClaw provider setup now?",
                default=not openclaw_config.is_file(),
            )
            if provider_setup_changed:
                _run_openclaw_configuration(
                    DEFAULT_OPENCLAW_BINARY,
                    state_dir=candidate_state,
                    config_path=candidate_config,
                )
            discovered_model = _discover_openclaw_default_model(
                DEFAULT_OPENCLAW_BINARY,
                state_dir=candidate_state,
                config_path=candidate_config,
            )
            if discovered_model is not None:
                print(f"OpenClaw default model detected: {discovered_model}")
            print("Press Enter to keep a value shown in brackets.")
            default_model = current.model if current is not None else discovered_model
            model = _prompt_value("OpenClaw model reference", default_model)
            same_model = current is not None and model == current.model
            input_cost = current.input_cost_per_million_usd if same_model else None
            output_cost = current.output_cost_per_million_usd if same_model else None
            concurrency = current.max_concurrency if current is not None else 2
            progress_visibility = (
                current.progress_visibility if current is not None else "standard"
            )
            progress_display = (
                current.progress_display if current is not None else "auto"
            )
            progress_color = current.progress_color if current is not None else "auto"
        else:
            model = (
                args.model
                if args.model is not None
                else current.model
                if current
                else None
            )
            price_flags = (
                args.input_cost_per_million_usd is not None,
                args.output_cost_per_million_usd is not None,
            )
            if price_flags[0] != price_flags[1]:
                raise ValueError(
                    "input and output price flags must be supplied together"
                )
            model_changed = (
                current is not None
                and args.model is not None
                and model != current.model
            )
            if all(price_flags):
                input_cost = args.input_cost_per_million_usd
                output_cost = args.output_cost_per_million_usd
            elif current is not None and not model_changed:
                input_cost = current.input_cost_per_million_usd
                output_cost = current.output_cost_per_million_usd
            else:
                input_cost = None
                output_cost = None
            concurrency = (
                args.max_concurrency
                if args.max_concurrency is not None
                else current.max_concurrency
                if current
                else 2
            )
            progress_visibility = (
                args.progress_visibility
                if args.progress_visibility is not None
                else current.progress_visibility
                if current
                else "standard"
            )
            progress_display = (
                args.progress_display
                if args.progress_display is not None
                else current.progress_display
                if current
                else "auto"
            )
            progress_color = (
                args.progress_color
                if args.progress_color is not None
                else current.progress_color
                if current
                else "auto"
            )
            if model is None:
                raise ValueError(
                    "first-time non-interactive configuration requires --model"
                )

        model_fields = _configured_model_fields(
            current=current,
            model=model,
            input_cost=input_cost,
            output_cost=output_cost,
            args=args,
        )
        configuration = UserConfiguration(
            **model_fields,
            max_concurrency=concurrency,
            progress_visibility=progress_visibility,
            progress_display=progress_display,
            progress_color=progress_color,
        )
        configuration = _bind_private_runtime_profiles(
            configuration,
            config_path=candidate_config,
            refresh_private_configuration=provider_setup_changed,
        )
        inspections = _inspect_model_configuration(
            configuration,
            state_dir=candidate_state,
            config_path=candidate_config,
        )
        configuration = (
            _complete_model_metadata(
                configuration,
                inspections,
                offer_price_change=True,
            )
            if interactive
            else _merge_discovered_model_metadata(configuration, inspections)
        )
        _commit_configuration_transaction(
            configuration,
            user_path=path,
            live_openclaw_state=state_paths.openclaw,
            staged_openclaw_state=(candidate_state if provider_setup_changed else None),
        )
    print("configuration saved: local routes validated; live check not run")
    _print_configuration(configuration, path)
    print("provider credentials: not stored by SAT")
    print("next: enter a project parent directory and run sat")
    return 0


def _load_json_model[ModelT: BaseModel](path: Path, model: type[ModelT]) -> ModelT:
    """Read a JSON file and validate it as a Pydantic model."""

    payload = json.loads(path.read_text(encoding="utf-8"))
    return model.model_validate(payload)


def _software_version_report() -> SoftwareVersionReport:
    """Return the one authoritative release and provenance report."""

    return inspect_software_version(project_root=PROJECT_ROOT)


def _show_version(args: argparse.Namespace) -> int:
    report = _software_version_report()
    if args.json:
        print(json.dumps(report.model_dump(mode="json"), indent=2))
    else:
        print(render_version_report(report))
    return 0


def _managed_install_context():
    """Validate and return the active managed identity for this process."""

    paths = ManagedInstallPaths.from_environment()
    record, _marker = validate_current_managed_install(
        project_root=PROJECT_ROOT,
        paths=paths,
    )
    return paths, record


def _render_managed_change(plan: ManagedChangePlan) -> None:
    print(f"status: {plan.status.value}")
    print(
        "current: "
        f"{plan.current_channel.value} {plan.current_version} "
        f"g{plan.current_revision[:12]}"
    )
    target_version = plan.target_version or "candidate"
    print(
        "target: "
        f"{plan.target_channel.value} {target_version} "
        f"g{plan.target_revision[:12]} ({plan.target_ref})"
    )
    print(f"detail: {plan.detail}")


def _resolve_managed_change(
    *,
    channel: ManagedChannel,
    dev_ref: str | None,
):
    paths, record = _managed_install_context()
    target = resolve_requested_target(
        record=record,
        channel=channel,
        dev_ref=dev_ref,
    )
    return paths, record, target, plan_managed_change(record, target)


def _update_managed_install(args: argparse.Namespace) -> int:
    paths, record = _managed_install_context()
    target = resolve_requested_target(
        record=record,
        channel=record.channel,
    )
    plan = plan_managed_change(record, target)
    if args.json:
        if not args.check:
            raise ValueError("--json is supported only with `sat update --check`")
        print(json.dumps(plan.model_dump(mode="json"), indent=2))
        return 0
    _render_managed_change(plan)
    if args.check:
        return 0
    return _apply_managed_change(
        paths=paths,
        target=target,
        plan=plan,
        assume_yes=args.yes,
    )


def _show_channel(args: argparse.Namespace) -> int:
    _paths, record = _managed_install_context()
    payload = {
        "channel": record.channel.value,
        "release_version": record.release_version,
        "source_revision": record.source_revision,
        "source_ref": record.source_ref,
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"channel: {record.channel.value}")
        print(f"release: {record.release_version}")
        print(f"revision: {record.source_revision}")
        print(f"source ref: {record.source_ref}")
    return 0


def _switch_channel(args: argparse.Namespace) -> int:
    requested = ManagedChannel(args.channel)
    paths, record = _managed_install_context()
    if requested is ManagedChannel.STABLE and args.ref is not None:
        raise ValueError("--ref is available only when switching to dev")
    if requested is record.channel and args.ref is None:
        print(f"channel is already {requested.value}; use `sat update` to refresh it")
        return 0
    target = resolve_requested_target(
        record=record,
        channel=requested,
        dev_ref=args.ref,
    )
    plan = plan_managed_change(record, target)
    _render_managed_change(plan)
    return _apply_managed_change(
        paths=paths,
        target=target,
        plan=plan,
        assume_yes=args.yes,
    )


def _apply_managed_change(
    *,
    paths: ManagedInstallPaths,
    target,
    plan: ManagedChangePlan,
    assume_yes: bool,
) -> int:
    if plan.status is ManagedChangeStatus.INCONSISTENT:
        raise RuntimeError(plan.detail)
    if not plan.requires_activation:
        print("No managed application change was made.")
        return 0
    if not assume_yes:
        if not sys.stdin.isatty():
            raise ValueError("interactive confirmation is required; use --yes")
        if not _prompt_yes_no(
            "Stage, verify, and activate this target?", default=False
        ):
            print("Managed application change cancelled.")
            return 0
    installed = install_managed_target(target, paths)
    print(
        "activated: "
        f"{installed.channel.value} {installed.release_version} "
        f"g{installed.source_revision[:12]}"
    )
    print("rollback: the previous application remains preserved")
    return 0


def _bootstrap_managed_install(args: argparse.Namespace) -> int:
    """Install one managed target for the minimal remote bootstrap helper."""

    channel = ManagedChannel(args.channel)
    if channel is ManagedChannel.STABLE:
        if args.ref is not None:
            raise ValueError("a source ref cannot override the stable release")
        try:
            target = target_from_stable_release(
                resolve_latest_stable_release(
                    release_api_url=args.release_api_url,
                    expected_repository_url=args.repository,
                )
            )
        except ReleaseResolutionError as error:
            raise ReleaseResolutionError(
                "stable channel could not resolve a verified published release: "
                f"{error}. SAT did not install or substitute a dev build. Check "
                "the published release and network, or deliberately rerun the "
                "bootstrap with SAT_INSTALL_CHANNEL=dev"
            ) from error
    else:
        target = resolve_dev_target(
            repository_url=args.repository,
            source_ref=args.ref or "main",
        )
    paths = ManagedInstallPaths.from_environment()
    target_version = target.release_version or "candidate"
    print(
        "bootstrap target: "
        f"{target.channel.value} {target_version} "
        f"g{target.source_revision[:12]} ({target.source_ref})"
    )
    installed = install_managed_target(target, paths)
    print(
        "bootstrap activated: "
        f"{installed.channel.value} {installed.release_version} "
        f"g{installed.source_revision[:12]}"
    )
    return 0


def _inspect_candidate_managed_state(args: argparse.Namespace) -> int:
    """Emit the staged candidate's own persisted-state compatibility result."""

    paths = {
        "configuration": args.configuration_path,
        "installation record": args.installation_record_path,
        "state root": args.state_root,
    }
    for label, path in paths.items():
        if (
            not path.is_absolute()
            or path == Path(path.anchor)
            or Path(os.path.normpath(path)) != path
        ):
            raise ValueError(f"candidate {label} path must be specific and absolute")
    version = inspect_software_version(
        project_root=PROJECT_ROOT,
        environment={"SAT_INSTALL_METADATA_PATH": str(args.installation_record_path)},
    )
    if (
        version.source_revision != args.expected_source_revision
        or version.dirty is not False
        or version.identity_status is not IdentityStatus.VERIFIED
    ):
        raise ValueError(
            "candidate runtime does not match the expected immutable source revision"
        )
    envelope: CandidateCompatibilityEnvelope = inspect_candidate_persisted_state(
        source_revision=args.expected_source_revision,
        configuration_path=args.configuration_path,
        installation_record_path=args.installation_record_path,
        state_root=args.state_root,
    )
    print(envelope.model_dump_json())
    return 0


def _record_managed_image_transition(args: argparse.Namespace) -> int:
    """Capture one target-owned Docker transition around its managed build."""

    operation = {
        "prepare": prepare_staged_sandbox_image_transition,
        "finalize": finalize_staged_sandbox_image_transition,
    }[args.phase]
    operation(
        application_root=PROJECT_ROOT,
        installation_record_path=args.installation_record_path,
    )
    return 0


def _validate_handoff(args: argparse.Namespace) -> int:
    handoff = _load_json_model(args.path, HandoffEnvelope)
    manifest = load_team_manifest(args.teams)
    try:
        source_role = AgentRole(handoff.source_agent_id)
        target_role = (
            None
            if handoff.target_agent_id is None
            else AgentRole(handoff.target_agent_id)
        )
    except ValueError as error:
        raise ValueError(
            "fixed-manifest validation requires compatibility Agent IDs"
        ) from error
    manifest.validate_handoff_boundary(
        team_id=handoff.team_id,
        iteration=handoff.iteration,
        source_role=source_role,
        target_role=target_role,
    )
    print(
        "valid handoff: "
        f"run={handoff.run_id} team={handoff.team_id} "
        f"iteration={handoff.iteration} source={handoff.source_agent_id}"
    )
    return 0


def _validate_task_brief(args: argparse.Namespace) -> int:
    task_brief = _load_json_model(args.path, TaskBrief)
    state = "confirmed" if task_brief.confirmed else "draft"
    print(
        f"valid task brief: run={task_brief.run_id} "
        f"criteria={len(task_brief.acceptance_criteria)} state={state}"
    )
    return 0


def _validate_artifact(args: argparse.Namespace) -> int:
    payload = json.loads(args.path.read_text(encoding="utf-8"))
    artifact = parse_phase_artifact(payload)
    iteration = getattr(artifact, "iteration", None)
    suffix = "" if iteration is None else f" iteration={iteration}"
    print(
        f"valid artifact: kind={artifact.kind.value} run={artifact.run_id}"
        f" team={artifact.team_id}{suffix}"
    )
    return 0


def _validate_config(args: argparse.Namespace) -> int:
    validate_decision_limit_registry(PROJECT_ROOT)
    manifest, _ = validate_environment_configuration(args.teams, args.openclaw)
    quality_manifest = args.quality_manifest or args.benchmark or DEFAULT_BENCHMARK
    quality = load_quality_gate_configuration(args.policy, quality_manifest)
    print(
        "valid configuration: "
        f"teams={len(manifest.teams)} roles={len(manifest.required_roles)} "
        f"default={manifest.default_team} policy={quality.policy.id} "
        f"quality_manifest={quality.manifest.id} gates={len(quality.manifest.gates)}"
    )
    return 0


def _list_teams(args: argparse.Namespace) -> int:
    manifest = load_team_manifest(args.config)
    for team in manifest.teams:
        marker = "*" if team.id == manifest.default_team else " "
        roles = ",".join(role.value for role in team.roles)
        print(f"{marker} {team.id}: {roles}")
    return 0


def _prepare_benchmark(args: argparse.Namespace) -> int:
    commit = prepare_benchmark_seed(
        args.seed,
        args.destination,
        author_name=args.author_name,
        author_email=args.author_email,
    )
    print(f"prepared benchmark: path={args.destination} commit={commit}")
    return 0


def _cleanup_owned_resources(args: argparse.Namespace) -> int:
    """Inspect or explicitly reclaim only proven orphaned SAT resources."""

    state_paths = ProductStatePaths.below(user_state_root())
    ensure_product_state(state_paths)
    store = ProcessLeaseStore(state_paths.process_leases)
    observation = store.inspect()
    print("SAT provider-process ownership")
    print(f"  Active: {len(observation.active)}")
    print(f"  Orphaned: {len(observation.orphaned)}")
    print(f"  Stale leases: {len(observation.stale)}")
    for item in observation.processes:
        print(
            f"  - {item.status.value}: run={item.lease.run_id} "
            f"agent={item.lease.agent_id} pid={item.lease.child.pid}"
        )
    if not args.orphans:
        if observation.orphaned or observation.stale:
            print("Run `sat cleanup --orphans` to reclaim only these proven remnants.")
        return 0
    candidates = (*observation.orphaned, *observation.stale)
    if not candidates:
        print("No orphaned process or stale lease requires cleanup.")
        return 0
    if not args.yes and not _prompt_yes_no(
        "Stop the proven orphaned process groups and their SAT sandboxes?",
        default=False,
    ):
        print("Cleanup cancelled; no process or container was changed.")
        return 0

    recovery = store.reclaim_orphans(
        lease_ids=tuple(item.lease.lease_id for item in candidates),
        release_leases=False,
    )
    sessions = tuple(dict.fromkeys(item.session_key for item in recovery.reclaimed))
    sandbox_cleanup = cleanup_sat_sandbox_sessions(
        sandbox_binary="docker",
        session_keys=sessions,
        state_root=state_paths.root,
    )
    for lease in recovery.reclaimed:
        store.release(lease)
    print(
        f"Recovered {len(recovery.reclaimed)} process lease(s) and removed "
        f"{len(sandbox_cleanup.removed)} sandbox container(s)."
    )
    if recovery.active:
        print(f"Left {len(recovery.active)} active SAT invocation(s) unchanged.")
    return 0


def _preflight(args: argparse.Namespace) -> int:
    state_paths = ProductStatePaths.below(user_state_root())
    ensure_product_state(state_paths)
    manifest = load_team_manifest(args.teams)
    configuration = load_quality_gate_configuration(args.policy, args.benchmark)
    with tempfile.TemporaryDirectory(prefix="sat-preflight-") as temporary:
        temporary_root = Path(temporary)
        source_commit = GitWorkspaceManager(
            temporary_root / "workspaces"
        ).validate_source_repository(
            args.source_repository,
            base_ref=args.base_ref,
        )
        runtime_config = temporary_root / "openclaw.runtime.json"
        limits = configuration.policy.limits
        materialize_run_configuration(
            DEFAULT_OPENCLAW_CONFIG,
            runtime_config,
            manifest=manifest,
            workspace=args.source_repository,
            sandbox_image=configuration.policy.sandbox.image,
            sandbox_memory_mb=limits.memory_mb,
            sandbox_cpus=limits.cpu_cores,
            sandbox_pids_limit=limits.pids,
            sandbox_open_files=limits.open_files,
            sandbox_tmpfs_mb=limits.writable_tmpfs_mb,
        )
        result = inspect_runtime_preflight(
            openclaw_binary=DEFAULT_OPENCLAW_BINARY,
            openclaw_state_dir=state_paths.openclaw,
            runtime_config=runtime_config,
            sandbox_binary=args.sandbox_binary,
            sandbox_image=configuration.policy.sandbox.image,
        )
    state = "ready" if result.ready else "not-ready"
    print(
        f"runtime preflight: {state} openclaw={result.openclaw_version} "
        f"config={result.config_valid} image={result.sandbox_image_present} "
        f"container={result.sandbox_container_ready} "
        f"image_id={result.sandbox_image_id or 'none'} "
        f"source_commit={source_commit}"
    )
    return 0 if result.ready else 2


def _with_team_plan_model_inspections(
    preflight: RuntimePreflight,
    *,
    team_plan: TeamPlan,
    openclaw_binary: Path,
    openclaw_state_dir: Path,
    runtime_config: Path,
) -> RuntimePreflight:
    """Attach one local catalog/auth observation for every approved route."""

    inspections: list[OpenClawModelInspection] = []
    primary_inspection = next(
        (item for item in preflight.model_inspections if item.model == preflight.model),
        None,
    )
    for route in team_plan.model_routes.routes:
        if route.model == preflight.model and primary_inspection is not None:
            inspections.append(primary_inspection)
        else:
            inspections.append(
                inspect_openclaw_model(
                    openclaw_binary=openclaw_binary,
                    openclaw_state_dir=openclaw_state_dir,
                    config_path=runtime_config,
                    model=route.model,
                    runtime_profile=route.runtime_profile,
                )
            )
    return RuntimePreflight.model_validate(
        {
            **preflight.model_dump(mode="json"),
            "model_inspections": tuple(inspections),
        }
    )


def _inspect_approved_plan_runtime(
    *,
    team_plan: TeamPlan,
    source_repository: Path,
    state_paths: ProductStatePaths,
    quality: QualityGateConfiguration,
) -> RuntimePreflight:
    """Validate approved routes and policies before creating a run workspace."""

    manifest = load_team_manifest(DEFAULT_TEAM_CONFIG)
    sandbox = inspect_sandbox_image(
        sandbox_binary="docker",
        sandbox_image=quality.policy.sandbox.image,
    )
    if not sandbox.ready or sandbox.sandbox_image_id is None:
        raise RuntimeConfigurationError(
            "approved-plan self-check cannot resolve the pinned sandbox image"
        )
    descriptor, raw_path = tempfile.mkstemp(
        prefix=f".plan-self-check-{team_plan.run_id}-",
        suffix=".json",
        dir=state_paths.root,
    )
    os.close(descriptor)
    runtime_path = Path(raw_path)
    runtime_path.unlink()
    try:
        limits = quality.policy.limits
        materialize_run_configuration(
            DEFAULT_OPENCLAW_CONFIG,
            runtime_path,
            manifest=manifest,
            workspace=source_repository,
            sandbox_image=sandbox.sandbox_image_id,
            sandbox_memory_mb=limits.memory_mb,
            sandbox_cpus=limits.cpu_cores,
            sandbox_pids_limit=limits.pids,
            sandbox_open_files=limits.open_files,
            sandbox_tmpfs_mb=limits.writable_tmpfs_mb,
            team_plan=team_plan,
        )
        default_model = team_plan.model_routes.get_route(
            team_plan.model_routes.default_route_id
        ).model
        preflight = inspect_runtime_preflight(
            openclaw_binary=DEFAULT_OPENCLAW_BINARY,
            openclaw_state_dir=state_paths.openclaw,
            runtime_config=runtime_path,
            sandbox_binary="docker",
            sandbox_image=quality.policy.sandbox.image,
            expected_sandbox_image_id=sandbox.sandbox_image_id,
            expected_model=default_model,
            expected_runtime_profile=team_plan.model_routes.get_route(
                team_plan.model_routes.default_route_id
            ).runtime_profile,
        )
        return _with_team_plan_model_inspections(
            preflight,
            team_plan=team_plan,
            openclaw_binary=DEFAULT_OPENCLAW_BINARY,
            openclaw_state_dir=state_paths.openclaw,
            runtime_config=runtime_path,
        )
    finally:
        runtime_path.unlink(missing_ok=True)


def _prepare_runtime_boundary(
    *,
    run_id: str,
    options: _RuntimeLaunchOptions,
    team_plan: TeamPlan | None = None,
) -> _RuntimeBoundary:
    """Freeze one runtime image and build shared execution callbacks."""

    manifest = load_team_manifest(options.teams)
    configuration = load_quality_gate_configuration(
        options.policy,
        options.quality_manifest,
    )
    sandbox_inspection = inspect_sandbox_image(
        sandbox_binary=options.sandbox_binary,
        sandbox_image=configuration.policy.sandbox.image,
    )
    if not sandbox_inspection.ready or sandbox_inspection.sandbox_image_id is None:
        raise RuntimeConfigurationError(
            "the configured sandbox image is not present locally"
        )
    frozen_sandbox_image = sandbox_inspection.sandbox_image_id
    runtime_path = options.runs_root / run_id / "openclaw.runtime.json"
    openclaw_environment = isolated_openclaw_environment(
        state_dir=options.openclaw_state_dir,
        config_path=runtime_path,
    )
    executor = OpenClawSubprocessExecutor(
        openclaw_binary=options.openclaw_binary,
        environment=openclaw_environment,
        local=True,
        run_deadline_at=getattr(options, "run_deadline_at", None),
        process_lease_store=ProcessLeaseStore(options.process_leases_root),
    )

    def runtime_setup(workspace: GitWorkspace, run_directory: Path) -> None:
        workspace_path = workspace.workspace_path
        limits = configuration.policy.limits
        prepare_sandbox_skill_mountpoint(Path(workspace_path))
        materialize_run_configuration(
            options.openclaw,
            runtime_path,
            manifest=manifest,
            workspace=Path(workspace_path),
            sandbox_image=frozen_sandbox_image,
            sandbox_memory_mb=limits.memory_mb,
            sandbox_cpus=limits.cpu_cores,
            sandbox_pids_limit=limits.pids,
            sandbox_open_files=limits.open_files,
            sandbox_tmpfs_mb=limits.writable_tmpfs_mb,
            model=options.model if team_plan is None else None,
            model_runtime_profile=(
                options.model_runtime_profile if team_plan is None else None
            ),
            team_plan=team_plan,
        )
        preflight = inspect_runtime_preflight(
            openclaw_binary=options.openclaw_binary,
            openclaw_state_dir=options.openclaw_state_dir,
            runtime_config=runtime_path,
            sandbox_binary=options.sandbox_binary,
            sandbox_image=configuration.policy.sandbox.image,
            expected_sandbox_image_id=frozen_sandbox_image,
            expected_model=(
                options.model
                if team_plan is None
                else team_plan.model_routes.get_route(
                    team_plan.model_routes.default_route_id
                ).model
            ),
            expected_runtime_profile=(
                options.model_runtime_profile
                if team_plan is None
                else team_plan.model_routes.get_route(
                    team_plan.model_routes.default_route_id
                ).runtime_profile
            ),
        )
        if team_plan is not None:
            preflight = _with_team_plan_model_inspections(
                preflight,
                team_plan=team_plan,
                openclaw_binary=options.openclaw_binary,
                openclaw_state_dir=options.openclaw_state_dir,
                runtime_config=runtime_path,
            )
        liveness_inspections = preflight.model_inspections
        if not liveness_inspections and preflight.model is not None:
            liveness_inspections = (
                OpenClawModelInspection(
                    model=preflight.model,
                    available=preflight.model_available is True,
                    error=preflight.model_error,
                    local=preflight.model_local,
                    provider_request_timeout_seconds=(
                        preflight.model_request_timeout_seconds
                    ),
                ),
            )
        for model_inspection in liveness_inspections:
            executor.register_model_liveness(
                model=model_inspection.model,
                local=model_inspection.local,
                provider_request_timeout_seconds=(
                    model_inspection.provider_request_timeout_seconds
                ),
            )
        persist_runtime_preflight(
            preflight,
            run_directory / "runtime-preflight.json",
        )
        if not preflight.ready:
            raise RuntimeConfigurationError(
                "runtime preflight failed: "
                f"config_valid={preflight.config_valid}, "
                f"sandbox_image_present={preflight.sandbox_image_present}, "
                f"sandbox_container_ready={preflight.sandbox_container_ready}, "
                "sandbox_container_error="
                f"{preflight.sandbox_container_error or 'none'}, "
                f"model={preflight.model or 'none'}, "
                f"model_available={preflight.model_available}, "
                f"model_error={preflight.model_error or 'none'}, "
                "unavailable_routes="
                + (
                    ",".join(
                        inspection.model
                        for inspection in preflight.model_inspections
                        if not inspection.available
                    )
                    or "none"
                )
            )

    def gate_factory(
        run_directory: Path,
        workspace: Path,
        event_handler: ProgressDraftHandler,
    ) -> QualityGateRunner:
        def report_gate(
            command: CommandEvidence,
            iteration: int,
            completed: int,
            total: int,
        ) -> None:
            passed = command.exit_code == 0 and not command.timed_out
            state = "passed" if passed else "failed"
            event_handler(
                ProgressEvent(
                    kind=(
                        ProgressEventKind.QUALITY_GATE_PASSED
                        if passed
                        else ProgressEventKind.QUALITY_GATE_FAILED
                    ),
                    message=(f"Quality gate {completed}/{total} {command.id}: {state}"),
                    phase=RunPhase.VERIFYING,
                    iteration=iteration,
                    completed=completed,
                    total=total,
                )
            )

        gate_configuration = (
            bind_run_task_brief_mount(
                configuration,
                run_directory=run_directory,
                expected_run_id=run_id,
                expected_sha256=team_plan.task_brief_sha256,
            )
            if team_plan is not None
            else configuration
        )
        return QualityGateRunner(
            gate_configuration,
            run_directory=run_directory,
            workspace=workspace,
            sandbox_image_id=frozen_sandbox_image,
            backend=DockerSandboxBackend(options.sandbox_binary),
            result_handler=report_gate,
        )

    return _RuntimeBoundary(
        configuration=configuration,
        manifest=manifest,
        executor=executor,
        runtime_setup=runtime_setup,
        quality_gate_factory=gate_factory,
    )


def _execute_workflow(
    task_brief: TaskBrief,
    options: _WorkflowLaunchOptions,
    *,
    software_version: SoftwareVersionReport,
) -> WorkflowOutcome:
    """Execute one fixed evaluation brief through the compatibility engine."""

    boundary = _prepare_runtime_boundary(
        run_id=task_brief.run_id,
        options=options,
    )
    configuration = boundary.configuration
    manifest = boundary.manifest

    coordinator = WorkflowCoordinator(
        manifest=manifest,
        runs_root=options.runs_root,
        workspaces_root=options.workspaces_root,
        executor=boundary.executor,
        quality_gate_factory=boundary.quality_gate_factory,
        budget=configuration.policy.evaluation_budget,
        pricing=ModelPricing(
            model=options.model,
            input_cost_per_million_usd=options.input_cost_per_million_usd,
            output_cost_per_million_usd=options.output_cost_per_million_usd,
            cache_pricing=options.cache_pricing,
        ),
        software_version=software_version,
        runtime_setup=boundary.runtime_setup,
        manual_review_criteria=configuration.manifest.manual_review_criteria,
        role_timeout_seconds=configuration.policy.evaluation_timeouts,
        stage_timeout_seconds=options.stage_timeout_seconds,
        artifact_repair_limit=options.artifact_repair_limit,
        iteration_limit=options.iteration_limit,
        verification_concurrency=options.verification_concurrency,
        team_id=options.team_id,
        progress_handler=options.progress_handler,
    )
    cleanup_roles = tuple(manifest.get_team(options.team_id).roles)
    try:
        outcome = coordinator.execute(
            task_brief,
            source_repository=options.source_repository,
            base_ref=options.base_ref,
        )
    except BaseException as error:
        boundary.executor.interrupt_all()
        try:
            cleanup_run_sandbox_containers(
                sandbox_binary=options.sandbox_binary,
                run_id=task_brief.run_id,
                openclaw_state_dir=options.openclaw_state_dir,
                workspace_dir=(options.workspaces_root / task_brief.run_id).resolve(
                    strict=False
                ),
                iteration_limit=options.iteration_limit,
                roles=cleanup_roles,
            )
        except Exception as cleanup_error:
            error.add_note(f"run-scoped sandbox cleanup also failed: {cleanup_error}")
        raise

    cleanup = cleanup_run_sandbox_containers(
        sandbox_binary=options.sandbox_binary,
        run_id=task_brief.run_id,
        openclaw_state_dir=options.openclaw_state_dir,
        workspace_dir=(options.workspaces_root / task_brief.run_id).resolve(
            strict=False
        ),
        iteration_limit=options.iteration_limit,
        roles=cleanup_roles,
    )
    print(
        "runtime cleanup: "
        f"removed {len(cleanup.removed)} run-scoped Agent sandbox container(s)"
    )
    return outcome


def _execute_dynamic_workflow(
    approved: ApprovedPlanningResult,
    options: _AdaptiveWorkflowLaunchOptions,
    *,
    software_version: SoftwareVersionReport,
    control_store_handler: (
        Callable[[ControlCommandStore, TeamPlan], Callable[[], None] | None] | None
    ) = None,
) -> DynamicWorkflowOutcome:
    """Execute exactly one user-approved adaptive plan and clean its sandboxes."""

    team_plan = approved.team_plan
    boundary = _prepare_runtime_boundary(
        run_id=approved.task_brief.run_id,
        options=options,
        team_plan=team_plan,
    )
    pricing_by_model = {
        route.model: ModelPricing(
            model=route.model,
            input_cost_per_million_usd=route.input_cost_per_million_usd,
            output_cost_per_million_usd=route.output_cost_per_million_usd,
            pricing_source=route.pricing_source,
            pricing_observed_at=route.pricing_observed_at,
            cache_pricing=route.cache_pricing,
            max_input_tokens=route.context_window_tokens,
            max_output_tokens=(
                route.runtime_profile.invocation_max_tokens
                or route.runtime_profile.max_output_tokens
                or route.context_window_tokens
            ),
        )
        for route in team_plan.model_routes.routes
    }
    manual_review_criteria = tuple(
        criterion.id for criterion in approved.task_brief.acceptance_criteria
    )
    coordinator = DynamicWorkflowCoordinator(
        runs_root=options.runs_root,
        workspaces_root=options.workspaces_root,
        executor=boundary.executor,
        quality_gate_factory=boundary.quality_gate_factory,
        pricing_by_model=pricing_by_model,
        software_version=software_version,
        budget_ledger=options.budget_ledger,
        runtime_setup=boundary.runtime_setup,
        manual_review_criteria=manual_review_criteria,
        artifact_repair_limit=options.artifact_repair_limit,
        progress_handler=options.progress_handler,
        control_store_handler=control_store_handler,
    )

    cleanup_arguments = {
        "sandbox_binary": options.sandbox_binary,
        "run_id": approved.task_brief.run_id,
        "openclaw_state_dir": options.openclaw_state_dir,
        "workspace_dir": (options.workspaces_root / approved.task_brief.run_id).resolve(
            strict=False
        ),
        "iteration_limit": team_plan.iteration_limit,
        "agents": team_plan.agents,
    }
    try:
        outcome = coordinator.execute(
            approved,
            source_repository=options.source_repository,
            base_ref=options.base_ref,
        )
    except BaseException as error:
        boundary.executor.interrupt_all()
        try:
            cleanup_run_sandbox_containers(**cleanup_arguments)
        except Exception as cleanup_error:
            error.add_note(f"run-scoped sandbox cleanup also failed: {cleanup_error}")
        raise

    cleanup = cleanup_run_sandbox_containers(**cleanup_arguments)
    print(
        "runtime cleanup: "
        f"removed {len(cleanup.removed)} run-scoped Agent sandbox container(s)"
    )
    return outcome


def _run_workflow(args: argparse.Namespace) -> int:
    state_paths = ProductStatePaths.below(user_state_root())
    ensure_product_state(state_paths)
    timeout_supplied, supplied_timeout = _timeout_flag(args)
    user_configuration = None
    if (
        any(
            value is None
            for value in (
                args.model,
                args.input_cost_per_million_usd,
                args.output_cost_per_million_usd,
                args.verification_concurrency,
            )
        )
        or not timeout_supplied
    ):
        user_configuration = _load_user_configuration()

    model = (
        args.model
        if args.model is not None
        else user_configuration.model
        if user_configuration is not None
        else None
    )
    input_cost = (
        args.input_cost_per_million_usd
        if args.input_cost_per_million_usd is not None
        else user_configuration.input_cost_per_million_usd
        if user_configuration is not None and user_configuration.model == model
        else None
    )
    output_cost = (
        args.output_cost_per_million_usd
        if args.output_cost_per_million_usd is not None
        else user_configuration.output_cost_per_million_usd
        if user_configuration is not None and user_configuration.model == model
        else None
    )
    cache_pricing = (
        user_configuration.default_model_profile.cache_pricing
        if user_configuration is not None and user_configuration.model == model
        else None
    )
    model_runtime_profile = (
        user_configuration.default_model_profile.runtime_profile
        if user_configuration is not None and user_configuration.model == model
        else runtime_profile_for_model(model)
        if model is not None
        else None
    )
    cache_read = args.cache_read_cost_per_million_usd
    cache_write = args.cache_write_cost_per_million_usd
    if (cache_read is None) != (cache_write is None):
        raise ValueError("cache read and write prices must be configured together")
    if cache_read is not None:
        cache_pricing = CachePricing(
            read_cost_per_million_usd=cache_read,
            write_cost_per_million_usd=cache_write,
            source=(
                ModelMetadataSource.CONFIRMED_ZERO
                if cache_read == cache_write == 0
                else ModelMetadataSource.USER_SUPPLIED
            ),
            observed_at=datetime.now(UTC),
        )
    timeout = supplied_timeout if timeout_supplied else None
    concurrency = (
        args.verification_concurrency
        if args.verification_concurrency is not None
        else min(user_configuration.max_concurrency, 2)
        if user_configuration is not None
        else 2
    )
    if args.team == "single_agent":
        if args.verification_concurrency not in (None, 1):
            raise ValueError("single_agent permits only concurrency one")
        concurrency = 1
    missing = [
        name
        for name, value in (
            ("model", model),
            ("input token price", input_cost),
            ("output token price", output_cost),
        )
        if value is None
    ]
    if missing:
        raise ValueError(
            "run defaults are not configured for "
            + ", ".join(missing)
            + "; run 'sat configure' or supply the equivalent flags"
        )

    task_brief = _load_json_model(args.task_brief, TaskBrief)
    configuration = load_quality_gate_configuration(args.policy, args.benchmark)
    if args.team == "single_agent" and configuration.manifest.manual_review_criteria:
        raise ValueError(
            "single_agent requires a benchmark with deterministic-only "
            "acceptance; use a comparison benchmark"
        )
    expected_brief = configuration.task_brief.model_copy(
        update={"run_id": task_brief.run_id}
    )
    if task_brief != expected_brief:
        raise ValueError(
            "Phase 1 run permits only run_id to differ from the frozen TaskBrief"
        )
    outcome = _execute_workflow(
        task_brief,
        _WorkflowLaunchOptions(
            source_repository=args.source_repository,
            base_ref=args.base_ref,
            teams=args.teams,
            openclaw=DEFAULT_OPENCLAW_CONFIG,
            policy=args.policy,
            quality_manifest=args.benchmark,
            runs_root=args.runs_root,
            workspaces_root=args.workspaces_root,
            openclaw_binary=DEFAULT_OPENCLAW_BINARY,
            openclaw_state_dir=state_paths.openclaw,
            process_leases_root=state_paths.process_leases,
            sandbox_binary=args.sandbox_binary,
            model=model,
            input_cost_per_million_usd=input_cost,
            output_cost_per_million_usd=output_cost,
            model_runtime_profile=model_runtime_profile,
            stage_timeout_seconds=timeout,
            cache_pricing=cache_pricing,
            artifact_repair_limit=args.artifact_repair_limit,
            iteration_limit=(
                1 if args.team == "single_agent" else EVALUATION_ITERATION_LIMIT
            ),
            verification_concurrency=concurrency,
            team_id=args.team,
        ),
        software_version=_software_version_report(),
    )
    print(
        f"run {outcome.record.phase.value}: run={outcome.record.run_id} "
        f"commit={outcome.record.current_commit or 'none'} "
        f"report={args.runs_root / outcome.record.run_id / outcome.human_report_path}"
    )
    return 0 if outcome.record.phase is RunPhase.COMPLETED else 2


def _prompt_yes_no(label: str, *, default: bool) -> bool:
    """Read one explicit bounded confirmation from an interactive terminal."""

    suffix = "[Y/n]" if default else "[y/N]"
    while True:
        answer = _read_short(f"{label} {suffix} ").strip().casefold()
        if not answer:
            return default
        if answer in {"y", "yes"}:
            return True
        if answer in {"n", "no"}:
            return False
        print("Please answer y or n.")


def _run_openclaw_configuration(
    openclaw_binary: Path,
    *,
    state_dir: Path,
    config_path: Path,
) -> None:
    """Delegate credential entry to OpenClaw's trusted interactive boundary."""

    try:
        result = subprocess.run(
            [str(openclaw_binary), "configure", "--section", "model"],
            check=False,
            env={
                **os.environ,
                **isolated_openclaw_environment(
                    state_dir=state_dir,
                    config_path=config_path,
                ),
            },
            shell=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeConfigurationError(
            "OpenClaw provider configuration could not start"
        ) from error
    if result.returncode != 0:
        raise RuntimeConfigurationError(
            "OpenClaw provider configuration did not complete successfully"
        )


@contextmanager
def _staged_openclaw_state(state_dir: Path) -> Iterator[tuple[Path, Path]]:
    """Clone SAT's private OpenClaw state for a reversible configuration edit."""

    state_dir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if state_dir.is_symlink() or (state_dir.exists() and not state_dir.is_dir()):
        raise RuntimeConfigurationError("SAT OpenClaw state must be a real directory")
    try:
        repair_legacy_openclaw_skill_workspaces(
            openclaw_state=state_dir,
            policy_path=DEFAULT_PRODUCT_POLICY,
        )
    except WorkspaceMountError as error:
        raise RuntimeConfigurationError(str(error)) from error
    links: dict[Path, Path] = {}
    if state_dir.exists():
        for entry in state_dir.rglob("*"):
            if entry.is_symlink():
                links[entry.relative_to(state_dir)] = _staged_npm_link_target(
                    entry, state_dir=state_dir
                )
            elif not entry.is_dir() and not entry.is_file():
                raise RuntimeConfigurationError(
                    "SAT OpenClaw state contains an unsupported filesystem entry: "
                    f"{display_text(str(entry))}"
                )
    preflight_provider_database_copy(state_dir)
    candidate = Path(
        tempfile.mkdtemp(
            prefix=f".{state_dir.name}.candidate-",
            dir=state_dir.parent,
        )
    )
    os.chmod(candidate, 0o700)
    preserve_candidate = False
    try:
        if state_dir.exists():
            shutil.copytree(state_dir, candidate, dirs_exist_ok=True, symlinks=True)
            for relative, target in links.items():
                staged_link = candidate / relative
                staged_link.unlink()
                relocated = (
                    candidate / target.relative_to(state_dir)
                    if target.is_relative_to(state_dir)
                    else target
                )
                staged_link.symlink_to(
                    os.path.relpath(relocated, staged_link.parent)
                    if target.is_relative_to(state_dir)
                    else relocated
                )
        migrate_copied_provider_databases(
            candidate,
            runtime=PROJECT_ROOT / ".sat/openclaw",
            policy_path=DEFAULT_PRODUCT_POLICY,
            source_state=state_dir,
        )
        yield candidate, candidate / "openclaw.json"
    except StateMigrationCleanupError:
        preserve_candidate = True
        raise
    finally:
        if candidate.exists() and not preserve_candidate:
            shutil.rmtree(candidate)


def _staged_npm_link_target(entry: Path, *, state_dir: Path) -> Path:
    """Relocate internal npm links and bind host peers to the current private SDK.

    Copying links never copies their external targets. Authoritative config,
    credentials and sessions still reject links. A legacy SDK peer is accepted
    only inside npm node_modules, from a marked SAT runtime or a retired sibling
    of the active managed application. The old target is never followed.
    """

    relative = entry.relative_to(state_dir)
    raw_target = Path(os.readlink(entry))
    target = Path(
        os.path.normpath(
            raw_target if raw_target.is_absolute() else entry.parent / raw_target
        )
    )
    npm = state_dir / "npm"
    if relative.parts[0] == "npm" and "node_modules" in relative.parts:
        if target.is_relative_to(npm):
            return target
        if relative.parts[-2:] == ("node_modules", "openclaw"):
            old_runtime = next(
                (
                    p
                    for p in target.parents
                    if p.name == "openclaw" and p.parent.name == ".sat"
                ),
                None,
            )
            current_runtime = DEFAULT_OPENCLAW_BINARY.parent.parent
            if (
                old_runtime is not None
                and _is_openclaw_host_peer(target, runtime=old_runtime)
                and is_owned_openclaw_runtime(current_runtime)
                and (
                    is_owned_openclaw_runtime(old_runtime)
                    or is_retired_managed_application(
                        current_runtime.parent.parent, old_runtime.parent.parent
                    )
                )
            ):
                host = current_runtime / "runtime/node_modules/openclaw"
                if host.is_dir() and not host.is_symlink() and host.resolve() == host:
                    return host
    raise RuntimeConfigurationError(
        "unsupported symbolic link in SAT OpenClaw state: "
        f"{display_text(str(entry))}. Configuration and credentials were not changed. "
        "Only npm-internal links and recognized SAT SDK host peers can be staged. "
        "Preserve this state and report the affected path before retrying setup."
    )


def _is_openclaw_host_peer(target: Path, *, runtime: Path) -> bool:
    parts = target.relative_to(runtime).parts
    return parts == ("runtime", "node_modules", "openclaw") or (
        len(parts) == 5
        and parts[0] == "tools"
        and re.fullmatch(r"node-v[0-9]+\.[0-9]+\.[0-9]+", parts[1]) is not None
        and parts[2:] == ("lib", "node_modules", "openclaw")
    )


def _replace_exact_private_file(
    path: Path,
    content: bytes,
    *,
    mode: int,
) -> None:
    """Atomically replace one private file with caller-supplied exact bytes."""

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, raw_temporary = tempfile.mkstemp(
        prefix=f".{path.name}.restore-",
        dir=path.parent,
    )
    temporary = Path(raw_temporary)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _commit_configuration_transaction(
    configuration: UserConfiguration,
    *,
    user_path: Path,
    live_openclaw_state: Path,
    staged_openclaw_state: Path | None,
) -> None:
    """Commit validated SAT and optional OpenClaw state as one rollback unit."""

    previous_exists = user_path.is_file()
    previous_content = user_path.read_bytes() if previous_exists else None
    previous_mode = user_path.stat().st_mode & 0o777 if previous_exists else None
    backup_root: Path | None = None
    backup: Path | None = None
    user_save_started = False
    try:
        if staged_openclaw_state is not None:
            # Reserve recovery storage before changing either authority. Keep the
            # original directory at a distinct child so an empty reservation can
            # never be mistaken for the previous provider state during rollback.
            backup_root = Path(
                tempfile.mkdtemp(
                    prefix=f".{live_openclaw_state.name}.rollback-",
                    dir=live_openclaw_state.parent,
                )
            )
            backup = backup_root / "original"
        user_save_started = True
        save_user_configuration(configuration, user_path)
        if staged_openclaw_state is not None:
            assert backup is not None
            if live_openclaw_state.exists():
                os.replace(live_openclaw_state, backup)
            os.replace(staged_openclaw_state, live_openclaw_state)
    except BaseException as commit_error:
        rollback_errors: list[BaseException] = []
        if staged_openclaw_state is not None and backup is not None:
            try:
                # A signal may arrive after rename has taken effect but before
                # Python updates a flag. The owned paths establish which moves
                # completed, including activation of a first-time provider state.
                if not staged_openclaw_state.exists() and live_openclaw_state.exists():
                    os.replace(live_openclaw_state, staged_openclaw_state)
                if backup.exists():
                    os.replace(backup, live_openclaw_state)
            except BaseException as error:  # pragma: no cover - recovery failure
                rollback_errors.append(error)
        if user_save_started:
            try:
                _restore_user_configuration(
                    user_path,
                    existed=previous_exists,
                    content=previous_content,
                    mode=previous_mode,
                )
            except BaseException as error:  # pragma: no cover - recovery failure
                rollback_errors.append(error)
        if rollback_errors:
            recovery_detail = (
                f"; recovery storage was preserved at {backup_root}"
                if backup_root is not None
                else ""
            )
            raise RuntimeConfigurationError(
                "configuration commit failed and rollback was incomplete"
                + recovery_detail
            ) from rollback_errors[0]
        if backup_root is not None:
            try:
                backup_root.rmdir()
            except OSError as error:  # recovered state remains authoritative
                commit_error.add_note(f"empty recovery directory remains: {error}")
        raise
    else:
        if backup_root is not None:
            try:
                shutil.rmtree(backup_root)
            except OSError as error:  # committed state remains authoritative
                warnings.warn(
                    f"validated configuration committed, but its private rollback "
                    f"copy could not be removed: {error}",
                    RuntimeWarning,
                    stacklevel=2,
                )


def _restore_user_configuration(
    path: Path,
    *,
    existed: bool,
    content: bytes | None,
    mode: int | None,
) -> None:
    """Restore the exact pre-transaction user configuration."""

    if existed:
        assert content is not None and mode is not None
        _replace_exact_private_file(path, content, mode=mode)
    else:
        path.unlink(missing_ok=True)


@contextmanager
def _effective_model_configuration(
    *,
    profile: ModelProfile,
    configured_path: Path,
) -> Iterator[Path]:
    """Yield one profile-compiled config without copying private secrets."""

    _validate_optional_openclaw_configuration(configured_path)
    with tempfile.TemporaryDirectory(prefix="sat-model-check-") as temporary:
        compatibility_path = Path(temporary) / "openclaw.model.json"
        materialize_model_check_configuration(
            compatibility_path,
            profile=profile,
        )
        yield compatibility_path


def _inspect_selected_model(
    openclaw_binary: Path,
    model: str | ModelProfile,
    *,
    state_dir: Path,
    config_path: Path,
) -> OpenClawModelInspection:
    """Inspect the exact effective model without making a provider request."""

    profile = (
        model
        if isinstance(model, ModelProfile)
        else ModelProfile(
            id="default",
            model=model,
            capabilities=tuple(AgentCapability),
        )
    )
    with _effective_model_configuration(
        profile=profile,
        configured_path=config_path,
    ) as effective_config:
        return inspect_openclaw_model(
            openclaw_binary=openclaw_binary,
            openclaw_state_dir=state_dir,
            config_path=effective_config,
            model=profile.model,
            runtime_profile=profile.runtime_profile,
        )


def _render_model_inspection_start(profile_count: int) -> None:
    """Explain a bounded local model check before its first subprocess wait."""

    if profile_count < 1:
        raise ValueError("model inspection requires at least one profile")
    route_label = "route" if profile_count == 1 else "routes"
    print("\nChecking SAT's isolated model configuration...")
    print(
        f"  Verifying {profile_count} local catalog/auth {route_label} without "
        "generating content."
    )
    print(
        "  Each cold local model check may take up to "
        f"{MODEL_INSPECTION_TIMEOUT_SECONDS} seconds."
    )


_PROVIDER_SMOKE_DETAIL_MAX_CHARACTERS = 600
_PROVIDER_SMOKE_PARSE_MAX_CHARACTERS = 16_384
_ANSI_ESCAPE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")


def _first_json_object(value: str) -> dict[str, object] | None:
    decoder = json.JSONDecoder()
    for index, character in enumerate(value):
        if character != "{":
            continue
        try:
            payload, _ = decoder.raw_decode(value[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _provider_error_fields(
    payload: dict[str, object],
    *,
    depth: int = 0,
) -> tuple[object | None, object | None, str | None] | None:
    if depth > 2:
        return None
    error = payload.get("error")
    if not isinstance(error, dict):
        return None
    code = error.get("code")
    status = error.get("status")
    message = error.get("message")
    if isinstance(message, str):
        nested = _first_json_object(message)
        if nested is not None:
            nested_fields = _provider_error_fields(nested, depth=depth + 1)
            if nested_fields is not None:
                return nested_fields
    return code, status, message if isinstance(message, str) else None


def _sanitize_provider_smoke_detail(
    value: str,
    *,
    credential_value: str | None,
) -> str:
    if credential_value:
        value = value.replace(credential_value, "[credential]")
    value = _ANSI_ESCAPE.sub("", value)
    value = "".join(
        character if ord(character) >= 32 and ord(character) != 127 else " "
        for character in value
    )
    if credential_value:
        value = value.replace(credential_value, "[credential]")
    value = " ".join(value.split())
    return value[:_PROVIDER_SMOKE_DETAIL_MAX_CHARACTERS].rstrip()


def _provider_smoke_failure_detail(
    result: subprocess.CompletedProcess[str],
    *,
    profile: ModelProfile,
) -> str | None:
    """Extract one bounded provider failure without reflecting credentials."""

    credential_env = profile.runtime_profile.credential_env
    credential_value = os.environ.get(credential_env) if credential_env else None
    combined = "\n".join(
        value for value in (result.stderr, result.stdout) if isinstance(value, str)
    )
    if credential_value:
        combined = combined.replace(credential_value, "[credential]")
    combined = combined[-_PROVIDER_SMOKE_PARSE_MAX_CHARACTERS:]
    payload = _first_json_object(combined)
    fields = _provider_error_fields(payload) if payload is not None else None
    if fields is not None:
        code, status, message = fields
        labels: list[str] = []
        if isinstance(code, int) and 100 <= code <= 599:
            labels.append(f"HTTP {code}")
        if isinstance(status, str) and re.fullmatch(r"[A-Z][A-Z0-9_ -]{0,63}", status):
            labels.append(status)
        structured = " ".join(labels)
        can_redact_provider_message = (
            profile.runtime_profile.credential_source is CredentialSource.NONE
            or bool(credential_value)
        )
        if message and can_redact_provider_message:
            structured = f"{structured}: {message}" if structured else message
        detail = _sanitize_provider_smoke_detail(
            structured,
            credential_value=credential_value,
        )
        if detail:
            return detail
    return None


def _run_provider_smoke(
    openclaw_binary: Path,
    model: str | ModelProfile,
    *,
    state_dir: Path,
    config_path: Path,
) -> None:
    """Run one explicitly authorized minimal provider request."""

    profile = (
        model
        if isinstance(model, ModelProfile)
        else ModelProfile(
            id="default",
            model=model,
            capabilities=tuple(AgentCapability),
        )
    )
    command = [
        str(openclaw_binary),
        "infer",
        "model",
        "run",
        "--local",
        "--model",
        profile.model,
    ]
    thinking_level = openclaw_invocation_thinking_level(profile.runtime_profile)
    if thinking_level is not None:
        command.extend(["--thinking", thinking_level])
    command.extend(
        [
            "--prompt",
            'Reply with exactly: {"status":"ok"}',
            "--json",
        ]
    )
    with _effective_model_configuration(
        profile=profile,
        configured_path=config_path,
    ) as effective_config:
        try:
            result = run_bounded_process(
                command,
                timeout_seconds=180,
                termination_grace_seconds=5,
                environment={
                    **os.environ,
                    **isolated_openclaw_environment(
                        state_dir=state_dir,
                        config_path=effective_config,
                    ),
                },
            )
        except BoundedProcessTimeoutError as error:
            raise RuntimeConfigurationError(
                "the provider smoke check timed out after "
                f"{error.timeout_seconds:g} seconds; SAT stopped its provider "
                "processes. Check provider availability and network access, then "
                "retry with `sat configure`"
            ) from error
        except BoundedProcessError as error:
            raise RuntimeConfigurationError(
                "the provider smoke check could not establish a clean process "
                "boundary; run `sat cleanup`, then retry with `sat configure`"
            ) from error
        except (OSError, subprocess.SubprocessError) as error:
            raise RuntimeConfigurationError(
                "the provider smoke check could not run"
            ) from error
    if result.returncode != 0:
        message = f"the provider smoke check failed for {profile.model}"
        detail = _provider_smoke_failure_detail(result, profile=profile)
        if detail is not None:
            message = f"{message}: {detail}"
        raise RuntimeConfigurationError(message)
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise RuntimeConfigurationError(
            "the provider smoke check returned invalid JSON"
        ) from error
    outputs = payload.get("outputs") if isinstance(payload, dict) else None
    if (
        not isinstance(payload, dict)
        or payload.get("ok") is not True
        or not isinstance(outputs, list)
        or not outputs
    ):
        raise RuntimeConfigurationError(
            "the provider smoke check did not return a successful response"
        )
    if (
        payload.get("provider") != profile.runtime_profile.provider_id
        or payload.get("model") != profile.runtime_profile.native_model_id
    ):
        raise RuntimeConfigurationError(
            "the provider smoke check used a route other than the frozen profile"
        )


def _discover_openclaw_default_model(
    openclaw_binary: Path,
    *,
    state_dir: Path,
    config_path: Path,
) -> str | None:
    """Read OpenClaw's local default model without probing the provider."""

    try:
        result = subprocess.run(
            [str(openclaw_binary), "models", "status", "--json"],
            check=False,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=30,
            env={
                **os.environ,
                **isolated_openclaw_environment(
                    state_dir=state_dir,
                    config_path=config_path,
                ),
            },
            shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    for key in ("resolvedDefault", "defaultModel"):
        model = payload.get(key)
        if isinstance(model, str):
            try:
                return UserConfiguration(model=model).model
            except ValidationError:
                continue
    return None


def _validate_optional_openclaw_configuration(config_path: Path) -> None:
    """Reject unsafe persistent provider configuration without requiring it."""

    if config_path.is_symlink():
        raise RuntimeConfigurationError(
            "SAT OpenClaw configuration must not be a symbolic link"
        )
    if config_path.exists() and not config_path.is_file():
        raise RuntimeConfigurationError(
            "SAT OpenClaw configuration must be a regular file when present"
        )


def _read_private_openclaw_configuration(config_path: Path) -> dict[str, object]:
    """Read one private OpenClaw config without exposing its secret values."""

    _validate_optional_openclaw_configuration(config_path)
    if not config_path.is_file():
        return {}
    try:
        payload = json5.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise RuntimeConfigurationError(
            "SAT's private OpenClaw configuration is not valid JSON5"
        ) from error
    if not isinstance(payload, dict):
        raise RuntimeConfigurationError(
            "SAT's private OpenClaw configuration must be an object"
        )
    return payload


def _bind_private_runtime_profiles(
    configuration: UserConfiguration,
    *,
    config_path: Path,
    refresh_private_configuration: bool = False,
) -> UserConfiguration:
    """Promote sanitized custom-provider facts into the shared profile owner."""

    payload = _read_private_openclaw_configuration(config_path)
    profiles: list[ModelProfile] = []
    for profile in configuration.model_profiles:
        source = profile.runtime_profile.source
        may_bind = source is ModelRuntimeProfileSource.OPENCLAW_NATIVE or (
            refresh_private_configuration
            and source is ModelRuntimeProfileSource.PRIVATE_OPENCLAW_CONFIG
        )
        if not may_bind:
            profiles.append(profile)
            continue
        try:
            runtime_profile = runtime_profile_from_openclaw_configuration(
                profile.model,
                payload,
            )
        except (ValueError, ValidationError) as error:
            raise RuntimeConfigurationError(
                f"OpenClaw provider metadata is invalid for {profile.model}"
            ) from error
        if runtime_profile is None:
            if source is ModelRuntimeProfileSource.PRIVATE_OPENCLAW_CONFIG:
                raise RuntimeConfigurationError(
                    f"OpenClaw provider metadata is missing for {profile.model}"
                )
            profiles.append(profile)
            continue
        profiles.append(
            ModelProfile.model_validate(
                {
                    **profile.model_dump(mode="json"),
                    "runtime_profile": runtime_profile.model_dump(mode="json"),
                }
            )
        )
    return UserConfiguration.model_validate(
        {
            **configuration.model_dump(mode="json"),
            "model_profiles": tuple(profiles),
        }
    )


def _inspect_model_configuration(
    configuration: UserConfiguration,
    *,
    state_dir: Path,
    config_path: Path,
) -> tuple[OpenClawModelInspection, ...]:
    """Validate every saved route through the same compiled profile boundary."""

    for profile in configuration.model_profiles:
        runtime = profile.runtime_profile
        if (
            runtime.credential_source is CredentialSource.ENVIRONMENT
            and runtime.credential_env is not None
            and not os.environ.get(runtime.credential_env, "").strip()
        ):
            raise RuntimeConfigurationError(
                f"credential environment variable is missing for {profile.model}: "
                f"{runtime.credential_env}"
            )
        if (
            runtime.endpoint_kind is not ModelEndpointKind.OPENCLAW_NATIVE
            and runtime.supports_tools is not True
        ):
            raise RuntimeConfigurationError(
                f"model profile does not declare required tool support: {profile.model}"
            )
    _render_model_inspection_start(len(configuration.model_profiles))
    inspections = tuple(
        _inspect_selected_model(
            DEFAULT_OPENCLAW_BINARY,
            profile,
            state_dir=state_dir,
            config_path=config_path,
        )
        for profile in configuration.model_profiles
    )
    unavailable = tuple(item for item in inspections if not item.available)
    if unavailable:
        raise RuntimeConfigurationError(
            "selected model configuration is not locally ready: "
            + "; ".join(
                f"{inspection.model}: {inspection.error}" for inspection in unavailable
            )
        )
    return inspections


def _merge_discovered_model_metadata(
    configuration: UserConfiguration,
    inspections: Sequence[OpenClawModelInspection],
    *,
    observed_at: datetime | None = None,
) -> UserConfiguration:
    """Merge attributable catalog facts without prompting or inventing values."""

    when = (observed_at or datetime.now(UTC)).astimezone(UTC)
    by_model = {item.model: item for item in inspections}
    if len(by_model) != len(inspections) or set(by_model) != {
        profile.model for profile in configuration.model_profiles
    }:
        raise RuntimeConfigurationError(
            "model metadata inspections do not cover the configured profiles"
        )
    profiles: list[ModelProfile] = []
    for profile in configuration.model_profiles:
        inspection = by_model[profile.model]
        updates: dict[str, object] = {}
        if (
            inspection.context_window_tokens is not None
            and profile.context_source
            not in {
                ModelMetadataSource.USER_SUPPLIED,
                ModelMetadataSource.PROVIDER_CATALOG,
            }
        ):
            updates.update(
                context_window_tokens=inspection.context_window_tokens,
                context_source=ModelMetadataSource.RUNTIME_CATALOG,
                context_observed_at=when,
            )
        if (
            inspection.input_cost_per_million_usd is not None
            and inspection.output_cost_per_million_usd is not None
            and profile.pricing_source
            not in {
                ModelMetadataSource.USER_SUPPLIED,
                ModelMetadataSource.CONFIRMED_ZERO,
            }
        ):
            updates.update(
                input_cost_per_million_usd=(inspection.input_cost_per_million_usd),
                output_cost_per_million_usd=(inspection.output_cost_per_million_usd),
                pricing_source=ModelMetadataSource.RUNTIME_CATALOG,
                pricing_observed_at=when,
            )
        if inspection.cache_pricing is not None and (
            profile.cache_pricing is None
            or profile.cache_pricing.source
            not in {
                ModelMetadataSource.USER_SUPPLIED,
                ModelMetadataSource.CONFIRMED_ZERO,
            }
        ):
            updates["cache_pricing"] = inspection.cache_pricing
        profiles.append(profile.model_copy(update=updates))
    return configuration.model_copy(update={"model_profiles": tuple(profiles)})


def _ensure_product_configuration(
    state_paths: ProductStatePaths,
) -> tuple[UserConfiguration, tuple[OpenClawModelInspection, ...]]:
    """Load or guide the first secret-free product configuration."""

    path = user_configuration_path()
    current = _load_user_configuration(path)
    openclaw_config = state_paths.openclaw / "openclaw.json"
    _validate_optional_openclaw_configuration(openclaw_config)
    if current is not None:
        current = _bind_private_runtime_profiles(
            current,
            config_path=openclaw_config,
        )
        try:
            inspected = _inspect_model_configuration(
                current,
                state_dir=state_paths.openclaw,
                config_path=openclaw_config,
            )
        except RuntimeConfigurationError as error:
            print("! Saved model configuration is not locally ready:")
            print(f"  {error}")
        else:
            completed = _complete_model_metadata(
                current,
                inspected,
                offer_price_change=False,
            )
            if completed != current:
                save_user_configuration(completed, path)
                current = completed
            print(f"✓ Bootstrap model: {current.default_model_profile.model}")
            if len(inspected) > 1:
                print(f"✓ Additional model profiles: {len(inspected) - 1} ready")
            for profile in current.model_profiles:
                print(f"  {profile.id}: {profile.model}")
            print(f"✓ Isolated OpenClaw state: {state_paths.openclaw}")
            return current, tuple(inspected)

    print(
        "\nModel configuration repair"
        if current is not None
        else "\nFirst-run model setup"
    )
    print("SAT uses an isolated OpenClaw runtime and private provider state.")
    print(
        "Existing OpenClaw installations, credentials, and configuration "
        "stay untouched."
    )
    if current is not None:
        print(f"Saved SAT model reference: {current.model}")
    with _staged_openclaw_state(state_paths.openclaw) as (
        candidate_state,
        candidate_config,
    ):
        provider_setup_changed = _prompt_yes_no(
            "Open SAT's isolated OpenClaw provider setup now? "
            "Choose no only when credentials come from the current shell environment.",
            default=True,
        )
        if provider_setup_changed:
            _run_openclaw_configuration(
                DEFAULT_OPENCLAW_BINARY,
                state_dir=candidate_state,
                config_path=candidate_config,
            )
        discovered_model = _discover_openclaw_default_model(
            DEFAULT_OPENCLAW_BINARY,
            state_dir=candidate_state,
            config_path=candidate_config,
        )
        if discovered_model is not None:
            print(f"✓ OpenClaw default model detected: {discovered_model}")
        default_model = current.model if current is not None else discovered_model
        model = _prompt_value(
            "OpenClaw model reference (provider/model)",
            default_model,
        )
        if current is not None and model == current.model:
            configuration = current
        else:
            configuration = UserConfiguration(
                model=model,
                max_concurrency=(current.max_concurrency if current is not None else 2),
                progress_visibility=(
                    current.progress_visibility if current is not None else "standard"
                ),
            )
        configuration = _bind_private_runtime_profiles(
            configuration,
            config_path=candidate_config,
            refresh_private_configuration=provider_setup_changed,
        )
        inspections = _inspect_model_configuration(
            configuration,
            state_dir=candidate_state,
            config_path=candidate_config,
        )
        configuration = _complete_model_metadata(
            configuration,
            inspections,
            offer_price_change=True,
        )
        _commit_configuration_transaction(
            configuration,
            user_path=path,
            live_openclaw_state=state_paths.openclaw,
            staged_openclaw_state=(candidate_state if provider_setup_changed else None),
        )
    print(f"✓ Saved secret-free model configuration to {path}")
    if _prompt_yes_no(
        "Run one minimal provider check now? This may incur provider usage.",
        default=False,
    ):
        _run_provider_smoke(
            DEFAULT_OPENCLAW_BINARY,
            configuration.default_model_profile,
            state_dir=state_paths.openclaw,
            config_path=openclaw_config,
        )
        print("✓ Provider check completed")
    return configuration, inspections


def _collect_product_request(
    *,
    working_directory: Path,
    run_id: str,
    configuration: UserConfiguration,
    execution_profile: tuple[str, ...],
    base_constraints: tuple[str, ...],
) -> tuple[PlanningRequest, Path, TaskResourceAuthorization] | None:
    """Collect the direct inputs and authorization required before Planning."""

    print("\nWhat would you like to build?")
    source_request = _prompt_product_text(
        "> ",
        label="software request",
        required=True,
        maximum_length=2000,
    )

    print("\nCurrent execution profile")
    for item in execution_profile:
        print(f"  {item}")
    if not _prompt_yes_no(
        "Build your request with this execution profile?",
        default=True,
    ):
        print(
            "No build was started. This release will not silently change your request."
        )
        return None

    while True:
        project_name = _prompt_product_text(
            "Project directory [software-project]: ",
            label="project directory",
            multiline=False,
        )
        project_name = project_name or "software-project"
        try:
            destination = validate_project_destination(
                working_directory,
                project_name,
            )
        except ProductFlowError as error:
            print(f"That project directory cannot be used: {error}")
            continue
        break
    print("\nPlanning authorization")
    print(f"  Request: {source_request}")
    print(f"  Destination: {destination}")
    print(f"  Planning model: {configuration.model}")
    print(f"  Runtime model routing: {configuration.routing_mode.value}")
    for profile in configuration.model_profiles:
        print(f"    - {profile.id}: {profile.model}")
    print("  Planning may ask focused questions before proposing a team.")
    print("  No execution Agent is created until you approve the full overview.")
    print("  Multiple model requests may be made and may incur provider usage.")
    print("  SAT cannot determine your organization's model or Docker policy.")
    resource_authorization = _collect_task_resource_authorization(configuration)
    if resource_authorization is None:
        return None
    if not _prompt_yes_no(
        "Start model-backed Planning for this request?",
        default=False,
    ):
        print("Build cancelled; no model request was made.")
        return None
    planning_request = PlanningRequest(
        run_id=run_id,
        project_name=project_name,
        source_request=source_request,
        destination=str(destination),
        execution_profile=execution_profile,
        base_constraints=base_constraints,
        model=configuration.model,
        authorization="user_confirmed",
        authorized_at=datetime.now(UTC),
    )
    return planning_request, destination, resource_authorization


def _product_planning_policy(
    quality: QualityGateConfiguration,
    configuration: UserConfiguration,
    resource_authorization: TaskResourceAuthorization,
    *,
    max_clarification_rounds: int | None = PRODUCT_MAX_CLARIFICATION_ROUNDS,
    max_proposal_revisions: int | None = PRODUCT_MAX_PROPOSAL_REVISIONS,
    response_repair_limit: int | None = PRODUCT_RESPONSE_REPAIR_LIMIT,
    max_agents: int | None = None,
    max_iterations: int | None = None,
) -> PlanningPolicy:
    """Compile user-authorized product resources into Planning authority.

    Clarification, proposal-revision, and response-repair loops use finite
    defaults so a non-converging Planning session cannot spend without bound.
    Agent count and iteration count stay unset here: the user approves the
    proposed team and ``iteration_limit`` before execution, and ordinary
    product work is authorized by the task USD ceiling rather than a hidden
    Agent or iteration cap. Pass an explicit value, including ``None``, to
    override any of these defaults.
    """

    provider_activity = CapabilityTimeoutPolicy(
        default_seconds=0,
        ceiling_seconds=0,
    )

    return PlanningPolicy(
        max_clarification_rounds=max_clarification_rounds,
        max_proposal_revisions=max_proposal_revisions,
        response_repair_limit=response_repair_limit,
        planning_timeout_seconds=0,
        max_agents=max_agents,
        max_concurrency=configuration.max_concurrency,
        max_review_agents=None,
        max_iterations=max_iterations,
        run_deadline_seconds=resource_authorization.run_deadline_seconds,
        budget=AgentBudget(
            authority=BudgetAuthority.USER_TASK,
            max_estimated_cost_usd=(resource_authorization.maximum_estimated_cost_usd),
        ),
        capability_timeouts={
            AgentCapability.IMPLEMENTATION: provider_activity,
            AgentCapability.INTEGRATION: provider_activity,
            AgentCapability.TESTING: provider_activity,
            AgentCapability.REVIEW: provider_activity,
        },
        model_routing=configuration.model_routing_policy(),
        profile_acceptance_criteria=quality.task_brief.acceptance_criteria,
        require_review_agent=True,
    )


def _run_product_planning(
    request: PlanningRequest,
    *,
    source_repository: Path,
    state_paths: ProductStatePaths,
    quality: QualityGateConfiguration,
    configuration: UserConfiguration,
    resource_authorization: TaskResourceAuthorization,
    budget_ledger: AgentBudgetLedger,
    terminal_metrics: TerminalRunMetrics | None = None,
    visibility_handler: Callable[[str], None] | None = None,
) -> ApprovedPlanningResult | None:
    """Run one isolated bootstrap Planning session and clean its sandbox."""

    print("\nChecking the isolated Planning runtime...")
    print(
        "  Verifying the selected model and restricted sandbox without "
        "generating content."
    )
    print(
        "  A cold local model check may take up to "
        f"{MODEL_INSPECTION_TIMEOUT_SECONDS} seconds."
    )
    manifest = load_team_manifest(DEFAULT_TEAM_CONFIG)
    try:
        inspection = inspect_sandbox_image(
            sandbox_binary="docker",
            sandbox_image=quality.policy.sandbox.image,
        )
    except RuntimeConfigurationError as error:
        raise RuntimeConfigurationError(
            f"Planning runtime check failed before any Agent was started: {error}"
        ) from error
    if not inspection.ready or inspection.sandbox_image_id is None:
        raise RuntimeConfigurationError(
            "the configured sandbox image is not present locally"
        )
    limits = quality.policy.limits
    with tempfile.TemporaryDirectory(
        prefix=".planning-runtime-",
        dir=state_paths.root,
    ) as temporary:
        planning_profiles = resolve_bootstrap_model_profiles(
            configuration.model_routing_policy()
        )
        if planning_profiles[0].model != request.model:
            raise RuntimeConfigurationError(
                "Planning request differs from the configured default model"
            )
        route_runtimes: list[PlanningRouteRuntime] = []
        for profile in planning_profiles:
            runtime_path = Path(temporary) / f"openclaw.runtime.{profile.id}.json"
            materialize_run_configuration(
                DEFAULT_OPENCLAW_CONFIG,
                runtime_path,
                manifest=manifest,
                workspace=source_repository,
                sandbox_image=inspection.sandbox_image_id,
                sandbox_memory_mb=limits.memory_mb,
                sandbox_cpus=limits.cpu_cores,
                sandbox_pids_limit=limits.pids,
                sandbox_open_files=limits.open_files,
                sandbox_tmpfs_mb=limits.writable_tmpfs_mb,
                model=profile.model,
                model_runtime_profile=profile.runtime_profile,
                bootstrap_capability=AgentCapability.CLARIFICATION,
            )
            try:
                preflight = inspect_runtime_preflight(
                    openclaw_binary=DEFAULT_OPENCLAW_BINARY,
                    openclaw_state_dir=state_paths.openclaw,
                    runtime_config=runtime_path,
                    sandbox_binary="docker",
                    sandbox_image=quality.policy.sandbox.image,
                    expected_sandbox_image_id=inspection.sandbox_image_id,
                    expected_model=profile.model,
                    expected_runtime_profile=profile.runtime_profile,
                )
            except RuntimeConfigurationError as error:
                raise RuntimeConfigurationError(
                    "Planning runtime check failed before any Agent was started: "
                    f"{error} (profile {profile.id})"
                ) from error
            if not preflight.ready:
                raise RuntimeConfigurationError(
                    f"Planning runtime preflight failed for profile {profile.id}: "
                    f"config_valid={preflight.config_valid}, "
                    f"sandbox_container_ready={preflight.sandbox_container_ready}, "
                    "sandbox_container_error="
                    f"{preflight.sandbox_container_error or 'none'}, "
                    f"model_available={preflight.model_available}, "
                    f"model_error={preflight.model_error or 'none'}"
                )
            planning_metadata = next(
                (
                    item
                    for item in resource_authorization.model_metadata
                    if item.profile_id == profile.id and item.model == profile.model
                ),
                None,
            )
            if planning_metadata is None:
                raise RuntimeConfigurationError(
                    f"task authorization does not cover Planning profile {profile.id}"
                )
            executor = OpenClawSubprocessExecutor(
                openclaw_binary=DEFAULT_OPENCLAW_BINARY,
                environment=isolated_openclaw_environment(
                    state_dir=state_paths.openclaw,
                    config_path=runtime_path,
                ),
                local=True,
                run_deadline_at=resource_authorization.deadline_at,
                process_lease_store=ProcessLeaseStore(state_paths.process_leases),
            )
            executor.register_model_liveness(
                model=profile.model,
                local=preflight.model_local,
                provider_request_timeout_seconds=(
                    preflight.model_request_timeout_seconds
                ),
            )
            route_runtimes.append(
                PlanningRouteRuntime(
                    route_id=profile.id,
                    model=profile.model,
                    executor=executor,
                    pricing=ModelPricing(
                        model=planning_metadata.model,
                        input_cost_per_million_usd=(
                            planning_metadata.input_cost_per_million_usd
                        ),
                        output_cost_per_million_usd=(
                            planning_metadata.output_cost_per_million_usd
                        ),
                        pricing_source=planning_metadata.pricing_source,
                        pricing_observed_at=planning_metadata.observed_at,
                        cache_pricing=planning_metadata.cache_pricing,
                        max_input_tokens=profile.context_window_tokens,
                        max_output_tokens=(
                            profile.runtime_profile.invocation_max_tokens
                            or profile.runtime_profile.max_output_tokens
                            or profile.context_window_tokens
                        ),
                    ),
                    runtime_profile=profile.runtime_profile,
                )
            )
        print(
            "✓ Planning runtime: isolated workspace, sandbox, and model ready"
            + (
                ""
                if len(route_runtimes) == 1
                else f" ({len(route_runtimes)} authorized routes)"
            )
        )
        primary_route, *fallback_routes = route_runtimes
        coordinator = AdaptivePlanningCoordinator(
            executor=primary_route.executor,
            store=PlanningStore(state_paths.planning),
            policy=_product_planning_policy(
                quality,
                configuration,
                resource_authorization,
            ),
            budget_ledger=budget_ledger,
            pricing=primary_route.pricing,
            route_id=primary_route.route_id,
            runtime_profile=primary_route.runtime_profile,
            fallback_routes=tuple(fallback_routes),
            provider_failure_fallback=bool(fallback_routes),
        )
        cleanup_arguments = {
            "sandbox_binary": "docker",
            "run_id": request.run_id,
            "openclaw_state_dir": state_paths.openclaw,
            "workspace_dir": source_repository.resolve(strict=False),
            "iteration_limit": 1,
            "roles": (AgentRole.CLARIFIER,),
        }
        try:
            approved = run_interactive_planning(
                coordinator,
                request,
                read=_read_short,
                read_text=_read_natural_text,
                output=sys.stdout,
                progress_visibility=configuration.progress_visibility,
                progress_display=configuration.progress_display,
                progress_color=configuration.progress_color,
                metrics=terminal_metrics,
                visibility_handler=visibility_handler,
            )
        except BaseException as error:
            try:
                cleanup_run_sandbox_containers(**cleanup_arguments)
            except Exception as cleanup_error:
                error.add_note(f"Planning sandbox cleanup also failed: {cleanup_error}")
            if isinstance(error, PlanningError):
                raise _planning_failure_error(
                    error,
                    planning_root=state_paths.planning,
                    run_id=request.run_id,
                ) from error
            raise
        cleanup = cleanup_run_sandbox_containers(**cleanup_arguments)
        print(
            "Planning cleanup: "
            f"removed {len(cleanup.removed)} bootstrap sandbox container(s)"
        )
        return approved


def _planning_failure_error(
    error: PlanningError,
    *,
    planning_root: Path,
    run_id: str,
) -> PlanningError:
    """Attach the saved Planning evidence path and last correction diagnostic."""

    evidence_directory = planning_root / run_id
    lines = [str(error), f"Planning evidence: {evidence_directory}"]
    diagnostic = summarize_planning_failure_evidence(evidence_directory)
    if diagnostic is not None:
        lines.append(f"Last correction diagnostic: {diagnostic}")
    return PlanningError("\n".join(lines))


def _load_final_report(path: Path, *, expected_sha256: str) -> FinalReport:
    if path.is_symlink() or not path.is_file():
        raise RuntimeError("final report is not a regular file")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_sha256:
        raise RuntimeError("final report digest changed before product delivery")
    payload = json.loads(raw)
    artifact = FinalReport.model_validate(payload)
    return artifact


def _render_product_outcome(
    *,
    outcome: WorkflowOutcome | DynamicWorkflowOutcome,
    report: FinalReport,
    report_path: Path,
    destination: Path | None,
) -> None:
    """Show one concise delivery or failure view from verified evidence."""

    elapsed = outcome.record.updated_at - outcome.record.created_at
    accepted = sum(
        result.status is CheckStatus.PASSED for result in report.acceptance_results
    )
    total = len(report.acceptance_results)
    print("\nBuild result")
    print(f"  Status: {report.status.value}")
    if destination is not None:
        print(f"  Project: {destination}")
    print(f"  Summary: {report.summary}")
    print(f"  Acceptance: {accepted}/{total} passed")
    print(f"  Elapsed: {int(elapsed.total_seconds())} seconds")
    print(f"  Report: {report_path}")
    if report.known_limitations:
        print("  Known limitations:")
        for limitation in report.known_limitations:
            print(f"    - {limitation}")
    if report.unresolved_findings:
        print("  Unresolved findings:")
        for finding in report.unresolved_findings:
            print(f"    - {finding}")


def _replacement_planning_request(
    request: PlanningRequest,
    *,
    run_id: str,
    correction_instruction: str,
) -> PlanningRequest:
    """Preserve the original request while recording one explicit correction."""

    correction = (
        "User correction that supersedes conflicting earlier requirements: "
        f"{correction_instruction.strip()}"
    )
    constraints = (*request.base_constraints, correction)
    return PlanningRequest(
        **{
            **request.model_dump(),
            "run_id": run_id,
            "base_constraints": constraints,
            "authorized_at": datetime.now(UTC),
        }
    )


def _task_admission_checkpoint(
    *,
    planning_request: PlanningRequest,
    destination: Path,
    state_paths: ProductStatePaths,
    diagnostics: StartupDiagnostics,
    configuration: UserConfiguration,
    model_inspections: tuple[OpenClawModelInspection, ...],
    resource_authorization: TaskResourceAuthorization,
    update_observation: ForegroundUpdateObservation | None = None,
) -> tuple[
    TaskSelfCheckReport,
    ForegroundUpdateObservation,
    SoftwareVersionReport,
]:
    """Persist and render one complete pre-Planning readiness snapshot."""

    version = _software_version_report()
    if update_observation is None:
        update_observation = inspect_task_admission_update(
            project_root=PROJECT_ROOT,
            version_report=version,
        )
    try:
        schemas = inspect_persisted_schema_compatibility(
            configuration_path=user_configuration_path(),
            installation_record_path=installation_record_path(),
            state_root=state_paths.root,
            candidate_support=version.schema_support,
        )
    except SchemaCompatibilityError as error:
        schemas = PersistedSchemaCompatibilityReport(
            compatible=False,
            observations=(),
            problems=(str(error),),
        )
    observed = build_task_admission_report(
        run_id=planning_request.run_id,
        diagnostics=diagnostics,
        software_version=version,
        schema_compatibility=schemas,
        update_observation=update_observation,
        configuration=configuration,
        model_inspections=model_inspections,
        source_request=planning_request.source_request,
        destination=destination,
        resource_authorization=resource_authorization,
    )
    store = TaskSelfCheckStore(state_paths.self_checks)
    report, path = store.record_observation(observed)
    print()
    print(
        render_self_check_report(
            report,
            visibility=configuration.progress_visibility,
            color=terminal_color_enabled(
                sys.stdout,
                configuration.progress_color,
            ),
        )
    )
    if configuration.progress_visibility == "detailed":
        if path is None:
            print(f"  Evidence unchanged at revision {report.revision}")
        else:
            print(f"  Evidence: {path}")
    return report, update_observation, version


def _constrain_product_concurrency(
    configuration: UserConfiguration,
    diagnostics: StartupDiagnostics,
    *,
    sandbox_memory_mb: int,
    sandbox_pids: int,
) -> UserConfiguration:
    """Apply a visible host-capacity ceiling to this run without changing defaults."""

    if diagnostics.host_capacity is None:
        return configuration
    decision = limit_concurrency_to_host_capacity(
        configured_max_concurrency=configuration.max_concurrency,
        capacity=diagnostics.host_capacity,
        sandbox_memory_mb=sandbox_memory_mb,
        sandbox_pids=sandbox_pids,
    )
    if not decision.constrained:
        return configuration

    print("\nRuntime concurrency adjusted for current host capacity")
    print(
        "  This run will use at most "
        f"{decision.effective_max_concurrency} concurrent Agent(s)."
    )
    print(
        "  Saved maximum remains "
        f"{decision.configured_max_concurrency}; the approved TeamPlan will show "
        "the effective value."
    )
    if (
        decision.memory_slots is not None
        and decision.memory_slots < decision.configured_max_concurrency
    ):
        print(
            "  Memory headroom currently covers "
            f"{decision.memory_slots} complete sandbox ceiling(s)."
        )
    if (
        decision.pid_slots is not None
        and decision.pid_slots < decision.configured_max_concurrency
    ):
        print(
            "  PID headroom currently covers "
            f"{decision.pid_slots} complete sandbox ceiling(s)."
        )
    return configuration.model_copy(
        update={"max_concurrency": decision.effective_max_concurrency}
    )


def _plan_execution_checkpoint(
    *,
    admission_report: TaskSelfCheckReport,
    approved: ApprovedPlanningResult,
    destination: Path,
    state_paths: ProductStatePaths,
    quality: QualityGateConfiguration,
    configuration: UserConfiguration,
) -> TaskSelfCheckReport:
    """Persist and render approved-plan readiness before workspace mutation."""

    preflight: RuntimePreflight | None = None
    error_text: str | None = None
    try:
        preflight = _inspect_approved_plan_runtime(
            team_plan=approved.team_plan,
            source_repository=DEFAULT_PRODUCT_SEED,
            state_paths=state_paths,
            quality=quality,
        )
    except (OSError, RuntimeConfigurationError, ValueError) as error:
        error_text = f"approved-plan runtime check failed: {error}"
    observed = build_plan_execution_report(
        admission_report=admission_report,
        team_plan=approved.team_plan,
        runtime_preflight=preflight,
        runtime_error=error_text,
        source_repository=DEFAULT_PRODUCT_SEED.resolve(strict=True),
        destination=destination,
    )
    store = TaskSelfCheckStore(state_paths.self_checks)
    report, path = store.record_observation(observed)
    print()
    print(
        render_self_check_report(
            report,
            visibility=configuration.progress_visibility,
            color=terminal_color_enabled(
                sys.stdout,
                configuration.progress_color,
            ),
        )
    )
    if configuration.progress_visibility == "detailed":
        if path is None:
            print(f"  Evidence unchanged at revision {report.revision}")
        else:
            print(f"  Evidence: {path}")
    return report


def _run_product(
    *,
    progress_visibility: str | None = None,
    progress_display: str | None = None,
    progress_color: str | None = None,
) -> int:
    """Run the primary diagnostics-to-delivery product journey."""

    product_started_monotonic = time.monotonic()

    if not sys.stdin.isatty():
        raise ValueError(
            "the guided product flow requires an interactive terminal; "
            "use an explicit subcommand for automation"
        )

    quality = load_quality_gate_configuration(
        DEFAULT_PRODUCT_POLICY,
        DEFAULT_PRODUCT_PROFILE,
    )
    saved_configuration = _load_user_configuration(user_configuration_path())
    startup_visibility = (
        progress_visibility
        if progress_visibility is not None
        else saved_configuration.progress_visibility
        if saved_configuration is not None
        else "standard"
    )
    startup_color = (
        progress_color
        if progress_color is not None
        else saved_configuration.progress_color
        if saved_configuration is not None
        else "auto"
    )
    working_directory = Path.cwd()
    diagnostics = inspect_startup_environment(
        working_directory=working_directory,
        openclaw_binary=DEFAULT_OPENCLAW_BINARY,
        sandbox_image=quality.policy.sandbox.image,
        state_root=user_state_root(),
        required_memory_mb=quality.policy.limits.memory_mb,
        required_pids=quality.policy.limits.pids,
    )
    render_startup_diagnostics(
        diagnostics,
        visibility=startup_visibility,
        color=terminal_color_enabled(sys.stdout, startup_color),
    )
    if not diagnostics.ready:
        print("\nSAT is not ready. Complete the actions above and run sat again.")
        return 2

    state_paths = ProductStatePaths.below(user_state_root())
    ensure_product_state(state_paths)
    configuration, model_inspections = _ensure_product_configuration(state_paths)
    presentation_overrides = {
        key: value
        for key, value in {
            "progress_visibility": progress_visibility,
            "progress_display": progress_display,
            "progress_color": progress_color,
        }.items()
        if value is not None
    }
    if presentation_overrides:
        configuration = configuration.model_copy(update=presentation_overrides)
    configuration = _constrain_product_concurrency(
        configuration,
        diagnostics,
        sandbox_memory_mb=quality.policy.limits.memory_mb,
        sandbox_pids=quality.policy.limits.pids,
    )
    run_id = generate_product_run_id()
    execution_profile = (
        "A new, small Python 3.12 project.",
        "Web apps, CLI tools, and local automation are supported.",
        "Deterministic verification has no network or external services.",
    )
    request = _collect_product_request(
        working_directory=working_directory,
        run_id=run_id,
        configuration=configuration,
        execution_profile=execution_profile,
        base_constraints=tuple(quality.task_brief.constraints),
    )
    if request is None:
        return 0
    planning_request, destination, resource_authorization = request
    admission_report, update_observation, software_version = _task_admission_checkpoint(
        planning_request=planning_request,
        destination=destination,
        state_paths=state_paths,
        diagnostics=diagnostics,
        configuration=configuration,
        model_inspections=model_inspections,
        resource_authorization=resource_authorization,
    )
    while not admission_report.ready:
        print("\nSAT did not start Planning because required self-checks failed.")
        if not _prompt_yes_no(
            "Apply the listed actions, then recheck this task now?",
            default=True,
        ):
            return 2
        diagnostics = inspect_startup_environment(
            working_directory=working_directory,
            openclaw_binary=DEFAULT_OPENCLAW_BINARY,
            sandbox_image=quality.policy.sandbox.image,
            state_root=state_paths.root,
            required_memory_mb=quality.policy.limits.memory_mb,
            required_pids=quality.policy.limits.pids,
        )
        model_inspections = tuple(
            _inspect_selected_model(
                DEFAULT_OPENCLAW_BINARY,
                profile,
                state_dir=state_paths.openclaw,
                config_path=state_paths.openclaw / "openclaw.json",
            )
            for profile in configuration.model_profiles
        )
        admission_report, update_observation, software_version = (
            _task_admission_checkpoint(
                planning_request=planning_request,
                destination=destination,
                state_paths=state_paths,
                diagnostics=diagnostics,
                configuration=configuration,
                model_inspections=model_inspections,
                resource_authorization=resource_authorization,
                update_observation=update_observation,
            )
        )
    budget_ledger = AgentBudgetLedger(
        AgentBudget(
            authority=BudgetAuthority.USER_TASK,
            max_estimated_cost_usd=(resource_authorization.maximum_estimated_cost_usd),
        )
    )

    terminal_metrics = TerminalRunMetrics(
        ledger=budget_ledger,
        started_monotonic=product_started_monotonic,
        model_windows={
            profile.model: profile.context_window_tokens
            for profile in configuration.model_profiles
        },
    )
    renderer = TerminalProgressRenderer(
        visibility=RunEventVisibility(configuration.progress_visibility),
        display=TerminalProgressDisplay(configuration.progress_display),
        color=TerminalColorMode(configuration.progress_color),
        metrics=terminal_metrics,
    )
    try:
        while True:
            approved = _run_product_planning(
                planning_request,
                source_repository=DEFAULT_PRODUCT_SEED,
                state_paths=state_paths,
                quality=quality,
                configuration=configuration,
                resource_authorization=resource_authorization,
                budget_ledger=budget_ledger,
                terminal_metrics=terminal_metrics,
                visibility_handler=renderer.set_visibility,
            )
            if approved is None:
                return 0

            run_id = planning_request.run_id
            execution_report = _plan_execution_checkpoint(
                admission_report=admission_report,
                approved=approved,
                destination=destination,
                state_paths=state_paths,
                quality=quality,
                configuration=configuration,
            )
            while not execution_report.ready:
                print(
                    "\nSAT did not create runtime Agents or a workspace because "
                    "required self-checks failed."
                )
                if not _prompt_yes_no(
                    "Apply the listed actions, then recheck the approved plan now?",
                    default=True,
                ):
                    return 2
                execution_report = _plan_execution_checkpoint(
                    admission_report=admission_report,
                    approved=approved,
                    destination=destination,
                    state_paths=state_paths,
                    quality=quality,
                    configuration=configuration,
                )
            source_repository = prepare_product_source(
                seed=DEFAULT_PRODUCT_SEED,
                state_paths=state_paths,
                run_id=run_id,
            )

            def start_controls(
                store: ControlCommandStore,
                team_plan: TeamPlan,
                *,
                source: Path = source_repository,
                current_run_id: str = run_id,
            ) -> Callable[[], None]:
                console = TerminalControlConsole(
                    store=store,
                    team_plan=team_plan,
                    notice_handler=renderer.write_notice,
                    visibility_handler=renderer.set_visibility,
                    live_lines=renderer.live_lines,
                    detail_lines=renderer.detail_lines,
                    color=renderer.color_enabled,
                )
                console.start()
                renderer.attach_dashboard(console.dashboard)
                if console.dashboard is not None:
                    manager = GitWorkspaceManager(state_paths.workspaces)
                    try:
                        base_commit = manager.validate_source_repository(source)
                    except (GitWorkspaceError, OSError):
                        # Optional display telemetry cannot change the run outcome.
                        pass
                    else:
                        terminal_metrics.watch_git(
                            state_paths.workspaces / current_run_id,
                            base_commit=base_commit,
                        )

                def close_controls() -> None:
                    console.close()
                    terminal_metrics.stop_git()
                    renderer.attach_dashboard(None)

                return close_controls

            outcome = _execute_dynamic_workflow(
                approved,
                _AdaptiveWorkflowLaunchOptions(
                    source_repository=source_repository,
                    base_ref="HEAD",
                    teams=DEFAULT_TEAM_CONFIG,
                    openclaw=DEFAULT_OPENCLAW_CONFIG,
                    policy=DEFAULT_PRODUCT_POLICY,
                    quality_manifest=DEFAULT_PRODUCT_PROFILE,
                    runs_root=state_paths.runs,
                    workspaces_root=state_paths.workspaces,
                    openclaw_binary=DEFAULT_OPENCLAW_BINARY,
                    openclaw_state_dir=state_paths.openclaw,
                    process_leases_root=state_paths.process_leases,
                    sandbox_binary="docker",
                    model=configuration.model,
                    input_cost_per_million_usd=(
                        configuration.input_cost_per_million_usd
                    ),
                    output_cost_per_million_usd=(
                        configuration.output_cost_per_million_usd
                    ),
                    artifact_repair_limit=PRODUCT_ARTIFACT_REPAIR_LIMIT,
                    progress_handler=renderer,
                    budget_ledger=budget_ledger,
                    run_deadline_at=resource_authorization.deadline_at,
                ),
                software_version=software_version,
                control_store_handler=start_controls,
            )
            report_path = (
                state_paths.runs / outcome.record.run_id / outcome.final_report.path
            )
            report = _load_final_report(
                report_path,
                expected_sha256=outcome.final_report.sha256,
            )
            if outcome.control_stop is not RuntimeControlDecision.CORRECT:
                break
            instruction = outcome.correction_instruction
            if instruction is None:
                raise RuntimeError("replacement Planning omitted the correction")
            _render_product_outcome(
                outcome=outcome,
                report=report,
                report_path=report_path,
                destination=None,
            )
            print(
                "  Previous work and evidence were preserved but will not be delivered."
            )
            print("\nStarting replacement Planning from your corrected requirement.")
            planning_request = _replacement_planning_request(
                planning_request,
                run_id=generate_product_run_id(),
                correction_instruction=instruction,
            )
            refreshed_diagnostics = inspect_startup_environment(
                working_directory=working_directory,
                openclaw_binary=DEFAULT_OPENCLAW_BINARY,
                sandbox_image=quality.policy.sandbox.image,
                state_root=state_paths.root,
                required_memory_mb=quality.policy.limits.memory_mb,
                required_pids=quality.policy.limits.pids,
            )
            refreshed_inspections = tuple(
                _inspect_selected_model(
                    DEFAULT_OPENCLAW_BINARY,
                    profile,
                    state_dir=state_paths.openclaw,
                    config_path=state_paths.openclaw / "openclaw.json",
                )
                for profile in configuration.model_profiles
            )
            admission_report, _, software_version = _task_admission_checkpoint(
                planning_request=planning_request,
                destination=destination,
                state_paths=state_paths,
                diagnostics=refreshed_diagnostics,
                configuration=configuration,
                model_inspections=refreshed_inspections,
                resource_authorization=resource_authorization,
                update_observation=update_observation,
            )
            while not admission_report.ready:
                print(
                    "\nReplacement Planning did not start because a refreshed "
                    "self-check failed."
                )
                if not _prompt_yes_no(
                    "Apply the listed actions, then recheck this replacement task?",
                    default=True,
                ):
                    return 2
                refreshed_diagnostics = inspect_startup_environment(
                    working_directory=working_directory,
                    openclaw_binary=DEFAULT_OPENCLAW_BINARY,
                    sandbox_image=quality.policy.sandbox.image,
                    state_root=state_paths.root,
                    required_memory_mb=quality.policy.limits.memory_mb,
                    required_pids=quality.policy.limits.pids,
                )
                refreshed_inspections = tuple(
                    _inspect_selected_model(
                        DEFAULT_OPENCLAW_BINARY,
                        profile,
                        state_dir=state_paths.openclaw,
                        config_path=state_paths.openclaw / "openclaw.json",
                    )
                    for profile in configuration.model_profiles
                )
                admission_report, _, software_version = _task_admission_checkpoint(
                    planning_request=planning_request,
                    destination=destination,
                    state_paths=state_paths,
                    diagnostics=refreshed_diagnostics,
                    configuration=configuration,
                    model_inspections=refreshed_inspections,
                    resource_authorization=resource_authorization,
                    update_observation=update_observation,
                )
    finally:
        renderer.close()
        terminal_metrics.stop_git()

    if outcome.record.phase is not RunPhase.COMPLETED:
        _render_product_outcome(
            outcome=outcome,
            report=report,
            report_path=report_path,
            destination=None,
        )
        print("  No project was delivered; preserved evidence can be inspected safely.")
        return 2
    if outcome.record.workspace is None:
        raise RuntimeError("completed run is missing its verified workspace")
    workspace_path = Path(outcome.record.workspace.workspace_path)
    try:
        delivered = deliver_product_workspace(
            workspace_path,
            destination,
            expected_commit=outcome.record.current_commit,
        )
    except ProductFlowError as error:
        print("\nBuild accepted, but delivery did not complete.")
        print(f"  Reason: {error}")
        print(f"  Verified workspace: {workspace_path}")
        print(f"  Report: {report_path}")
        print("  No destination was reported as successful.")
        return 2
    project_commands = load_project_commands(delivered)
    _render_product_outcome(
        outcome=outcome,
        report=report,
        report_path=report_path,
        destination=delivered,
    )
    uv = shutil.which("uv") or str(Path.home() / ".local/bin/uv")

    def render_command(argv: tuple[str, ...]) -> str:
        resolved = (uv, *argv[1:]) if argv[0] == "uv" else argv
        return shlex.join(resolved)

    print("\nNext commands")
    print(f"  cd {shlex.quote(str(delivered))}")
    print(f"  {render_command(project_commands.setup)}")
    print(f"  {render_command(project_commands.start)}")
    print(f"  {render_command(project_commands.test)}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the product CLI parser for implemented commands."""

    parser = argparse.ArgumentParser(
        prog="sat",
        description=(
            "Build a confirmed software request with a guided Agent team, "
            "or use an explicit subcommand for configuration and evaluation."
        ),
    )
    parser.add_argument(
        "--version",
        action="store_true",
        help="Show the installed SAT release and exact source identity, then exit.",
    )
    parser.add_argument(
        "--progress-visibility",
        choices=tuple(item.value for item in RunEventVisibility),
        help="Override progress detail for this guided run only.",
    )
    parser.add_argument(
        "--progress-display",
        choices=tuple(item.value for item in TerminalProgressDisplay),
        help="Override automatic, live, or append-only progress for this run only.",
    )
    parser.add_argument(
        "--progress-color",
        choices=tuple(item.value for item in TerminalColorMode),
        help="Override automatic, preferred, or disabled color for this run only.",
    )
    commands = parser.add_subparsers(dest="command")

    commands.add_parser(
        "uninstall",
        help="Remove the owned installation; preserve saved data by default.",
        add_help=False,
        description="Use sat uninstall --help for lifecycle options.",
    )

    version = commands.add_parser(
        "version",
        help="Show detailed, non-networked release and provenance information.",
    )
    version.add_argument(
        "--json",
        action="store_true",
        help="Emit the version report as machine-readable JSON.",
    )
    version.set_defaults(handler=_show_version)

    update = commands.add_parser(
        "update",
        help="Check or apply an update from the active managed channel.",
    )
    update.add_argument(
        "--check",
        action="store_true",
        help="Resolve and report the current channel target without changing files.",
    )
    update.add_argument(
        "--yes",
        action="store_true",
        help="Apply an available update without interactive confirmation.",
    )
    update.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable output; requires --check.",
    )
    update.set_defaults(handler=_update_managed_install)

    channel = commands.add_parser(
        "channel",
        help="Inspect or explicitly switch the managed release channel.",
    )
    channel_commands = channel.add_subparsers(dest="channel_command", required=True)
    channel_status = channel_commands.add_parser(
        "status",
        help="Show the current managed channel without a network request.",
    )
    channel_status.add_argument(
        "--json",
        action="store_true",
        help="Emit the local channel identity as JSON.",
    )
    channel_status.set_defaults(handler=_show_channel)
    channel_switch = channel_commands.add_parser(
        "switch",
        help="Stage, verify, and explicitly activate stable or dev.",
    )
    channel_switch.add_argument(
        "channel",
        choices=tuple(item.value for item in ManagedChannel),
    )
    channel_switch.add_argument(
        "--ref",
        help=(
            "Dev branch, tag, or exact commit; defaults to main on the first "
            "switch and can retarget an existing dev installation."
        ),
    )
    channel_switch.add_argument(
        "--yes",
        action="store_true",
        help="Apply the channel switch without interactive confirmation.",
    )
    channel_switch.set_defaults(handler=_switch_channel)

    cleanup = commands.add_parser(
        "cleanup",
        help="Inspect or reclaim only proven orphaned SAT runtime resources.",
    )
    cleanup.add_argument(
        "--orphans",
        action="store_true",
        help=(
            "Stop proven orphaned SAT process groups, remove their exact sandbox "
            "sessions, and discard stale leases."
        ),
    )
    cleanup.add_argument(
        "--yes",
        action="store_true",
        help="Apply orphan cleanup without an interactive confirmation.",
    )
    cleanup.set_defaults(handler=_cleanup_owned_resources)

    managed_bootstrap = commands.add_parser(
        "_managed-install",
        help=argparse.SUPPRESS,
    )
    managed_bootstrap.add_argument(
        "--channel",
        required=True,
        choices=tuple(item.value for item in ManagedChannel),
    )
    managed_bootstrap.add_argument("--repository", required=True)
    managed_bootstrap.add_argument("--ref")
    managed_bootstrap.add_argument(
        "--release-api-url",
        default=DEFAULT_LATEST_RELEASE_API_URL,
    )
    managed_bootstrap.set_defaults(handler=_bootstrap_managed_install)

    candidate_compatibility = commands.add_parser(
        "_managed-state-compatibility",
        help=argparse.SUPPRESS,
    )
    candidate_compatibility.add_argument("--expected-source-revision", required=True)
    candidate_compatibility.add_argument(
        "--configuration-path",
        required=True,
        type=Path,
    )
    candidate_compatibility.add_argument(
        "--installation-record-path",
        required=True,
        type=Path,
    )
    candidate_compatibility.add_argument("--state-root", required=True, type=Path)
    candidate_compatibility.set_defaults(handler=_inspect_candidate_managed_state)

    image_transition = commands.add_parser(
        "_managed-image-transition",
        help=argparse.SUPPRESS,
    )
    image_transition.add_argument("phase", choices=("prepare", "finalize"))
    image_transition.add_argument(
        "--installation-record-path",
        required=True,
        type=Path,
    )
    image_transition.set_defaults(handler=_record_managed_image_transition)

    configure = commands.add_parser(
        "configure",
        help="Create or replace secret-free model and advanced run defaults.",
    )
    configure.add_argument(
        "--show",
        action="store_true",
        help="Show saved defaults and the run guide without changing anything.",
    )
    configure.add_argument(
        "--non-interactive",
        action="store_true",
        help="Never prompt; useful when supplying configuration flags in scripts.",
    )
    configure.add_argument("--model")
    configure.add_argument("--input-cost-per-million-usd", type=Decimal)
    configure.add_argument("--output-cost-per-million-usd", type=Decimal)
    configure.add_argument(
        "--add-model-profile",
        action="append",
        default=[],
        metavar="ID=PROVIDER/MODEL",
        help="Add one secret-free model profile; repeat for multiple profiles.",
    )
    configure.add_argument(
        "--remove-model-profile",
        action="append",
        default=[],
        metavar="ID",
        help="Remove a non-default model profile and its saved routes.",
    )
    configure.add_argument(
        "--profile-capabilities",
        action="append",
        default=[],
        metavar="ID=CAPABILITY,...",
        help=(
            "Declare which SAT capabilities a profile is authorized to serve; "
            "repeat as needed."
        ),
    )
    configure.add_argument(
        "--profile-priority",
        action="append",
        default=[],
        metavar="ID=INTEGER",
        help="Set deterministic auto-selection priority (smaller is preferred).",
    )
    configure.add_argument(
        "--profile-pricing",
        action="append",
        default=[],
        metavar="ID=INPUT,OUTPUT",
        help="Set optional USD prices per million tokens for one profile.",
    )
    configure.add_argument(
        "--profile-cache-pricing",
        action="append",
        default=[],
        metavar="ID=READ,WRITE",
        help="Set explicit USD cache read/write rates per million input tokens.",
    )
    configure.add_argument(
        "--profile-api",
        action="append",
        default=[],
        metavar="ID=API",
        help=(
            "Set a pinned OpenClaw transport such as openai-responses, "
            "anthropic-messages, or ollama."
        ),
    )
    configure.add_argument(
        "--profile-endpoint-kind",
        action="append",
        default=[],
        choices=None,
        metavar="ID=remote|local",
        help="Classify a custom endpoint for network-policy validation.",
    )
    configure.add_argument(
        "--profile-base-url",
        action="append",
        default=[],
        metavar="ID=URL",
        help="Set a custom remote HTTPS or local loopback endpoint.",
    )
    configure.add_argument(
        "--profile-native-model-id",
        action="append",
        default=[],
        metavar="ID=MODEL",
        help="Set the provider-native model ID exposed at the endpoint.",
    )
    configure.add_argument(
        "--profile-credential-env",
        action="append",
        default=[],
        metavar="ID=ENV",
        help="Reference a credential environment variable without storing its value.",
    )
    configure.add_argument(
        "--profile-context-window-tokens",
        action="append",
        default=[],
        metavar="ID=INTEGER",
        help="Set provider-documented context length when it cannot be discovered.",
    )
    configure.add_argument(
        "--profile-max-output-tokens",
        action="append",
        default=[],
        metavar="ID=INTEGER",
        help="Set the provider model's maximum output length.",
    )
    configure.add_argument(
        "--profile-input-modalities",
        action="append",
        default=[],
        metavar="ID=TEXT,IMAGE,...",
        help="Declare provider-documented input modalities.",
    )
    configure.add_argument(
        "--profile-supports-tools",
        action="append",
        default=[],
        metavar="ID=true|false",
        help="Declare provider-documented tool-calling capability.",
    )
    configure.add_argument(
        "--profile-request-timeout-seconds",
        action="append",
        default=[],
        metavar="ID=INTEGER",
        help="Set the provider's liveness timeout for one request.",
    )
    configure.add_argument(
        "--default-model-profile",
        metavar="ID",
        help="Select the profile used for bootstrap Planning and default routing.",
    )
    configure.add_argument(
        "--routing-mode",
        choices=tuple(mode.value for mode in ModelRoutingMode),
        help="Use strict pinning or approved deterministic policy routing.",
    )
    configure.add_argument(
        "--route-capability",
        action="append",
        default=[],
        metavar="CAPABILITY=PROFILE",
        help="Set an explicit profile for one Agent capability; repeat as needed.",
    )
    configure.add_argument(
        "--clear-capability-route",
        action="append",
        default=[],
        choices=tuple(capability.value for capability in AgentCapability),
        metavar="CAPABILITY",
        help="Remove one saved capability-specific route.",
    )
    configure.add_argument(
        "--route-stage",
        action="append",
        default=[],
        metavar="STAGE=PROFILE",
        help="Set an explicit profile for a planned stage ID.",
    )
    configure.add_argument(
        "--clear-stage-route",
        action="append",
        default=[],
        metavar="STAGE",
        help="Remove one saved stage-specific route.",
    )
    provider_switch = configure.add_mutually_exclusive_group()
    provider_switch.add_argument(
        "--allow-provider-switch",
        action="store_true",
        help=(
            "Authorize fallback through the finite configured route list only after "
            "an attributable provider failure."
        ),
    )
    provider_switch.add_argument(
        "--disable-provider-switch",
        action="store_true",
        help="Remove provider-failure switch authorization.",
    )
    configure.add_argument(
        "--clear-model-routing",
        action="store_true",
        help="Return to one strict default profile and remove all route overrides.",
    )
    configure.add_argument(
        "--max-concurrency",
        type=int,
        help=(
            "Maximum ready Agents the adaptive scheduler may run concurrently; "
            "shared-workspace writer safety can reduce actual concurrency."
        ),
    )
    configure.add_argument(
        "--progress-visibility",
        choices=tuple(item.value for item in RunEventVisibility),
        help=(
            "Select compact, standard, or detailed controller-backed progress "
            "without changing execution behavior."
        ),
    )
    configure.add_argument(
        "--progress-display",
        choices=tuple(item.value for item in TerminalProgressDisplay),
        help=(
            "Use automatic TTY detection, a bounded live panel, or append-only "
            "log rendering."
        ),
    )
    configure.add_argument(
        "--progress-color",
        choices=tuple(item.value for item in TerminalColorMode),
        help="Use automatic color detection, prefer color, or disable color.",
    )
    configure.set_defaults(handler=_configure)

    handoff = commands.add_parser(
        "validate-handoff",
        help="Validate a persisted handoff envelope.",
    )
    handoff.add_argument("path", type=Path)
    handoff.add_argument("--teams", type=Path, default=DEFAULT_TEAM_CONFIG)
    handoff.set_defaults(handler=_validate_handoff)

    task_brief = commands.add_parser(
        "validate-task-brief",
        help="Validate a clarified task brief.",
    )
    task_brief.add_argument("path", type=Path)
    task_brief.set_defaults(handler=_validate_task_brief)

    artifact = commands.add_parser(
        "validate-artifact",
        help="Validate the structure of a persisted phase artifact.",
    )
    artifact.add_argument("path", type=Path)
    artifact.set_defaults(handler=_validate_artifact)

    config = commands.add_parser(
        "validate-config",
        help="Validate all checked-in team, runtime, policy, and benchmark config.",
    )
    config.add_argument("--teams", type=Path, default=DEFAULT_TEAM_CONFIG)
    config.add_argument("--openclaw", type=Path, default=DEFAULT_OPENCLAW_CONFIG)
    config.add_argument("--policy", type=Path, default=DEFAULT_RUN_POLICY)
    quality_manifest = config.add_mutually_exclusive_group()
    quality_manifest.add_argument(
        "--quality-manifest",
        type=Path,
        help="Quality profile or evaluation manifest; defaults to the benchmark.",
    )
    quality_manifest.add_argument(
        "--benchmark",
        type=Path,
        help="Compatibility spelling for an evaluation quality manifest.",
    )
    config.set_defaults(handler=_validate_config)

    teams = commands.add_parser(
        "list-teams",
        help="List versioned experimental team configurations.",
    )
    teams.add_argument("--config", type=Path, default=DEFAULT_TEAM_CONFIG)
    teams.set_defaults(handler=_list_teams)

    benchmark = commands.add_parser(
        "prepare-benchmark",
        help="Create the fixed task-manager seed as a clean Git repository.",
    )
    benchmark.add_argument("destination", type=Path)
    benchmark.add_argument("--seed", type=Path, default=DEFAULT_BENCHMARK_SEED)
    benchmark.add_argument("--author-name", default="urntt")
    benchmark.add_argument("--author-email", default="urntts@gmail.com")
    benchmark.set_defaults(handler=_prepare_benchmark)

    preflight = commands.add_parser(
        "preflight",
        help=(
            "Check the source repository, OpenClaw configuration, and sandbox image "
            "without a model call."
        ),
    )
    preflight.add_argument("source_repository", type=Path)
    preflight.add_argument("--base-ref", default="HEAD")
    preflight.add_argument("--teams", type=Path, default=DEFAULT_TEAM_CONFIG)
    preflight.add_argument("--policy", type=Path, default=DEFAULT_RUN_POLICY)
    preflight.add_argument("--benchmark", type=Path, default=DEFAULT_BENCHMARK)
    preflight.add_argument("--sandbox-binary", default="docker")
    preflight.set_defaults(handler=_preflight)

    run = commands.add_parser(
        "run",
        help="Execute the complete function-specialized Phase 1 workflow.",
    )
    run.add_argument("task_brief", type=Path)
    run.add_argument("source_repository", type=Path)
    run.add_argument("--base-ref", default="HEAD")
    run.add_argument("--teams", type=Path, default=DEFAULT_TEAM_CONFIG)
    run.add_argument(
        "--team",
        choices=("function_specialized", "single_agent"),
        default="function_specialized",
        help=(
            "Fixed evaluation topology; single_agent requires "
            "deterministic-only acceptance."
        ),
    )
    run.add_argument("--policy", type=Path, default=DEFAULT_RUN_POLICY)
    run.add_argument("--benchmark", type=Path, default=DEFAULT_BENCHMARK)
    run.add_argument("--runs-root", type=Path, default=DEFAULT_RUNS_ROOT)
    run.add_argument("--workspaces-root", type=Path, default=DEFAULT_WORKSPACES_ROOT)
    run.add_argument("--sandbox-binary", default="docker")
    run.add_argument(
        "--model",
        help="Exact OpenClaw model reference; defaults to 'sat configure' value.",
    )
    run.add_argument(
        "--input-cost-per-million-usd",
        type=Decimal,
        help="Exact input price; defaults to 'sat configure' value.",
    )
    run.add_argument(
        "--cache-read-cost-per-million-usd",
        type=Decimal,
        help="Explicit cache read rate; paired with the cache write rate.",
    )
    run.add_argument(
        "--cache-write-cost-per-million-usd",
        type=Decimal,
        help="Explicit cache write rate; defaults to the matching saved profile pair.",
    )
    run.add_argument(
        "--output-cost-per-million-usd",
        type=Decimal,
        help="Exact output price; defaults to 'sat configure' value.",
    )
    run_timeout = run.add_mutually_exclusive_group()
    run_timeout.add_argument(
        "--stage-timeout-seconds",
        type=int,
        help=(
            "Global timeout for each Agent invocation, applied independently "
            "to one bounded response correction; defaults to the saved override "
            "or checked-in role defaults."
        ),
    )
    run_timeout.add_argument(
        "--agent-timeout-seconds",
        dest="deprecated_agent_timeout_seconds",
        type=int,
        help=argparse.SUPPRESS,
    )
    run_timeout.add_argument(
        "--use-role-timeouts",
        action="store_true",
        help="Ignore a saved global override for this run and use role defaults.",
    )
    run.add_argument("--artifact-repair-limit", type=int, choices=(0, 1), default=1)
    run.add_argument(
        "--verification-concurrency",
        type=int,
        choices=(1, 2),
        help=(
            "Maximum concurrent Tester/Reviewer calls; defaults to the configured "
            "value or 2. Use 1 for providers with one generation slot."
        ),
    )
    run.set_defaults(handler=_run_workflow)

    return parser


def _managed_engine_binding(args: argparse.Namespace):
    """Read the active release's recorded engine before any Docker cleanup."""

    if (
        args.version
        or args.command == "version"
        or args.command
        in {
            "_managed-install",
            "_managed-state-compatibility",
            "_managed-image-transition",
        }
        or os.environ.get("SAT_INSTALL_STAGE_ONLY") == "1"
        or not (PROJECT_ROOT / MANAGED_MARKER_NAME).is_file()
    ):
        return None
    paths = ManagedInstallPaths.from_environment()
    record, _marker = validate_current_managed_install(
        project_root=PROJECT_ROOT, paths=paths
    )
    if record.schema_version == 1:
        record = promote_legacy_docker_engine_record(
            project_root=PROJECT_ROOT,
            paths=paths,
            expected_record=record,
        )
    return record.docker_engine


def _dispatch_main(args: argparse.Namespace) -> int:
    version_only = args.version or args.command == "version"
    if (
        args.command
        not in {
            "_managed-install",
            "_managed-state-compatibility",
            "_managed-image-transition",
        }
        and not version_only
    ):
        try:
            reconcile_pending_sandbox_image_transition(PROJECT_ROOT)
        except ManagedInstallError as error:
            print(
                f"warning: pending sandbox image cleanup was deferred: {error}",
                file=sys.stderr,
            )
    if args.version:
        print(render_short_version(_software_version_report()))
        return 0
    if args.command is None:
        with managed_foreground_task_lease(PROJECT_ROOT):
            if not any(
                (
                    args.progress_visibility,
                    args.progress_display,
                    args.progress_color,
                )
            ):
                return _run_product()
            return _run_product(
                progress_visibility=args.progress_visibility,
                progress_display=args.progress_display,
                progress_color=args.progress_color,
            )
    return args.handler(args)


def main(argv: Sequence[str] | None = None) -> int:
    """Run one CLI command and return a process exit code."""

    arguments = tuple(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ("uninstall",):
        from software_agent_team.uninstall_command import uninstall

        return uninstall(arguments[1:])
    args = build_parser().parse_args(arguments)
    try:
        identity = _managed_engine_binding(args)
        with bound_docker_engine(
            identity, verify=not (args.version or args.command == "version")
        ):
            return _dispatch_main(args)
    except KeyboardInterrupt:
        print("\nBuild interrupted. SAT did not claim a successful delivery.")
        return 130
    except (
        OSError,
        json.JSONDecodeError,
        ValidationError,
        ValueError,
        RuntimeError,
    ) as error:
        print(f"error: {error}")
        return 1
