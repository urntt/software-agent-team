"""Adaptive Planning dialogue, proposal validation, approval, and evidence."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
import unicodedata
from collections.abc import Callable, Collection, Mapping
from contextlib import AbstractContextManager, nullcontext
from copy import deepcopy
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from pathlib import Path, PurePosixPath
from string import Template
from typing import Literal, Self, TextIO
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ValidationError,
    field_validator,
    model_validator,
)
from wcwidth import wcswidth

from software_agent_team.artifacts import (
    AcceptanceCriterion,
    AgentRole,
    AgentToolEvidenceStatus,
    ArtifactKind,
    DeliveryMaturity,
    ProductDefinition,
    ProductDefinitionBasis,
    ProductDefinitionDimension,
    ProductDefinitionDisposition,
    ProductDefinitionStatement,
    ProviderLivenessEvidence,
    ReviewBoundaryKind,
    RuntimeRejectionEvidence,
    TaskBrief,
    review_boundary_definition_map,
    validate_tool_evidence_collection,
)
from software_agent_team.budgets import (
    AgentBudget,
    AgentBudgetExceeded,
    AgentBudgetLedger,
    AgentBudgetUsage,
    BudgetAuthority,
    ModelCallCostRecord,
    ModelPricing,
)
from software_agent_team.execution import (
    AgentExecutionActivity,
    AgentExecutionActivityKind,
    AgentExecutionRequest,
    AgentExecutionResult,
    AgentExecutionStatus,
    AgentExecutor,
    AgentToolActionClass,
    AgentToolTargetClass,
    execution_exception_result,
)
from software_agent_team.integrity import canonical_model_sha256
from software_agent_team.invocation_lifecycle import (
    InitializationCheckpoint,
    InvocationLifecycleEvidence,
    InvocationPhase,
    InvocationStopReason,
)
from software_agent_team.model_costs import CacheTokenUsage
from software_agent_team.model_metadata import ModelMetadataSource
from software_agent_team.model_routing import (
    ModelProfile,
    ModelRoutingError,
    ModelRoutingPolicy,
    resolve_model_route_plan,
)
from software_agent_team.model_runtime import (
    ModelRuntimeProfile,
    openclaw_invocation_thinking_level,
    runtime_profile_for_model,
)
from software_agent_team.planning_normalization import (
    canonicalize_model_path,
    normalize_response_envelope,
    strip_redundant_stable_id_prefix,
)
from software_agent_team.progress import (
    RunEventVisibility,
    TerminalColorMode,
    TerminalProgressDisplay,
    terminal_color_enabled,
    terminal_presentation_capable,
)
from software_agent_team.response_corrections import (
    MAX_CORRECTION_FIELDS,
    ResponseFailureClass,
    ResponseIssueAuthority,
    ResponseIssueSubject,
    ResponseIssueSubjectKind,
    ResponseValidationDiagnostic,
    ResponseValidationIssue,
    SemanticCorrectionCandidate,
    SemanticCorrectionCandidateSlot,
    SemanticCorrectionOutcome,
    SemanticCorrectionPlan,
    SemanticCorrectionRequestEvidence,
    SemanticCorrectionSubmissionError,
    apply_semantic_correction_with_evidence,
    attach_semantic_correction_candidates,
    build_semantic_correction_plan,
    correction_outcome,
    correction_prompt,
    deterministically_remove_forbidden_fields,
    diagnostic_from_invariant,
    diagnostic_from_transport,
    diagnostic_from_validation_error,
    require_all_semantic_correction_targets,
    semantic_correction_schema,
)
from software_agent_team.responses import (
    AgentArtifactResponseError,
)
from software_agent_team.submissions import (
    ARTIFACT_SUBMISSION_TOOL,
    RECOVERABLE_SUBMISSION_EVIDENCE_CODES,
    AgentSubmissionContract,
    AgentSubmissionEvidence,
    AgentSubmissionPurpose,
    AgentSubmissionStatus,
    canonical_json_sha256,
)
from software_agent_team.teams import (
    SPECIALIZATION_CATALOG,
    SPECIALIZATION_CATALOG_VERSION,
    AcceptanceAuthority,
    AgentCapability,
    AgentSpec,
    AgentSpecialization,
    ModelRoute,
    ModelRoutePlan,
    ModelRoutingMode,
    PermissionProfile,
    PlanApprovalSource,
    TeamPlan,
    TeamPlanOrigin,
    default_specialization_for_capability,
    expected_output_for_specialization,
    permission_for_capability,
    specialization_contract,
    workspace_scopes_overlap,
)
from software_agent_team.terminal_dashboard import TerminalDashboard
from software_agent_team.terminal_metrics import TerminalRunMetrics
from software_agent_team.terminal_presentation import (
    InvocationPresentation,
    colorize_metrics,
)

PLANNING_SCHEMA_VERSION = 23
MINIMUM_READABLE_PLANNING_SCHEMA_VERSION = 2

# One invocation may fail to produce any attributable typed submission even after
# the provider streamed output: the submission tool was never called, or its
# session/tool evidence could not be bound to this invocation. Nothing is accepted
# in that case, so the identical request may be issued again a bounded number of
# times. Raw assistant text still never substitutes for a typed submission, and a
# submission that exists but is rejected stays fail-closed.
SUBMISSION_EVIDENCE_RECOVERY_LIMIT = 1
RECOVERABLE_PLANNING_EXECUTION_STATUSES = frozenset(
    {
        AgentExecutionStatus.INVALID_RESPONSE,
        AgentExecutionStatus.PROCESS_FAILED,
        AgentExecutionStatus.UPSTREAM_INCOMPLETE,
    }
)
PLANNING_TEMPLATE = Path(__file__).with_name("prompt_templates") / "adaptive_planner.md"
MAX_PLANNING_EVIDENCE_CHARACTERS = 1_000_000
MAX_RESPONSE_NORMALIZATIONS = 100
MAX_RESPONSE_NORMALIZATION_CHARACTERS = 200
MAX_PLANNING_DECISION_SUMMARY_CHARACTERS = 500


class PlanningError(RuntimeError):
    """Raised when an adaptive Planning session cannot continue safely."""


class PlanningIntegrityError(PlanningError):
    """Raised when persisted Planning evidence is incomplete or changed."""


@dataclass(frozen=True)
class _PlanningInvariant:
    """Validator-owned identity and correction authority for one defect."""

    invariant_id: str
    message: str
    paths: tuple[str, ...]
    subjects: tuple[ResponseIssueSubject, ...] = ()
    failure_class: ResponseFailureClass = ResponseFailureClass.SEMANTIC_CONTEXT
    authority: ResponseIssueAuthority = ResponseIssueAuthority.MODEL


_USER_DECISION_PRODUCT_DIMENSIONS = (
    ProductDefinitionDimension.TARGET_USERS,
    ProductDefinitionDimension.PRIMARY_WORKFLOW,
    ProductDefinitionDimension.DELIVERY_MATURITY,
)


def _planning_user_decision_invariant(
    dimension: ProductDefinitionDimension,
) -> _PlanningInvariant:
    """Own the shared diagnostic for a Planner-selected user decision."""

    return _PlanningInvariant(
        invariant_id="planning_product_user_decision_required",
        message=f"{dimension.value} cannot be silently chosen by Planning",
        paths=(f"/proposal/product_definition/{dimension.value}",),
        failure_class=ResponseFailureClass.MISSING_USER_DECISION,
        authority=ResponseIssueAuthority.USER,
    )


@dataclass(frozen=True)
class _PlanningClarificationRecovery:
    """One user-owned decision that an invalid proposal must ask about."""

    decision_category: PlanningDecisionCategory
    invariant_ids: tuple[str, ...]
    messages: tuple[str, ...]
    question_id: str | None = None
    decision_id: str | None = None
    decision_summary: str | None = None
    decision_rationale: str | None = None
    dimension: ProductDefinitionDimension | None = None


class _PlanningModelInvariantError(ValueError):
    """Carry a typed proposal invariant through Pydantic validation."""

    def __init__(self, invariant: _PlanningInvariant) -> None:
        self.invariant = invariant
        super().__init__(invariant.message)


class _PlanningContextInvariantError(PlanningError):
    """Carry a typed post-schema Planning invariant to response compilation."""

    def __init__(
        self,
        invariant: _PlanningInvariant,
        *,
        failure_class: ResponseFailureClass | None = None,
        authority: ResponseIssueAuthority | None = None,
    ) -> None:
        self.invariant = invariant
        self.failure_class = (
            invariant.failure_class if failure_class is None else failure_class
        )
        self.authority = invariant.authority if authority is None else authority
        super().__init__(invariant.message)


class _PlanningContextInvariantsError(PlanningError):
    """Carry independent typed Planning invariants from one validation pass."""

    def __init__(self, invariants: tuple[_PlanningInvariant, ...]) -> None:
        if not invariants:
            raise ValueError("Planning invariant collection cannot be empty")
        self.invariants = invariants
        super().__init__("; ".join(item.message for item in invariants)[:1500])


def _planning_subjects(
    *items: tuple[ResponseIssueSubjectKind, str],
) -> tuple[ResponseIssueSubject, ...]:
    """Build one canonical structured subject set."""

    return tuple(
        ResponseIssueSubject(kind=kind, identifier=identifier)
        for kind, identifier in sorted(
            set(items),
            key=lambda item: (item[0].value, item[1]),
        )
    )


def _planning_model_invariant(
    invariant_id: str,
    message: str,
    *,
    paths: tuple[str, ...],
    subjects: tuple[ResponseIssueSubject, ...] = (),
) -> _PlanningModelInvariantError:
    return _PlanningModelInvariantError(
        _PlanningInvariant(
            invariant_id=invariant_id,
            message=message,
            paths=tuple(sorted(set(paths))),
            subjects=subjects,
        )
    )


def _planning_context_invariant(
    invariant_id: str,
    message: str,
    *,
    paths: tuple[str, ...],
    subjects: tuple[ResponseIssueSubject, ...] = (),
    failure_class: ResponseFailureClass = ResponseFailureClass.SEMANTIC_CONTEXT,
    authority: ResponseIssueAuthority = ResponseIssueAuthority.MODEL,
) -> _PlanningContextInvariantError:
    return _PlanningContextInvariantError(
        _PlanningInvariant(
            invariant_id=invariant_id,
            message=message,
            paths=tuple(sorted(set(paths))),
            subjects=subjects,
            failure_class=failure_class,
            authority=authority,
        ),
    )


class PlanningSessionStatus(StrEnum):
    """Controller-owned state of one pre-execution Planning session."""

    AUTHORIZED = "authorized"
    CLARIFYING = "clarifying"
    PROPOSED = "proposed"
    APPROVED = "approved"
    CANCELLED = "cancelled"
    FAILED = "failed"


class PlanningResponseKind(StrEnum):
    """Allowed semantic outcomes of one bootstrap Planner turn."""

    QUESTION = "question"
    PROPOSAL = "proposal"


class PlanningDecisionCategory(StrEnum):
    """Stable category used to assign one Planning decision owner."""

    PRODUCT_REQUIREMENT = "product_requirement"
    RISK_TRADEOFF = "risk_tradeoff"
    PRIVACY_OR_DATA = "privacy_or_data"
    EXTERNAL_ACTION = "external_action"
    ORGANIZATION_POLICY = "organization_policy"
    ACCEPTANCE_SCOPE = "acceptance_scope"
    DELIVERY = "delivery"
    RESOURCE_BUDGET = "resource_budget"
    TEAM = "team"
    MODEL_ROUTE = "model_route"
    LOCAL_IMPLEMENTATION = "local_implementation"
    SCHEDULING = "scheduling"
    SAFETY_INVARIANT = "safety_invariant"
    EVIDENCE_INTEGRITY = "evidence_integrity"


class PlanningDecisionAuthority(StrEnum):
    """Authority that may resolve one category of Planning decision."""

    USER = "user"
    PLANNER_PROPOSAL = "planner_proposal_user_approval"
    AGENT_AUTONOMY = "agent_or_controller_autonomy"
    CONTROLLER_POLICY = "controller_policy"


class PlanningQuestionOrigin(StrEnum):
    """Controller-owned reason that one question reached the user."""

    PLANNER_SUGGESTION = "planner_suggestion"
    CONTROLLER_REQUIREMENT = "controller_requirement"


class PlanningDecisionProvenanceKind(StrEnum):
    """Auditable source kind for one Planning decision."""

    EXPLICIT_INPUT = "explicit_input"
    RESOLVED_QUESTION = "resolved_question"
    PLANNER_RECOMMENDATION = "planner_recommendation"
    AGENT_AUTONOMY = "agent_autonomy"


class PlanningDecisionProvenance(BaseModel):
    """Typed source that supports one current Planning decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: PlanningDecisionProvenanceKind
    source: str = Field(min_length=1, max_length=2000)

    @field_validator("source")
    @classmethod
    def require_clean_source(cls, value: str) -> str:
        return _clean_text(value, label="Planning decision provenance source")

    @model_validator(mode="after")
    def require_canonical_controller_source(self) -> Self:
        expected = {
            PlanningDecisionProvenanceKind.PLANNER_RECOMMENDATION: "planner",
            PlanningDecisionProvenanceKind.AGENT_AUTONOMY: "agent",
        }.get(self.kind)
        if expected is not None and self.source != expected:
            raise ValueError(
                f"{self.kind.value} decision provenance source must be {expected!r}"
            )
        if (
            self.kind is PlanningDecisionProvenanceKind.RESOLVED_QUESTION
            and re.fullmatch(r"[a-z][a-z0-9_]*", self.source) is None
        ):
            raise ValueError(
                "resolved-question decision provenance requires a stable question ID"
            )
        return self


_DECISION_PROVENANCE_AUTHORITY = {
    PlanningDecisionProvenanceKind.EXPLICIT_INPUT: PlanningDecisionAuthority.USER,
    PlanningDecisionProvenanceKind.RESOLVED_QUESTION: PlanningDecisionAuthority.USER,
    PlanningDecisionProvenanceKind.PLANNER_RECOMMENDATION: (
        PlanningDecisionAuthority.PLANNER_PROPOSAL
    ),
    PlanningDecisionProvenanceKind.AGENT_AUTONOMY: (
        PlanningDecisionAuthority.AGENT_AUTONOMY
    ),
}


_DECISION_AUTHORITY = {
    PlanningDecisionCategory.PRODUCT_REQUIREMENT: PlanningDecisionAuthority.USER,
    PlanningDecisionCategory.RISK_TRADEOFF: PlanningDecisionAuthority.USER,
    PlanningDecisionCategory.PRIVACY_OR_DATA: PlanningDecisionAuthority.USER,
    PlanningDecisionCategory.EXTERNAL_ACTION: PlanningDecisionAuthority.USER,
    PlanningDecisionCategory.ORGANIZATION_POLICY: PlanningDecisionAuthority.USER,
    PlanningDecisionCategory.ACCEPTANCE_SCOPE: (
        PlanningDecisionAuthority.PLANNER_PROPOSAL
    ),
    PlanningDecisionCategory.DELIVERY: PlanningDecisionAuthority.PLANNER_PROPOSAL,
    PlanningDecisionCategory.RESOURCE_BUDGET: (
        PlanningDecisionAuthority.PLANNER_PROPOSAL
    ),
    PlanningDecisionCategory.TEAM: PlanningDecisionAuthority.PLANNER_PROPOSAL,
    PlanningDecisionCategory.MODEL_ROUTE: PlanningDecisionAuthority.PLANNER_PROPOSAL,
    PlanningDecisionCategory.LOCAL_IMPLEMENTATION: (
        PlanningDecisionAuthority.AGENT_AUTONOMY
    ),
    PlanningDecisionCategory.SCHEDULING: PlanningDecisionAuthority.AGENT_AUTONOMY,
    PlanningDecisionCategory.SAFETY_INVARIANT: (
        PlanningDecisionAuthority.CONTROLLER_POLICY
    ),
    PlanningDecisionCategory.EVIDENCE_INTEGRITY: (
        PlanningDecisionAuthority.CONTROLLER_POLICY
    ),
}

_PRODUCT_DIMENSION_DECISION_CATEGORY = {
    ProductDefinitionDimension.TARGET_USERS: (
        PlanningDecisionCategory.PRODUCT_REQUIREMENT
    ),
    ProductDefinitionDimension.PRIMARY_WORKFLOW: (
        PlanningDecisionCategory.PRODUCT_REQUIREMENT
    ),
    ProductDefinitionDimension.DELIVERY_MATURITY: PlanningDecisionCategory.DELIVERY,
    ProductDefinitionDimension.USABILITY_EXPECTATIONS: (
        PlanningDecisionCategory.ACCEPTANCE_SCOPE
    ),
    ProductDefinitionDimension.OPERATIONAL_EXPECTATIONS: (
        PlanningDecisionCategory.ACCEPTANCE_SCOPE
    ),
    ProductDefinitionDimension.DELIVERY_EXPECTATIONS: PlanningDecisionCategory.DELIVERY,
}


class PlanningProposalSource(StrEnum):
    """Attributable origin of one immutable proposal revision."""

    MODEL = "model"
    STRUCTURED_EDIT = "structured_edit"


class StructuredEditKind(StrEnum):
    """Fields that the controller can edit without accepting internal JSON."""

    MAX_CONCURRENCY = "max_concurrency"
    ITERATION_LIMIT = "iteration_limit"
    AGENT_MODEL = "agent_model"


class AgentWorkload(StrEnum):
    """Planner-owned qualitative workload estimate for one runtime Agent."""

    ROUTINE = "routine"
    SUBSTANTIAL = "substantial"
    COMPLEX = "complex"


class PlanningRecoveryAction(StrEnum):
    """Controller-owned continuation selected after one failed Planning turn."""

    SAME_ROUTE_RETRY = "same_route_retry"
    FALLBACK_ROUTE = "fallback_route"


class PlanningActivityKind(StrEnum):
    """User-safe checkpoints around one blocking Planning invocation."""

    WAITING_MODEL = "waiting_model"
    INVOCATION_LAUNCHED = "invocation_launched"
    INITIALIZING = "initializing"
    INITIALIZATION_PROGRESS = "initialization_progress"
    INITIALIZATION_LIVENESS_DEGRADED = "initialization_liveness_degraded"
    INITIALIZATION_STALL_SUSPECTED = "initialization_stall_suspected"
    INITIALIZATION_STALL_RECOVERED = "initialization_stall_recovered"
    INITIALIZATION_STALLED = "initialization_stalled"
    PROVIDER_WAIT = "provider_wait"
    TOOL_ACTIVE = "tool_active"
    FINALIZING_RESPONSE = "finalizing_response"
    STOPPING = "stopping"
    COLLECTING_EVIDENCE = "collecting_evidence"
    STOPPED = "stopped"
    PROVIDER_ACTIVITY = "provider_activity"
    TOOL_STARTED = "tool_started"
    TOOL_COMPLETED = "tool_completed"
    LIVENESS_DEGRADED = "liveness_degraded"
    STALL_SUSPECTED = "stall_suspected"
    STALL_RECOVERED = "stall_recovered"
    PROVIDER_STALLED = "provider_stalled"
    FINALIZATION_PROGRESS = "finalization_progress"
    FINALIZATION_STALL_SUSPECTED = "finalization_stall_suspected"
    FINALIZATION_STALL_RECOVERED = "finalization_stall_recovered"
    RESPONSE_FINALIZATION_STALLED = "response_finalization_stalled"
    RESPONSE_RECEIVED = "response_received"
    BUDGET_UPDATED = "budget_updated"
    CORRECTION_SCHEDULED = "correction_scheduled"
    PROPOSAL_REGENERATION_SCHEDULED = "proposal_regeneration_scheduled"
    SUBMISSION_EVIDENCE_RECOVERY = "submission_evidence_recovery"
    MODEL_ROUTE_SWITCHED = "model_route_switched"
    CLARIFICATION_SCHEDULED = "clarification_scheduled"
    RESPONSE_VALIDATED = "response_validated"


@dataclass(frozen=True)
class PlanningActivity:
    """Ephemeral Planning progress without exposing prompts or reasoning."""

    kind: PlanningActivityKind
    attempt: int
    maximum_attempts: int | None
    model: str
    duration_ms: int | None = None
    execution_status: AgentExecutionStatus | None = None
    inactivity_ms: int | None = None
    silence_seconds: float | None = None
    stall_grace_seconds: float | None = None
    policy_source: str | None = None
    degradation_reason: str | None = None
    invocation_phase: InvocationPhase | None = None
    stop_reason: InvocationStopReason | None = None
    initialization_checkpoint: InitializationCheckpoint | None = None
    shutdown_grace_seconds: float | None = None
    action: str | None = None
    tool_action_class: AgentToolActionClass | None = None
    tool_target_class: AgentToolTargetClass | None = None
    tool_detail: str | None = None
    budget_usage: AgentBudgetUsage | None = None
    budget_ceiling_usd: Decimal | None = None
    pricing_source: ModelMetadataSource | None = None
    clarification_dimension: ProductDefinitionDimension | None = None
    clarification_category: PlanningDecisionCategory | None = None
    correction_reasons: tuple[str, ...] = ()
    presentation: InvocationPresentation | None = None


PlanningActivityHandler = Callable[[PlanningActivity], None]


@dataclass
class _PlanningProgressObservation:
    """Current user-facing Planning state; never lifecycle authority."""

    activity: PlanningActivity
    started: float
    message: str
    attempt_label: str
    stop: threading.Event
    thread: threading.Thread | None = None


class TerminalPlanningProgress:
    """Show semantic Planning history plus one bounded live state card."""

    def __init__(
        self,
        *,
        write: Callable[[str], None] = print,
        output: TextIO | None = None,
        visibility: RunEventVisibility | str = RunEventVisibility.STANDARD,
        display: TerminalProgressDisplay | str = TerminalProgressDisplay.AUTO,
        color: TerminalColorMode | str = TerminalColorMode.AUTO,
        heartbeat_seconds: float = 10.0,
        live_refresh_seconds: float = 1.0,
        monotonic: Callable[[], float] = time.monotonic,
        environment: Mapping[str, str] | None = None,
        is_terminal: bool | None = None,
        terminal_width: Callable[[], int] | None = None,
        metrics: TerminalRunMetrics | None = None,
    ) -> None:
        if heartbeat_seconds <= 0:
            raise ValueError("Planning heartbeat must be positive")
        if live_refresh_seconds <= 0:
            raise ValueError("Planning live refresh must be positive")
        self.output = sys.stdout if output is None and write is print else output
        self.write = (
            (lambda value: print(value, file=self.output, flush=True))
            if output is not None and write is print
            else write
        )
        self.visibility = RunEventVisibility(visibility)
        self.display = TerminalProgressDisplay(display)
        self.color = TerminalColorMode(color)
        self.heartbeat_seconds = heartbeat_seconds
        self.live_refresh_seconds = min(heartbeat_seconds, live_refresh_seconds)
        self.monotonic = monotonic
        self.environment = os.environ if environment is None else environment
        self.terminal_width = terminal_width
        self.metrics = metrics
        self._presentation: InvocationPresentation | None = None
        self.live_enabled = bool(
            self.output is not None
            and self.display is not TerminalProgressDisplay.LOG
            and terminal_presentation_capable(
                self.output,
                environment=self.environment,
                is_terminal=is_terminal,
            )
        )
        self.color_enabled = bool(
            self.output is not None
            and terminal_color_enabled(
                self.output,
                self.color,
                environment=self.environment,
                is_terminal=is_terminal,
            )
        )
        self.unicode_enabled = self._output_supports_unicode()
        self._lock = threading.Lock()
        self._waiting: _PlanningProgressObservation | None = None
        self._live_line_count = 0
        self._dashboard: TerminalDashboard | None = None

    def __call__(self, activity: PlanningActivity) -> None:
        if activity.presentation is not None:
            self._presentation = activity.presentation
            if self.metrics is not None:
                self.metrics.observe("planner", activity.model, activity.presentation)
        if activity.kind is PlanningActivityKind.WAITING_MODEL:
            attempt_label = (
                str(activity.attempt)
                if activity.maximum_attempts is None
                else f"{activity.attempt}/{activity.maximum_attempts}"
            )
            self._start_waiting(
                activity,
                visible=(
                    f"● Planning invocation is queued for {activity.model} "
                    f"(attempt {attempt_label})"
                ),
                heartbeat=(f"Planning invocation is queued (attempt {attempt_label})"),
            )
            return

        if activity.kind in {
            PlanningActivityKind.INITIALIZING,
            PlanningActivityKind.PROVIDER_WAIT,
            PlanningActivityKind.TOOL_ACTIVE,
            PlanningActivityKind.FINALIZING_RESPONSE,
        }:
            label = {
                PlanningActivityKind.INITIALIZING: (
                    "Planning is initializing an attributable OpenClaw turn"
                ),
                PlanningActivityKind.PROVIDER_WAIT: (
                    f"Planning is waiting for {activity.model}"
                ),
                PlanningActivityKind.TOOL_ACTIVE: (
                    "Planning has attributable tool operations active"
                ),
                PlanningActivityKind.FINALIZING_RESPONSE: (
                    "Planning received the terminal model response and OpenClaw "
                    "is finalizing the result"
                ),
            }[activity.kind]
            self._start_waiting(
                activity,
                visible=f"● {label}",
                heartbeat=label,
            )
            return

        if activity.kind in {
            PlanningActivityKind.STOPPING,
            PlanningActivityKind.COLLECTING_EVIDENCE,
            PlanningActivityKind.STOPPED,
        }:
            self.close()
            reason = (
                "unknown"
                if activity.stop_reason is None
                else activity.stop_reason.value
            )
            if activity.kind is PlanningActivityKind.STOPPING:
                message = (
                    f"■ Planning is stopping ({reason}); shutdown ceiling "
                    f"{(activity.shutdown_grace_seconds or 0):g}s"
                )
            elif activity.kind is PlanningActivityKind.COLLECTING_EVIDENCE:
                message = "… Planning process stopped; collecting attributable evidence"
            else:
                message = (
                    f"■ Planning invocation stopped ({reason}); process outcome "
                    "and evidence are known"
                )
            if self.visibility is RunEventVisibility.DETAILED:
                self._print(message)
            return

        checkpoint = (
            "unknown"
            if activity.initialization_checkpoint is None
            else activity.initialization_checkpoint.value
        )
        intermediate: str | None = None
        if activity.kind is PlanningActivityKind.INVOCATION_LAUNCHED:
            intermediate = "  Planning entered the execution adapter"
        elif activity.kind is PlanningActivityKind.INITIALIZATION_PROGRESS:
            intermediate = f"  Planning initialization verified {checkpoint}"
        elif activity.kind is PlanningActivityKind.INITIALIZATION_LIVENESS_DEGRADED:
            intermediate = (
                "! Planning initialization observer is unavailable: "
                f"{activity.degradation_reason}"
            )
        elif activity.kind is PlanningActivityKind.INITIALIZATION_STALL_SUSPECTED:
            intermediate = (
                "? Planning initialization has made no progress for "
                f"{(activity.inactivity_ms or 0) / 1000:.1f}s; waiting the final "
                f"{(activity.stall_grace_seconds or 0):g}s diagnostic window"
            )
        elif activity.kind is PlanningActivityKind.INITIALIZATION_STALL_RECOVERED:
            intermediate = (
                f"↻ Planning initialization advanced to {checkpoint} during grace"
            )
        elif activity.kind is PlanningActivityKind.INITIALIZATION_STALLED:
            intermediate = (
                "! Planning initialization remained stalled; a typed stop follows"
            )
        elif activity.kind is PlanningActivityKind.PROVIDER_ACTIVITY:
            intermediate = "  Planning received provider stream activity"
        elif activity.kind is PlanningActivityKind.FINALIZATION_PROGRESS:
            intermediate = "  Planning result finalization made observable progress"
        elif activity.kind is PlanningActivityKind.FINALIZATION_STALL_SUSPECTED:
            intermediate = (
                "? Planning result finalization has made no observable progress for "
                f"{(activity.inactivity_ms or 0) / 1000:.1f}s; waiting the final "
                f"{(activity.stall_grace_seconds or 0):g}s diagnostic window"
            )
        elif activity.kind is PlanningActivityKind.FINALIZATION_STALL_RECOVERED:
            intermediate = "↻ Planning result finalization resumed during grace"
        elif activity.kind is PlanningActivityKind.RESPONSE_FINALIZATION_STALLED:
            intermediate = (
                "! Planning received the terminal model response, but OpenClaw "
                "result finalization remained stalled; a typed stop follows"
            )
        elif activity.kind is PlanningActivityKind.TOOL_STARTED:
            action = (
                "using"
                if activity.tool_action_class is None
                else activity.tool_action_class.value
            )
            target = (
                "a sandboxed tool operation"
                if activity.tool_target_class is None
                else activity.tool_target_class.value.replace("_", " ")
            )
            detail = (
                "" if activity.tool_detail is None else f" ({activity.tool_detail})"
            )
            intermediate = f"  Planning started {action} {target}{detail}"
        elif activity.kind is PlanningActivityKind.TOOL_COMPLETED:
            action = (
                "using"
                if activity.tool_action_class is None
                else activity.tool_action_class.value
            )
            target = (
                "a sandboxed tool operation"
                if activity.tool_target_class is None
                else activity.tool_target_class.value.replace("_", " ")
            )
            detail = (
                "" if activity.tool_detail is None else f" ({activity.tool_detail})"
            )
            intermediate = f"  Planning completed {action} {target}{detail}"
        elif activity.kind is PlanningActivityKind.LIVENESS_DEGRADED:
            intermediate = (
                "! Planning provider liveness is degraded: "
                f"{activity.degradation_reason}; SAT will preserve the call "
                "instead of inferring a stall from silence"
            )
        elif activity.kind is PlanningActivityKind.STALL_SUSPECTED:
            intermediate = (
                "? Planning has produced no trusted activity for "
                f"{(activity.inactivity_ms or 0) / 1000:.1f}s; checking the "
                "private stream and attributable tool state for another "
                f"{(activity.stall_grace_seconds or 0):g}s before interruption "
                f"({activity.policy_source})"
            )
        elif activity.kind is PlanningActivityKind.STALL_RECOVERED:
            intermediate = (
                "↻ Planning provider activity recovered during the "
                f"{(activity.stall_grace_seconds or 0):g}s grace period"
            )
        elif activity.kind is PlanningActivityKind.PROVIDER_STALLED:
            intermediate = (
                "! Planning provider remained silent for "
                f"{(activity.silence_seconds or 0):g}s; stall confirmed and the "
                "separate stopping transition follows"
            )
        if intermediate is not None:
            if self.visibility is RunEventVisibility.DETAILED or activity.kind in {
                PlanningActivityKind.INITIALIZATION_LIVENESS_DEGRADED,
                PlanningActivityKind.INITIALIZATION_STALL_SUSPECTED,
                PlanningActivityKind.INITIALIZATION_STALL_RECOVERED,
                PlanningActivityKind.INITIALIZATION_STALLED,
                PlanningActivityKind.FINALIZATION_STALL_SUSPECTED,
                PlanningActivityKind.FINALIZATION_STALL_RECOVERED,
                PlanningActivityKind.RESPONSE_FINALIZATION_STALLED,
                PlanningActivityKind.LIVENESS_DEGRADED,
                PlanningActivityKind.STALL_SUSPECTED,
                PlanningActivityKind.STALL_RECOVERED,
                PlanningActivityKind.PROVIDER_STALLED,
            }:
                self._print(intermediate)
            return

        if activity.kind is PlanningActivityKind.BUDGET_UPDATED:
            assert activity.budget_usage is not None
            assert activity.budget_ceiling_usd is not None
            usage = activity.budget_usage
            remaining = max(
                Decimal(0),
                activity.budget_ceiling_usd - usage.known_estimated_cost_usd,
            )
            source = (
                "unknown"
                if activity.pricing_source is None
                else activity.pricing_source.value
            )
            if self.visibility is RunEventVisibility.DETAILED:
                message = (
                    "  Task model spend: "
                    f"${usage.known_estimated_cost_usd:.6f} estimated / "
                    f"${activity.budget_ceiling_usd} authorized; "
                    f"${remaining:.6f} recorded remaining; price source {source}"
                )
            else:
                message = (
                    "  Planning spend: "
                    f"${usage.known_estimated_cost_usd:.6f} of "
                    f"${activity.budget_ceiling_usd} authorized "
                    f"· ${remaining:.6f} remaining"
                )
            self._print(message)
            return

        self.close()
        if activity.kind is PlanningActivityKind.RESPONSE_RECEIVED:
            duration = 0 if activity.duration_ms is None else activity.duration_ms
            status = (
                "unknown"
                if activity.execution_status is None
                else activity.execution_status.value
            )
            self._print(
                f"→ Planning response received in {duration / 1000:.1f}s ({status})"
            )
        elif activity.kind is PlanningActivityKind.CORRECTION_SCHEDULED:
            next_attempt = activity.attempt + 1
            attempt_label = (
                str(next_attempt)
                if activity.maximum_attempts is None
                else f"{next_attempt}/{activity.maximum_attempts}"
            )
            reasons = ", ".join(activity.correction_reasons) or "proposal validation"
            self._print(f"↻ Planning correction attempt {attempt_label}: {reasons}")
        elif activity.kind is PlanningActivityKind.PROPOSAL_REGENERATION_SCHEDULED:
            next_attempt = activity.attempt + 1
            attempt_label = (
                str(next_attempt)
                if activity.maximum_attempts is None
                else f"{next_attempt}/{activity.maximum_attempts}"
            )
            self._print(
                "↻ Planning proposal has widespread structural errors; "
                f"requesting one fresh proposal as attempt {attempt_label}"
            )
        elif activity.kind is PlanningActivityKind.SUBMISSION_EVIDENCE_RECOVERY:
            next_attempt = activity.attempt + 1
            attempt_label = (
                str(next_attempt)
                if activity.maximum_attempts is None
                else f"{next_attempt}/{activity.maximum_attempts}"
            )
            self._print(
                "↻ Planning response produced no attributable typed submission; "
                f"reissuing the same request once as attempt {attempt_label}"
            )
        elif activity.kind is PlanningActivityKind.MODEL_ROUTE_SWITCHED:
            self._print(
                "↻ Planning provider route failed with settled usage and no "
                f"accepted submission; switching to {activity.model}"
            )
        elif activity.kind is PlanningActivityKind.CLARIFICATION_SCHEDULED:
            dimension = (
                activity.clarification_dimension.value
                if activity.clarification_dimension is not None
                else (
                    "a product requirement"
                    if activity.clarification_category is None
                    else activity.clarification_category.value.replace("_", " ")
                )
            )
            self._print(
                "↻ Planning proposal needs a user decision; "
                f"requesting one focused {dimension} question"
            )
        else:
            self._print("✓ Planning response validated")

    def close(self) -> None:
        with self._lock:
            waiting = self._waiting
            self._waiting = None
            self._clear_live_locked()
        if waiting is not None:
            waiting.stop.set()
            assert waiting.thread is not None
            waiting.thread.join(
                timeout=min(
                    self.live_refresh_seconds
                    if self.live_enabled
                    else self.heartbeat_seconds,
                    0.2,
                )
            )

    def _start_waiting(
        self,
        activity: PlanningActivity,
        *,
        visible: str,
        heartbeat: str,
    ) -> None:
        attempt_label = (
            str(activity.attempt)
            if activity.maximum_attempts is None
            else f"{activity.attempt}/{activity.maximum_attempts}"
        )
        show_visible = not self.live_enabled and (
            self.visibility is RunEventVisibility.DETAILED
            or activity.kind
            in {
                PlanningActivityKind.WAITING_MODEL,
                PlanningActivityKind.PROVIDER_WAIT,
                PlanningActivityKind.TOOL_ACTIVE,
                PlanningActivityKind.FINALIZING_RESPONSE,
            }
        )
        with self._lock:
            previous = self._waiting
            if (
                previous is not None
                and activity.kind is not PlanningActivityKind.WAITING_MODEL
                and previous.activity.attempt == activity.attempt
                and previous.activity.model == activity.model
            ):
                changed = (
                    previous.activity.kind != activity.kind
                    or previous.message != heartbeat
                    or previous.attempt_label != attempt_label
                )
                if self.live_enabled and changed:
                    self._clear_live_locked()
                previous.activity = activity
                previous.message = heartbeat
                previous.attempt_label = attempt_label
                if self.live_enabled and changed:
                    self._draw_live_locked()
                reused = True
            else:
                reused = False
        if reused:
            if show_visible:
                self._print(visible)
            return

        self.close()
        stop = threading.Event()
        started = self.monotonic()
        observation = _PlanningProgressObservation(
            activity=activity,
            started=started,
            message=heartbeat,
            attempt_label=attempt_label,
            stop=stop,
        )
        observation.thread = threading.Thread(
            target=self._heartbeat,
            args=(observation,),
            name="sat-planning-progress",
            daemon=True,
        )
        with self._lock:
            self._waiting = observation
            if self.live_enabled:
                self._draw_live_locked()
        if show_visible:
            self._print(visible)
        observation.thread.start()

    def _heartbeat(
        self,
        observation: _PlanningProgressObservation,
    ) -> None:
        interval = (
            self.live_refresh_seconds if self.live_enabled else self.heartbeat_seconds
        )
        while not observation.stop.wait(interval):
            if self.live_enabled:
                with self._lock:
                    if self._waiting is not observation:
                        return
                    self._clear_live_locked()
                    self._draw_live_locked()
                continue
            elapsed = max(0, int(self.monotonic() - observation.started))
            minutes, seconds = divmod(elapsed, 60)
            self._print(
                f"  {observation.message} "
                f"(attempt {observation.attempt_label}): "
                f"{minutes:02d}:{seconds:02d} elapsed"
            )

    def _print(self, value: str) -> None:
        with self._lock:
            if self._dashboard is not None:
                self._dashboard.write(self._colorize(value, self._line_color(value)))
                self._dashboard.invalidate()
                return
            self._clear_live_locked()
            self.write(self._colorize(value, self._line_color(value)))
            self._draw_live_locked()

    def _draw_live_locked(self) -> None:
        if self._dashboard is not None:
            self._dashboard.invalidate()
            return
        self._write_live_lines_locked()

    def attach_dashboard(self, dashboard: TerminalDashboard | None) -> None:
        with self._lock:
            self._clear_live_locked()
            self._dashboard = dashboard

    def live_lines(self) -> list[str]:
        with self._lock:
            return self._live_lines_locked()

    def detail_lines(self) -> list[str]:
        with self._lock:
            return self._presentation_lines_locked()

    def _presentation_lines_locked(self) -> list[str]:
        if (
            not self.live_enabled
            or self.visibility is not RunEventVisibility.DETAILED
            or self._presentation is None
        ):
            return []
        detail = self._presentation
        lines = [self._colorize("Planning details", "1;36")]
        if detail.tool is not None:
            lines.append(
                self._colorize(
                    self._fit(
                        "Tool / command: " + detail.tool.label, self._terminal_columns()
                    ),
                    "35",
                )
            )
            lines.extend("  " + line for line in detail.tool.arguments.splitlines()[:1])
            lines.append(self._colorize("Result / output:", "34"))
            lines.extend(
                "  " + line
                for line in detail.tool.result.splitlines()[:1]
                or [
                    "completed; no text output"
                    if detail.tool.completed
                    else "waiting for the tool result"
                ]
            )
        lines.append(
            self._colorize(
                "Model " + ("stream:" if detail.streaming else "output:"), "36"
            )
        )
        lines.extend(
            "  " + line
            for line in detail.model_text.splitlines()[:2]
            or ["no visible text reported"]
        )
        return [
            self._fit(line, self._terminal_columns()) if "\x1b" not in line else line
            for line in lines
        ]

    def _write_live_lines_locked(self) -> None:
        lines = self._live_lines_locked()
        if self.output is None:
            return
        for line in lines:
            self.output.write(line + "\n")
        self.output.flush()
        self._live_line_count = len(lines)

    def _live_lines_locked(self) -> list[str]:
        if not self.live_enabled:
            return []
        if self._waiting is None:
            return (
                colorize_metrics(
                    (
                        self._fit(line, self._terminal_columns())
                        for line in self.metrics()
                    ),
                    color=self.color_enabled,
                )
                if self.metrics is not None
                and self.visibility is not RunEventVisibility.COMPACT
                else []
            )
        assert self.output is not None
        observation = self._waiting
        elapsed = max(0, int(self.monotonic() - observation.started))
        minutes, seconds = divmod(elapsed, 60)
        activity = observation.activity
        state = {
            PlanningActivityKind.WAITING_MODEL: "queued",
            PlanningActivityKind.INITIALIZING: "initializing",
            PlanningActivityKind.PROVIDER_WAIT: "waiting for model",
            PlanningActivityKind.TOOL_ACTIVE: "using tools",
            PlanningActivityKind.FINALIZING_RESPONSE: "finalizing response",
        }.get(activity.kind, "working")
        symbol = "●" if self.unicode_enabled else "*"
        branch = "├─" if self.unicode_enabled else "|-"
        end_branch = "└─" if self.unicode_enabled else "`-"
        dot = "·" if self.unicode_enabled else "|"
        width = self._terminal_columns()
        lines = [
            "",
            self._colorize(
                self._fit(
                    f"{symbol} Planning  {state}  {minutes:02d}:{seconds:02d}",
                    width,
                ),
                "1;33"
                if activity.kind
                in {
                    PlanningActivityKind.PROVIDER_WAIT,
                    PlanningActivityKind.WAITING_MODEL,
                }
                else "1;36",
            ),
            self._fit(
                f"  {branch} attempt {observation.attempt_label} {dot} "
                f"{activity.model}",
                width,
            ),
            self._colorize(
                self._fit(f"  {end_branch} {observation.message}", width),
                "2",
            ),
        ]
        if (
            self.visibility is not RunEventVisibility.COMPACT
            and self.metrics is not None
        ):
            lines = [
                *colorize_metrics(
                    (self._fit(line, width) for line in self.metrics()),
                    color=self.color_enabled,
                ),
                *lines,
            ]
        if self._dashboard is None:
            lines.extend(self._presentation_lines_locked())
        return [
            self._fit(line, width) if "\x1b" not in line else line for line in lines
        ]

    def _clear_live_locked(self) -> None:
        if not self.live_enabled or self._live_line_count == 0:
            return
        assert self.output is not None
        line_count = self._live_line_count
        self.output.write(f"\x1b[{line_count}A")
        for _ in range(line_count):
            self.output.write("\r\x1b[2K\x1b[1B")
        self.output.write(f"\x1b[{line_count}A")
        self.output.flush()
        self._live_line_count = 0

    def _colorize(self, value: str, code: str) -> str:
        if not self.color_enabled:
            return value
        return f"\x1b[{code}m{value}\x1b[0m"

    def _terminal_columns(self) -> int:
        if self.terminal_width is not None:
            return max(20, self.terminal_width())
        assert self.output is not None
        try:
            return max(20, os.get_terminal_size(self.output.fileno()).columns)
        except (AttributeError, OSError):
            return 80

    def _fit(self, value: str, width: int) -> str:
        if wcswidth(value) <= width:
            return value
        marker = "…" if self.unicode_enabled else "..."
        target = max(1, width - wcswidth(marker))
        result: list[str] = []
        used = 0
        for character in value:
            character_width = max(0, wcswidth(character))
            if used + character_width > target:
                break
            result.append(character)
            used += character_width
        return "".join(result) + marker

    def _output_supports_unicode(self) -> bool:
        if self.output is None:
            return True
        encoding = getattr(self.output, "encoding", None) or "utf-8"
        try:
            "●├─└─·…".encode(encoding)
        except (LookupError, UnicodeEncodeError):
            return False
        return True

    @staticmethod
    def _line_color(value: str) -> str:
        stripped = value.lstrip()
        if stripped.startswith(("✓", "→")):
            return "32"
        if stripped.startswith("!"):
            return "31"
        if stripped.startswith(("?", "↻")):
            return "33"
        if stripped.startswith(("■", "…")):
            return "36"
        return "2" if value.startswith("  ") else "36"


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Planning timestamps must include a timezone")
    return value.astimezone(UTC)


def _clean_text(value: str, *, label: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{label} must not be blank")
    return cleaned


def _clean_unique(values: tuple[str, ...], *, label: str) -> tuple[str, ...]:
    cleaned = tuple(value.strip() for value in values)
    if any(not value for value in cleaned):
        raise ValueError(f"{label} entries must not be blank")
    if len(cleaned) != len(set(cleaned)):
        raise ValueError(f"{label} entries must be unique")
    return cleaned


def _render_prefixed_text(prefix: str, value: str) -> tuple[str, ...]:
    """Render untrusted text without letting continuations escape their field."""

    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    visible = "".join(
        character
        if character == "\n"
        or unicodedata.category(character) not in {"Cc", "Cf", "Zl", "Zp"}
        else character.encode("unicode_escape").decode("ascii")
        for character in normalized
    )
    fragments = visible.split("\n")
    continuation = " " * len(prefix)
    return (
        prefix + fragments[0],
        *(continuation + fragment for fragment in fragments[1:]),
    )


def _safe_path(value: str) -> str:
    cleaned = value.strip()
    path = PurePosixPath(cleaned)
    if (
        not cleaned
        or "\\" in cleaned
        or path.is_absolute()
        or path == PurePosixPath(".")
        or ".." in path.parts
        or str(path) != cleaned
    ):
        raise ValueError("paths must be canonical safe relative POSIX paths")
    return cleaned


def _compile_task_dependency_projection(
    proposal: dict[str, object],
) -> tuple[str, ...]:
    """Compile cross-Agent task edges from the authoritative Agent DAG."""

    raw_agents = proposal.get("agents")
    raw_tasks = proposal.get("tasks")
    if not isinstance(raw_agents, list) or not isinstance(raw_tasks, list):
        return ()
    if not all(isinstance(agent, dict) for agent in raw_agents) or not all(
        isinstance(task, dict) for task in raw_tasks
    ):
        return ()

    agent_ids = [agent.get("id") for agent in raw_agents]
    task_ids = [task.get("id") for task in raw_tasks]
    if (
        not all(isinstance(agent_id, str) for agent_id in agent_ids)
        or len(agent_ids) != len(set(agent_ids))
        or not all(isinstance(task_id, str) for task_id in task_ids)
        or len(task_ids) != len(set(task_ids))
    ):
        return ()
    known_agents = set(agent_ids)
    known_tasks = set(task_ids)

    agent_dependencies: dict[str, tuple[str, ...]] = {}
    for agent_id, agent in zip(agent_ids, raw_agents, strict=True):
        dependencies = agent.get("dependencies", [])
        if not isinstance(dependencies, list) or not all(
            isinstance(item, str) for item in dependencies
        ):
            return ()
        if not set(dependencies).issubset(known_agents):
            return ()
        agent_dependencies[agent_id] = tuple(dependencies)

    task_owners: dict[str, str] = {}
    task_dependencies: dict[str, tuple[str, ...]] = {}
    for task_id, task in zip(task_ids, raw_tasks, strict=True):
        owner = task.get("owner_agent_id")
        dependencies = task.get("dependencies", [])
        if (
            not isinstance(owner, str)
            or owner not in known_agents
            or not isinstance(dependencies, list)
            or not all(isinstance(item, str) for item in dependencies)
            or not set(dependencies).issubset(known_tasks)
        ):
            return ()
        task_owners[task_id] = owner
        task_dependencies[task_id] = tuple(dependencies)

    def transitive_agent_dependencies(agent_id: str) -> set[str]:
        pending = list(agent_dependencies[agent_id])
        seen: set[str] = set()
        while pending:
            dependency = pending.pop()
            if dependency in seen:
                continue
            seen.add(dependency)
            pending.extend(agent_dependencies[dependency])
        return seen

    changed = False
    for task_id, task in zip(task_ids, raw_tasks, strict=True):
        owner = task_owners[task_id]
        direct_upstream_agents = set(agent_dependencies[owner])
        all_upstream_agents = transitive_agent_dependencies(owner)
        existing = task_dependencies[task_id]
        same_owner = [
            dependency for dependency in existing if task_owners[dependency] == owner
        ]
        derived_cross_agent = [
            candidate_id
            for candidate_id in task_ids
            if task_owners[candidate_id] in direct_upstream_agents
        ]
        unauthorized_cross_agent = [
            dependency
            for dependency in existing
            if task_owners[dependency] != owner
            and task_owners[dependency] not in all_upstream_agents
        ]
        canonical = list(
            dict.fromkeys(
                (*same_owner, *derived_cross_agent, *unauthorized_cross_agent)
            )
        )
        if list(existing) == canonical:
            continue
        task["dependencies"] = canonical
        changed = True
    if not changed:
        return ()
    return ("compiled cross-Agent task dependencies from the authoritative Agent DAG",)


def _normalize_planning_decision_relations(
    proposal: dict[str, object],
    product_dimensions: dict[str, object],
    *,
    user_inputs: Collection[str],
    changes: list[str],
) -> None:
    """Compile decision identities and user-grounded relations in one owner."""

    decisions = proposal.get("decisions")
    assumption_decision_ids = proposal.get("assumption_decision_ids")
    if isinstance(decisions, list):
        canonical_id_counts: dict[str, int] = {}
        for decision in decisions:
            decision_id = decision.get("id") if isinstance(decision, dict) else None
            if (
                isinstance(decision_id, str)
                and re.fullmatch(r"DECISION_[A-Za-z0-9_]+", decision_id) is not None
            ):
                canonical_id = decision_id.upper()
                canonical_id_counts[canonical_id] = (
                    canonical_id_counts.get(canonical_id, 0) + 1
                )
        for decision_index, decision in enumerate(decisions):
            if not isinstance(decision, dict):
                continue
            decision_id = decision.get("id")
            if (
                not isinstance(decision_id, str)
                or re.fullmatch(r"DECISION_[A-Za-z0-9_]+", decision_id) is None
            ):
                continue
            canonical_id = decision_id.upper()
            if (
                canonical_id == decision_id
                or canonical_id_counts.get(canonical_id) != 1
            ):
                continue
            decision["id"] = canonical_id
            changes.append(
                f"canonicalized proposal.decisions[{decision_index}].id as "
                f"{canonical_id}"
            )
        if isinstance(assumption_decision_ids, list):
            for reference_index, reference in enumerate(assumption_decision_ids):
                if (
                    not isinstance(reference, str)
                    or re.fullmatch(r"DECISION_[A-Za-z0-9_]+", reference) is None
                ):
                    continue
                canonical_id = reference.upper()
                if (
                    canonical_id == reference
                    or canonical_id_counts.get(canonical_id) != 1
                ):
                    continue
                assumption_decision_ids[reference_index] = canonical_id
                changes.append(
                    "canonicalized "
                    f"proposal.assumption_decision_ids[{reference_index}] as "
                    f"{canonical_id}"
                )

        explicit_sources_by_decision: dict[str, set[str]] = {}
        for dimension in ProductDefinitionDimension:
            item = product_dimensions.get(dimension.value)
            if not isinstance(item, dict):
                continue
            references = item.get("decision_ids")
            if not isinstance(references, list):
                continue
            for reference_index, reference in enumerate(references):
                if (
                    not isinstance(reference, str)
                    or re.fullmatch(r"DECISION_[A-Za-z0-9_]+", reference) is None
                ):
                    continue
                canonical_id = reference.upper()
                if (
                    canonical_id != reference
                    and canonical_id_counts.get(canonical_id) == 1
                ):
                    references[reference_index] = canonical_id
                    changes.append(
                        "canonicalized proposal.product_definition."
                        f"{dimension.value}.decision_ids[{reference_index}] as "
                        f"{canonical_id}"
                    )
                if item.get(
                    "disposition"
                ) == ProductDefinitionDisposition.EXPLICIT_INPUT.value and isinstance(
                    item.get("source"), str
                ):
                    explicit_sources_by_decision.setdefault(canonical_id, set()).add(
                        item["source"]
                    )

        explicit_product_sources = {
            (
                _PRODUCT_DIMENSION_DECISION_CATEGORY[dimension],
                _normalized_evidence_text(item["source"]),
            )
            for dimension in ProductDefinitionDimension
            if isinstance((item := product_dimensions.get(dimension.value)), dict)
            and item.get("disposition")
            == ProductDefinitionDisposition.EXPLICIT_INPUT.value
            and isinstance(item.get("source"), str)
            and item["source"].strip()
        }
        normalized_user_inputs = tuple(
            _normalized_evidence_text(value)
            for value in user_inputs
            if isinstance(value, str) and value.strip()
        )
        redundant_direct_product_decision_ids: set[str] = set()
        for decision_index, decision in enumerate(decisions):
            if not isinstance(decision, dict):
                continue
            category_value = decision.get("category")
            try:
                category = PlanningDecisionCategory(category_value)
            except (TypeError, ValueError):
                continue
            expected_authority = _DECISION_AUTHORITY[category]
            if decision.get("authority") != expected_authority.value:
                decision["authority"] = expected_authority.value
                changes.append(
                    "compiled proposal.decisions"
                    f"[{decision_index}].authority from category {category.value}"
                )

            provenance = decision.get("provenance")
            legacy_question_id = decision.get("question_id")
            if provenance is None:
                compiled_provenance: dict[str, str] | None = None
                if isinstance(legacy_question_id, str) and legacy_question_id:
                    compiled_provenance = {
                        "kind": PlanningDecisionProvenanceKind.RESOLVED_QUESTION.value,
                        "source": legacy_question_id,
                    }
                elif expected_authority is PlanningDecisionAuthority.PLANNER_PROPOSAL:
                    compiled_provenance = {
                        "kind": (
                            PlanningDecisionProvenanceKind.PLANNER_RECOMMENDATION.value
                        ),
                        "source": "planner",
                    }
                elif expected_authority is PlanningDecisionAuthority.AGENT_AUTONOMY:
                    compiled_provenance = {
                        "kind": PlanningDecisionProvenanceKind.AGENT_AUTONOMY.value,
                        "source": "agent",
                    }
                elif expected_authority is PlanningDecisionAuthority.USER:
                    decision_id = decision.get("id")
                    candidates = (
                        explicit_sources_by_decision.get(decision_id, set())
                        if isinstance(decision_id, str)
                        else set()
                    )
                    came_from_product_definition = bool(candidates)
                    summary = decision.get("summary")
                    if (
                        not candidates
                        and isinstance(summary, str)
                        and any(
                            _normalized_evidence_text(summary) in value
                            for value in normalized_user_inputs
                        )
                    ):
                        candidates = {summary}
                    if len(candidates) == 1:
                        compiled_provenance = {
                            "kind": PlanningDecisionProvenanceKind.EXPLICIT_INPUT.value,
                            "source": next(iter(candidates)),
                        }
                        decision_id = decision.get("id")
                        if came_from_product_definition and isinstance(
                            decision_id, str
                        ):
                            redundant_direct_product_decision_ids.add(decision_id)
                if compiled_provenance is not None:
                    decision["provenance"] = compiled_provenance
                    changes.append(
                        "compiled proposal.decisions"
                        f"[{decision_index}].provenance from existing decision source"
                    )
            effective_provenance = decision.get("provenance")
            if (
                isinstance(effective_provenance, dict)
                and effective_provenance.get("kind")
                == PlanningDecisionProvenanceKind.EXPLICIT_INPUT.value
                and isinstance(effective_provenance.get("source"), str)
                and len(effective_provenance["source"])
                <= MAX_PLANNING_DECISION_SUMMARY_CHARACTERS
                and decision.get("summary") != effective_provenance["source"]
            ):
                decision["summary"] = effective_provenance["source"]
                changes.append(
                    "compiled proposal.decisions"
                    f"[{decision_index}].summary from exact direct-input source"
                )
            if (
                isinstance(decision.get("id"), str)
                and isinstance(effective_provenance, dict)
                and effective_provenance.get("kind")
                == PlanningDecisionProvenanceKind.EXPLICIT_INPUT.value
                and isinstance(effective_provenance.get("source"), str)
                and (
                    category,
                    _normalized_evidence_text(effective_provenance["source"]),
                )
                in explicit_product_sources
            ):
                redundant_direct_product_decision_ids.add(decision["id"])
            if (
                isinstance(legacy_question_id, str)
                and isinstance(decision.get("provenance"), dict)
                and decision["provenance"].get("kind")
                == PlanningDecisionProvenanceKind.RESOLVED_QUESTION.value
                and decision["provenance"].get("source") == legacy_question_id
            ):
                del decision["question_id"]
                changes.append(
                    f"retired legacy proposal.decisions[{decision_index}].question_id"
                )

        for dimension in ProductDefinitionDimension:
            item = product_dimensions.get(dimension.value)
            if not isinstance(item, dict):
                continue
            references = item.get("decision_ids")
            if (
                item.get("disposition")
                == ProductDefinitionDisposition.EXPLICIT_INPUT.value
                and isinstance(references, list)
                and references
                and (item.get("requirement_ids") or item.get("criterion_ids"))
            ):
                item["decision_ids"] = []
                changes.append(
                    "removed redundant decision references from "
                    f"proposal.product_definition.{dimension.value}"
                )

        remaining_decision_references = {
            reference
            for dimension in ProductDefinitionDimension
            if isinstance((item := product_dimensions.get(dimension.value)), dict)
            and isinstance(item.get("decision_ids"), list)
            for reference in item["decision_ids"]
            if isinstance(reference, str)
        }
        if isinstance(assumption_decision_ids, list):
            remaining_decision_references.update(
                reference
                for reference in assumption_decision_ids
                if isinstance(reference, str)
            )
        retained_decisions: list[object] = []
        for decision_index, decision in enumerate(decisions):
            decision_id = decision.get("id") if isinstance(decision, dict) else None
            if (
                isinstance(decision_id, str)
                and decision_id in redundant_direct_product_decision_ids
                and decision_id not in remaining_decision_references
            ):
                changes.append(
                    "removed redundant direct-input decision "
                    f"{decision_id} from proposal.decisions[{decision_index}]"
                )
                continue
            retained_decisions.append(decision)
        proposal["decisions"] = retained_decisions


def _compile_atomic_requirement_relations(
    proposal: dict[str, object], changes: list[str]
) -> None:
    """Compile model-authored requirement atoms without changing their authority."""

    requirements = proposal.get("requirements")
    if isinstance(requirements, list) and any(
        isinstance(item, dict) for item in requirements
    ):
        if not all(isinstance(item, dict) for item in requirements):
            raise _planning_context_invariant(
                "planning_requirement_atom_shape",
                (
                    "proposal requirements must be one array of atomic objects; "
                    "string and object entries cannot be mixed"
                ),
                paths=("/proposal/requirements",),
            )
        compiled_requirements: list[ProposedRequirement] = []
        for requirement_index, item in enumerate(requirements):
            try:
                compiled_requirements.append(ProposedRequirement.model_validate(item))
            except ValidationError as error:
                raise _planning_context_invariant(
                    "planning_requirement_atom_schema",
                    (
                        f"proposal requirement {requirement_index} must contain "
                        "exactly one stable REQ_ id and one non-empty description: "
                        f"{_safe_validation_detail(error)}"
                    ),
                    paths=(f"/proposal/requirements/{requirement_index}",),
                ) from error
        compiled_ids = tuple(item.id for item in compiled_requirements)
        compiled_descriptions = tuple(
            item.description for item in compiled_requirements
        )
        if len(compiled_ids) != len(set(compiled_ids)):
            raise _planning_context_invariant(
                "planning_requirement_atom_id_unique",
                "proposal requirement objects must use unique stable REQ_ IDs",
                paths=("/proposal/requirements",),
            )
        if len(compiled_descriptions) != len(set(compiled_descriptions)):
            raise _planning_context_invariant(
                "planning_requirement_atom_description_unique",
                "proposal requirement objects must use unique descriptions",
                paths=("/proposal/requirements",),
            )
        proposal["requirements"] = list(compiled_descriptions)
        proposal["requirement_ids"] = list(compiled_ids)
        requirements = proposal["requirements"]
        changes.append(
            "compiled atomic proposal.requirements into canonical descriptions "
            "and stable IDs"
        )
    requirement_ids = proposal.get("requirement_ids")
    if (
        isinstance(requirements, list)
        and isinstance(requirement_ids, list)
        and len(requirements) == len(requirement_ids)
    ):
        for requirement_index, (description, requirement_id) in enumerate(
            zip(requirements, requirement_ids, strict=True)
        ):
            if (
                not isinstance(description, str)
                or not isinstance(requirement_id, str)
                or re.fullmatch(r"REQ_[A-Z0-9_]+", requirement_id) is None
            ):
                continue
            canonical_description = strip_redundant_stable_id_prefix(
                description,
                requirement_id,
            )
            if canonical_description != description:
                requirements[requirement_index] = canonical_description
                changes.append(
                    "removed redundant stable ID prefix from "
                    f"proposal.requirements[{requirement_index}]"
                )


def _compile_atomic_assumption_relations(
    proposal: dict[str, object], changes: list[str]
) -> None:
    """Compile assumption atoms and their explicit decision references."""

    assumptions = proposal.get("assumptions")
    if isinstance(assumptions, list) and (
        not assumptions or any(isinstance(item, dict) for item in assumptions)
    ):
        if not all(isinstance(item, dict) for item in assumptions):
            raise _planning_context_invariant(
                "planning_assumption_atom_shape",
                (
                    "proposal assumptions must be one array of atomic objects; "
                    "string and object entries cannot be mixed"
                ),
                paths=("/proposal/assumptions",),
            )
        compiled_assumptions: list[ProposedAssumption] = []
        for assumption_index, item in enumerate(assumptions):
            try:
                compiled_assumptions.append(ProposedAssumption.model_validate(item))
            except ValidationError as error:
                raise _planning_context_invariant(
                    "planning_assumption_atom_schema",
                    (
                        f"proposal assumption {assumption_index} must contain "
                        "exactly one statement and one stable autonomous decision "
                        f"reference: {_safe_validation_detail(error)}"
                    ),
                    paths=(f"/proposal/assumptions/{assumption_index}",),
                ) from error
        compiled_statements = tuple(item.statement for item in compiled_assumptions)
        if len(compiled_statements) != len(set(compiled_statements)):
            raise _planning_context_invariant(
                "planning_assumption_atom_statement_unique",
                "proposal assumption objects must use unique statements",
                paths=("/proposal/assumptions",),
            )
        proposal["assumptions"] = list(compiled_statements)
        proposal["assumption_decision_ids"] = [
            item.decision_id for item in compiled_assumptions
        ]
        changes.append(
            "compiled atomic proposal.assumptions into canonical statements "
            "and autonomous decision references"
        )


def _compile_product_dimension_sources(
    proposal: dict[str, object],
    *,
    question_answers: Mapping[str, str] | None,
    question_dimension_values: Mapping[str, Mapping[ProductDefinitionDimension, str]]
    | None,
    changes: list[str],
) -> dict[str, object]:
    """Bind answered dimensions to exact user sources and trim inert links."""

    product_definition = proposal.get("product_definition")
    product_dimensions = (
        product_definition if isinstance(product_definition, dict) else {}
    )
    for dimension in ProductDefinitionDimension:
        if dimension is ProductDefinitionDimension.DELIVERY_MATURITY:
            continue
        item = product_dimensions.get(dimension.value)
        if (
            not isinstance(item, dict)
            or item.get("disposition")
            != ProductDefinitionDisposition.RESOLVED_QUESTION.value
            or not isinstance((question_id := item.get("source")), str)
        ):
            continue
        answer = None if question_answers is None else question_answers.get(question_id)
        dimension_values = (
            {}
            if question_dimension_values is None
            else question_dimension_values.get(question_id, {})
        )
        resolved_answer = dimension_values.get(dimension, answer)
        if (
            resolved_answer is None
            or not resolved_answer.strip()
            or len(resolved_answer.strip()) > 1000
            or item.get("statement") == resolved_answer.strip()
        ):
            continue
        item["statement"] = resolved_answer.strip()
        changes.append(
            "compiled proposal.product_definition."
            f"{dimension.value}.statement from exact question answer"
        )
    for dimension in ProductDefinitionDimension:
        if dimension is ProductDefinitionDimension.PRIMARY_WORKFLOW:
            # Core workflow materiality is never normalized away. Preserve the
            # proposed trace so current validation can request an atomic repair.
            continue
        item = product_dimensions.get(dimension.value)
        if (
            not isinstance(item, dict)
            or item.get("disposition")
            != ProductDefinitionDisposition.NOT_MATERIAL.value
        ):
            continue
        removed_references = False
        for field_name in ("requirement_ids", "criterion_ids", "decision_ids"):
            references = item.get(field_name)
            if isinstance(references, list) and references:
                item[field_name] = []
                removed_references = True
        if removed_references:
            changes.append(
                "removed downstream references from not-material "
                f"proposal.product_definition.{dimension.value}"
            )

    return product_dimensions


def _deconflict_profile_criteria(
    proposal: dict[str, object],
    profile_criterion_ids: Collection[str],
    changes: list[str],
) -> None:
    """Keep Controller-owned criteria distinct from model-authored coverage."""

    acceptance_criteria = proposal.get("acceptance_criteria")
    tasks = proposal.get("tasks")
    controller_owned_ids = set(profile_criterion_ids)
    if isinstance(acceptance_criteria, list) and controller_owned_ids:

        def string_list(value: object) -> tuple[str, ...]:
            return (
                tuple(item for item in value if isinstance(item, str))
                if isinstance(value, list)
                else ()
            )

        criterion_ids = [
            criterion.get("id") if isinstance(criterion, dict) else None
            for criterion in acceptance_criteria
        ]
        criterion_id_counts = {
            criterion_id: criterion_ids.count(criterion_id)
            for criterion_id in criterion_ids
            if isinstance(criterion_id, str)
        }
        declared_requirement_ids = set(string_list(proposal.get("requirement_ids")))
        covered_requirement_ids = {
            requirement_id
            for criterion in acceptance_criteria
            if isinstance(criterion, dict)
            and criterion.get("id") not in controller_owned_ids
            for requirement_id in string_list(criterion.get("requirement_ids"))
        }
        uncovered_requirement_ids = declared_requirement_ids - covered_requirement_ids
        deconfliction_candidates = [
            (
                criterion_index,
                set(string_list(criterion.get("requirement_ids"))),
            )
            for criterion_index, criterion in enumerate(acceptance_criteria)
            if isinstance(criterion, dict)
            and isinstance(criterion.get("id"), str)
            and criterion["id"] in controller_owned_ids
            and criterion_id_counts[criterion["id"]] == 1
        ]
        retained_collision_indexes: set[int] = set()
        while uncovered_requirement_ids:
            eligible = [
                (index, requirements)
                for index, requirements in deconfliction_candidates
                if index not in retained_collision_indexes
                and requirements & uncovered_requirement_ids
            ]
            if not eligible:
                break
            selected_index, selected_requirements = min(
                eligible,
                key=lambda item: (
                    -len(item[1] & uncovered_requirement_ids),
                    item[0],
                ),
            )
            retained_collision_indexes.add(selected_index)
            uncovered_requirement_ids -= selected_requirements

        used_criterion_ids = {
            criterion_id
            for criterion_id in criterion_ids
            if isinstance(criterion_id, str)
        } | controller_owned_ids
        renamed_criterion_ids: dict[str, str] = {}
        retained_criteria: list[object] = []
        for criterion_index, criterion in enumerate(acceptance_criteria):
            criterion_id = criterion.get("id") if isinstance(criterion, dict) else None
            if isinstance(criterion_id, str) and criterion_id in controller_owned_ids:
                if criterion_index in retained_collision_indexes:
                    suffix = (
                        criterion_id.removeprefix("AC_")
                        if criterion_id.startswith("AC_")
                        else criterion_id
                    )
                    base_id = f"AC_TASK_{suffix}"
                    replacement_id = base_id
                    counter = 2
                    while replacement_id in used_criterion_ids:
                        replacement_id = f"{base_id}_{counter}"
                        counter += 1
                    assert isinstance(criterion, dict)
                    criterion["id"] = replacement_id
                    used_criterion_ids.add(replacement_id)
                    renamed_criterion_ids[criterion_id] = replacement_id
                    retained_criteria.append(criterion)
                    changes.append(
                        f"deconflicted model criterion {criterion_id} as "
                        f"{replacement_id} from controller-owned profile ID"
                    )
                    continue
                changes.append(
                    "removed controller-owned profile criterion "
                    f"{criterion_id} from proposal.acceptance_criteria"
                    f"[{criterion_index}]"
                )
                continue
            retained_criteria.append(criterion)
        proposal["acceptance_criteria"] = retained_criteria
        if isinstance(tasks, list) and renamed_criterion_ids:
            for task in tasks:
                if not isinstance(task, dict):
                    continue
                bindings = task.get("acceptance_criteria")
                if not isinstance(bindings, list):
                    continue
                expanded_bindings: list[object] = []
                for binding in bindings:
                    replacement = renamed_criterion_ids.get(binding)
                    if replacement is not None:
                        expanded_bindings.append(replacement)
                    expanded_bindings.append(binding)
                deduplicated_bindings: list[object] = []
                for binding in expanded_bindings:
                    if binding not in deduplicated_bindings:
                        deduplicated_bindings.append(binding)
                task["acceptance_criteria"] = deduplicated_bindings


def _canonicalize_proposed_workspace_paths(
    proposal: dict[str, object], changes: list[str]
) -> None:
    """Normalize only safe task and Agent path presentation variants."""

    tasks = proposal.get("tasks")
    agents = proposal.get("agents")
    if isinstance(tasks, list):
        for task_index, task in enumerate(tasks):
            if not isinstance(task, dict):
                continue
            paths = task.get("expected_paths")
            if not isinstance(paths, list):
                continue
            for path_index, value in enumerate(paths):
                canonical = canonicalize_model_path(value)
                if canonical != value:
                    paths[path_index] = canonical
                    changes.append(
                        "canonicalized "
                        f"proposal.tasks[{task_index}].expected_paths[{path_index}]"
                    )
    if isinstance(agents, list):
        for agent_index, agent in enumerate(agents):
            if not isinstance(agent, dict) or "workspace_scope" not in agent:
                continue
            value = agent["workspace_scope"]
            canonical = canonicalize_model_path(value)
            if canonical != value:
                agent["workspace_scope"] = canonical
                changes.append(
                    f"canonicalized proposal.agents[{agent_index}].workspace_scope"
                )


def _normalize_planning_response_payload(
    payload: dict[str, object],
    *,
    profile_criterion_ids: Collection[str] = (),
    user_inputs: Collection[str] = (),
    question_answers: Mapping[str, str] | None = None,
    question_dimension_values: Mapping[
        str,
        Mapping[ProductDefinitionDimension, str],
    ]
    | None = None,
) -> tuple[dict[str, object], tuple[str, ...]]:
    """Apply bounded semantic-preserving normalization before strict validation."""

    profile_criterion_ids = tuple(profile_criterion_ids)
    normalized: dict[str, object] = json.loads(json.dumps(payload))
    changes: list[str] = []
    normalized, envelope_changes = normalize_response_envelope(
        normalized,
        body_types=(
            (PlanningResponseKind.QUESTION.value, PlanningQuestion),
            (PlanningResponseKind.PROPOSAL.value, PlanningProposalBody),
        ),
    )
    changes.extend(envelope_changes)

    question = normalized.get("question")
    if isinstance(question, dict):
        options = question.get("options")
        if isinstance(options, list):
            for index, option in enumerate(options):
                if not isinstance(option, dict):
                    continue
                description = option.get("description")
                if not isinstance(description, str):
                    continue
                cleaned = description.strip()
                if cleaned != description:
                    option["description"] = cleaned
                    changes.append(
                        f"trimmed question.options[{index}].description whitespace"
                    )
                if len(cleaned) > PLANNING_OPTION_DESCRIPTION_MAX_LENGTH:
                    clipped = cleaned[
                        : PLANNING_OPTION_DESCRIPTION_MAX_LENGTH - 1
                    ].rstrip()
                    option["description"] = clipped + "…"
                    changes.append(
                        f"shortened question.options[{index}].description to "
                        f"{PLANNING_OPTION_DESCRIPTION_MAX_LENGTH} characters"
                    )
        try:
            question_category = PlanningDecisionCategory(
                question.get("decision_category")
            )
        except (TypeError, ValueError):
            question_category = None
        if question_category is not None:
            expected_owner = _DECISION_AUTHORITY[question_category]
            if question.get("decision_owner") != expected_owner.value:
                question["decision_owner"] = expected_owner.value
                changes.append(
                    "compiled question.decision_owner from category "
                    f"{question_category.value}"
                )

    proposal = normalized.get("proposal")
    if not isinstance(proposal, dict):
        return normalized, tuple(changes)
    changes.extend(_compile_task_dependency_projection(proposal))
    _compile_atomic_requirement_relations(proposal, changes)
    _compile_atomic_assumption_relations(proposal, changes)

    product_dimensions = _compile_product_dimension_sources(
        proposal,
        question_answers=question_answers,
        question_dimension_values=question_dimension_values,
        changes=changes,
    )
    _normalize_planning_decision_relations(
        proposal, product_dimensions, user_inputs=user_inputs, changes=changes
    )
    _deconflict_profile_criteria(proposal, profile_criterion_ids, changes)
    _canonicalize_proposed_workspace_paths(proposal, changes)
    changes.extend(_compile_unique_specialist_verifier_projection(proposal))
    changes.extend(
        _compile_review_task_scope_projection(
            proposal,
            profile_criterion_ids=profile_criterion_ids,
        )
    )
    return normalized, tuple(changes)


def _compile_unique_specialist_verifier_projection(
    proposal: dict[str, object],
) -> tuple[str, ...]:
    """Project mandatory Review ownership when one specialist uniquely satisfies it."""

    raw_agents = proposal.get("agents")
    raw_criteria = proposal.get("acceptance_criteria")
    raw_definition = proposal.get("product_definition")
    if (
        not isinstance(raw_agents, list)
        or not isinstance(raw_criteria, list)
        or not isinstance(raw_definition, dict)
        or not all(isinstance(item, dict) for item in raw_agents)
        or not all(isinstance(item, dict) for item in raw_criteria)
    ):
        return ()
    try:
        agents = tuple(ProposedAgent.model_validate(item) for item in raw_agents)
        criteria = tuple(
            ProposedCriterion.model_validate(item) for item in raw_criteria
        )
        definition = ProductDefinition.model_validate(raw_definition)
    except (ValidationError, ValueError):
        return ()

    reviewers = tuple(
        agent for agent in agents if agent.capability is AgentCapability.REVIEW
    )
    agents_by_id = {agent.id: agent for agent in agents}
    reviewer_ids = {agent.id for agent in reviewers}
    changes: list[str] = []
    for criterion_index, (raw_criterion, criterion) in enumerate(
        zip(raw_criteria, criteria, strict=True)
    ):
        current_verifiers = raw_criterion.get("verification_agent_ids")
        if (
            not isinstance(current_verifiers, list)
            or not all(isinstance(item, str) for item in current_verifiers)
            or not set(current_verifiers).issubset(agents_by_id)
        ):
            continue
        try:
            required_authority = _specialized_review_authority(
                criterion,
                definition,
            )
        except ValueError:
            continue
        if required_authority is None:
            continue
        matching = tuple(
            agent
            for agent in reviewers
            if specialization_contract(agent.specialization).acceptance_authority
            is required_authority
        )
        if len(matching) != 1:
            continue
        expected_verifiers = [
            agent_id for agent_id in current_verifiers if agent_id not in reviewer_ids
        ]
        expected_verifiers.append(matching[0].id)
        if current_verifiers == expected_verifiers:
            continue
        raw_criterion["verification_agent_ids"] = expected_verifiers
        changes.append(
            "compiled proposal.acceptance_criteria"
            f"[{criterion_index}].verification_agent_ids from the unique "
            f"{required_authority.value} Review authority"
        )
    return tuple(changes)


def _compile_review_task_scope_projection(
    proposal: dict[str, object],
    *,
    profile_criterion_ids: Collection[str] = (),
) -> tuple[str, ...]:
    """Remove known criterion bindings outside each compiled Review scope."""

    raw_agents = proposal.get("agents")
    raw_criteria = proposal.get("acceptance_criteria")
    raw_definition = proposal.get("product_definition")
    raw_tasks = proposal.get("tasks")
    if (
        not isinstance(raw_agents, list)
        or not isinstance(raw_criteria, list)
        or not isinstance(raw_tasks, list)
        or not all(isinstance(item, dict) for item in raw_agents)
        or not all(isinstance(item, dict) for item in raw_criteria)
        or not all(isinstance(item, dict) for item in raw_tasks)
    ):
        return ()
    try:
        agents = tuple(ProposedAgent.model_validate(item) for item in raw_agents)
        criteria = tuple(
            ProposedCriterion.model_validate(item) for item in raw_criteria
        )
        definition = (
            None
            if raw_definition is None
            else ProductDefinition.model_validate(raw_definition)
        )
        tasks = tuple(ProposedTask.model_validate(item) for item in raw_tasks)
    except (ValidationError, ValueError):
        return ()

    scopes, _ = _resolve_review_scope_assignments(
        criteria=criteria,
        definition=definition,
        agents=agents,
        profile_criterion_ids=profile_criterion_ids,
    )
    known_criteria = {criterion.id for criterion in criteria} | set(
        profile_criterion_ids
    )
    changes: list[str] = []
    for task_index, (raw_task, task) in enumerate(zip(raw_tasks, tasks, strict=True)):
        scope = scopes.get(task.owner_agent_id)
        if scope is None:
            continue
        allowed = set(scope)
        projected = [
            criterion_id
            for criterion_id in task.acceptance_criteria
            if criterion_id not in known_criteria or criterion_id in allowed
        ]
        if not projected or projected == list(task.acceptance_criteria):
            continue
        raw_task["acceptance_criteria"] = projected
        changes.append(
            "compiled proposal.tasks"
            f"[{task_index}].acceptance_criteria from {task.owner_agent_id}'s "
            "Review scope"
        )
    return tuple(changes)


def _preserve_tasks_during_writer_coverage_correction(
    payload: dict[str, object],
    plan: SemanticCorrectionPlan,
) -> tuple[dict[str, object], tuple[str, ...]]:
    """Keep task intent and existing bindings when only writer coverage is open."""

    if "/proposal/tasks" not in plan.evidence.target_paths:
        return payload, ()
    model_issues = tuple(
        issue
        for issue in plan.diagnostic.issues
        if issue.authority is ResponseIssueAuthority.MODEL
    )
    if not model_issues or any(
        issue.invariant_id != "planning_writer_criterion_coverage"
        for issue in model_issues
    ):
        return payload, ()
    base_proposal = plan.base_payload.get("proposal")
    corrected_proposal = payload.get("proposal")
    if not isinstance(base_proposal, dict) or not isinstance(corrected_proposal, dict):
        return payload, ()
    base_tasks = base_proposal.get("tasks")
    corrected_tasks = corrected_proposal.get("tasks")
    base_agents = base_proposal.get("agents")
    if (
        not isinstance(base_tasks, list)
        or not isinstance(base_agents, list)
        or not all(isinstance(item, dict) for item in base_tasks)
    ):
        return payload, ()
    if (
        not isinstance(corrected_tasks, list)
        or not all(isinstance(item, dict) for item in corrected_tasks)
        or len(base_tasks) != len(corrected_tasks)
    ):
        raise SemanticCorrectionSubmissionError(
            "writer coverage correction changed the task collection shape",
            plan=plan,
            paths=("/proposal/tasks",),
        )
    try:
        tasks = tuple(ProposedTask.model_validate(item) for item in base_tasks)
        agents = tuple(ProposedAgent.model_validate(item) for item in base_agents)
    except ValidationError:
        return payload, ()
    writer_ids = {
        agent.id
        for agent in agents
        if agent.capability
        in {AgentCapability.IMPLEMENTATION, AgentCapability.INTEGRATION}
    }
    if any(
        item.get("id") != task.id or item.get("owner_agent_id") != task.owner_agent_id
        for item, task in zip(corrected_tasks, tasks, strict=True)
    ):
        raise SemanticCorrectionSubmissionError(
            "writer coverage correction changed task identity or owner",
            plan=plan,
            paths=("/proposal/tasks",),
        )

    projected_tasks = deepcopy(base_tasks)
    for index, task in enumerate(tasks):
        if task.owner_agent_id not in writer_ids:
            continue
        submitted = corrected_tasks[index].get("acceptance_criteria")
        if not isinstance(submitted, list) or not all(
            isinstance(item, str) for item in submitted
        ):
            raise SemanticCorrectionSubmissionError(
                "writer coverage correction requires criterion ID arrays",
                plan=plan,
                paths=("/proposal/tasks",),
            )
        if len(set(submitted)) != len(submitted):
            raise SemanticCorrectionSubmissionError(
                "writer coverage correction repeated a criterion ID",
                plan=plan,
                paths=("/proposal/tasks",),
            )
        projected_tasks[index]["acceptance_criteria"] = list(
            dict.fromkeys((*task.acceptance_criteria, *submitted))
        )
    if projected_tasks == corrected_tasks:
        return payload, ()
    corrected_proposal["tasks"] = projected_tasks
    return payload, (
        "preserved task intent and existing criterion bindings during writer "
        "coverage correction",
    )


def _preserve_agents_during_missing_specialist_correction(
    payload: dict[str, object],
    plan: SemanticCorrectionPlan,
    *,
    profile_criterion_ids: Collection[str] = (),
) -> tuple[dict[str, object], tuple[str, ...]]:
    """Keep already valid Agents while a correction adds missing specialists."""

    agent_path = "/proposal/agents"
    if agent_path not in plan.evidence.target_paths:
        return payload, ()
    agent_issues = tuple(
        issue
        for issue in plan.diagnostic.issues
        if issue.authority is ResponseIssueAuthority.MODEL
        and (
            issue.path == agent_path
            or issue.path.startswith(f"{agent_path}/")
            or agent_path.startswith(f"{issue.path.rstrip('/')}/")
            # An ambiguous general Review owner is reported at the criterion
            # reference, but may still require changing the Agent collection.
            or issue.invariant_id == "planning_criterion_review_scope_ambiguous"
        )
    )
    if not agent_issues or any(
        issue.invariant_id != "planning_criterion_specialist_required"
        for issue in agent_issues
    ):
        return payload, ()
    required_authorities = {
        AcceptanceAuthority(subject.identifier)
        for issue in agent_issues
        for subject in issue.subjects
        if subject.kind is ResponseIssueSubjectKind.CAPABILITY
        and subject.identifier
        in {
            AcceptanceAuthority.SECURITY.value,
            AcceptanceAuthority.USER_EXPERIENCE.value,
        }
    }
    if not required_authorities:
        return payload, ()

    base_proposal = plan.base_payload.get("proposal")
    corrected_proposal = payload.get("proposal")
    if not isinstance(base_proposal, dict) or not isinstance(corrected_proposal, dict):
        return payload, ()
    raw_base_agents = base_proposal.get("agents")
    raw_corrected_agents = corrected_proposal.get("agents")
    raw_criteria = base_proposal.get("acceptance_criteria")
    raw_corrected_criteria = corrected_proposal.get("acceptance_criteria")
    raw_definition = base_proposal.get("product_definition")
    if (
        not isinstance(raw_base_agents, list)
        or not isinstance(raw_corrected_agents, list)
        or not isinstance(raw_criteria, list)
        or not isinstance(raw_corrected_criteria, list)
        or not all(isinstance(item, dict) for item in raw_base_agents)
        or not all(isinstance(item, dict) for item in raw_corrected_agents)
        or not all(isinstance(item, dict) for item in raw_criteria)
        or not all(isinstance(item, dict) for item in raw_corrected_criteria)
    ):
        return payload, ()
    try:
        base_agents = tuple(
            ProposedAgent.model_validate(item) for item in raw_base_agents
        )
        corrected_agents = tuple(
            ProposedAgent.model_validate(item) for item in raw_corrected_agents
        )
        criteria = tuple(
            ProposedCriterion.model_validate(item) for item in raw_criteria
        )
        corrected_criteria = tuple(
            ProposedCriterion.model_validate(item) for item in raw_corrected_criteria
        )
        definition = (
            None
            if raw_definition is None
            else ProductDefinition.model_validate(raw_definition)
        )
    except (ValidationError, ValueError):
        return payload, ()
    if len({agent.id for agent in base_agents}) != len(base_agents) or len(
        {agent.id for agent in corrected_agents}
    ) != len(corrected_agents):
        return payload, ()
    if any(
        sum(
            specialization_contract(agent.specialization).acceptance_authority
            is authority
            for agent in base_agents
            if agent.capability is AgentCapability.REVIEW
        )
        != 0
        for authority in required_authorities
    ):
        # Resolving duplicate matching specialists may require removing or
        # changing an existing Agent, so this monotonic projection is not safe.
        return payload, ()

    review_scopes, _ = _resolve_review_scope_assignments(
        criteria=criteria,
        definition=definition,
        agents=base_agents,
        profile_criterion_ids=profile_criterion_ids,
    )
    preserved_ids = {
        agent.id
        for agent in base_agents
        if agent.capability is not AgentCapability.REVIEW
        or bool(review_scopes.get(agent.id))
    }
    preserved = [
        deepcopy(raw_agent)
        for raw_agent, agent in zip(raw_base_agents, base_agents, strict=True)
        if agent.id in preserved_ids
    ]
    base_by_id = dict(
        zip((agent.id for agent in base_agents), raw_base_agents, strict=True)
    )
    implementation_ids = tuple(
        agent.id
        for agent in base_agents
        if agent.capability
        in {AgentCapability.IMPLEMENTATION, AgentCapability.INTEGRATION}
    )
    corrected_ids = {agent.id for agent in corrected_agents}
    used_ids = set(preserved_ids)
    additions: list[dict[str, object]] = []
    normalizations: list[str] = []

    def specialist_addition(
        raw_agent: dict[str, object],
        agent: ProposedAgent,
        *,
        specialist_id: str,
        authority: AcceptanceAuthority,
    ) -> dict[str, object]:
        addition = deepcopy(raw_agent)
        addition["id"] = specialist_id
        dependencies = list(
            dict.fromkeys(
                dependency
                for dependency in agent.dependencies
                if dependency in preserved_ids and dependency != specialist_id
            )
        )
        dependencies.extend(
            implementation_id
            for implementation_id in implementation_ids
            if implementation_id != specialist_id
            and implementation_id not in dependencies
        )
        if dependencies != list(agent.dependencies):
            addition["dependencies"] = dependencies
            normalizations.append(
                f"compiled added {authority.value} Review Agent dependencies "
                "from existing implementation paths"
            )
        return addition

    for raw_agent, agent in zip(
        raw_corrected_agents,
        corrected_agents,
        strict=True,
    ):
        authority = specialization_contract(agent.specialization).acceptance_authority
        if agent.id not in preserved_ids:
            if (
                agent.capability is not AgentCapability.REVIEW
                or authority not in required_authorities
            ):
                continue
            additions.append(
                specialist_addition(
                    raw_agent,
                    agent,
                    specialist_id=agent.id,
                    authority=authority,
                )
            )
            used_ids.add(agent.id)
            continue
        if raw_agent == base_by_id[agent.id]:
            continue
        if (
            agent.capability is not AgentCapability.REVIEW
            or authority not in required_authorities
        ):
            continue

        # A full-array correction sometimes expresses an addition by changing a
        # retained Agent in place. Preserve that Agent's accepted work and turn
        # the unambiguous specialist definition into a collision-free addition.
        # Prefer the one new ID already used by the affected criterion relations;
        # otherwise allocate a deterministic opaque ID and let the unique-owner
        # projection bind the criteria below.
        referenced_new_ids_list: list[str] = []
        for criterion in corrected_criteria:
            try:
                criterion_authority = _specialized_review_authority(
                    criterion,
                    definition,
                )
            except ValueError:
                continue
            if criterion_authority is not authority:
                continue
            referenced_new_ids_list.extend(
                verifier_id
                for verifier_id in criterion.verification_agent_ids
                if verifier_id not in corrected_ids and verifier_id not in used_ids
            )
        referenced_new_ids = tuple(dict.fromkeys(referenced_new_ids_list))
        preferred_id = (
            referenced_new_ids[0]
            if len(referenced_new_ids) == 1
            else (
                "security_reviewer"
                if authority is AcceptanceAuthority.SECURITY
                else "experience_reviewer"
            )
        )
        specialist_id = preferred_id
        suffix = 2
        while specialist_id in used_ids:
            specialist_id = f"{preferred_id}_{suffix}"
            suffix += 1
        additions.append(
            specialist_addition(
                raw_agent,
                agent,
                specialist_id=specialist_id,
                authority=authority,
            )
        )
        used_ids.add(specialist_id)
        normalizations.append(
            f"deconflicted added {authority.value} Review authority from Agent "
            f"{agent.id} as {specialist_id}"
        )
    merged = [*preserved, *additions]
    if merged == raw_corrected_agents:
        return payload, ()
    normalized = deepcopy(payload)
    normalized_proposal = normalized.get("proposal")
    assert isinstance(normalized_proposal, dict)
    normalized_proposal["agents"] = merged
    normalizations.append(
        "preserved existing valid Agents while adding missing Review authority"
    )
    return normalized, tuple(normalizations)


def _bind_planning_dependency_correction_candidate(
    plan: SemanticCorrectionPlan | None,
) -> SemanticCorrectionPlan | None:
    """Bind an exact repair for a quality dependency relation."""

    if plan is None:
        return None
    issues = tuple(
        issue
        for issue in plan.diagnostic.issues
        if issue.invariant_id == "planning_quality_dependency_coverage"
        and issue.path in plan.evidence.target_paths
    )
    if not issues:
        return plan
    proposal = plan.base_payload.get("proposal")
    raw_agents = None if not isinstance(proposal, dict) else proposal.get("agents")
    if not isinstance(raw_agents, list):
        return None
    try:
        agents = tuple(ProposedAgent.model_validate(item) for item in raw_agents)
    except ValidationError:
        return None
    agent_ids = tuple(agent.id for agent in agents)
    if len(agent_ids) != len(set(agent_ids)):
        return None
    dependencies = {agent.id: agent.dependencies for agent in agents}
    known_ids = set(agent_ids)
    if any(not set(values).issubset(known_ids) for values in dependencies.values()):
        return None
    implementation_ids = {
        agent.id
        for agent in agents
        if agent.capability
        in {AgentCapability.IMPLEMENTATION, AgentCapability.INTEGRATION}
    }

    def transitively_depends(
        agent_id: str,
        target: str,
        graph: dict[str, tuple[str, ...]] | None = None,
    ) -> bool:
        active_graph = dependencies if graph is None else graph
        pending = list(active_graph[agent_id])
        seen: set[str] = set()
        while pending:
            current = pending.pop()
            if current == target:
                return True
            if current not in seen:
                seen.add(current)
                pending.extend(active_graph[current])
        return False

    slots: list[SemanticCorrectionCandidateSlot] = []
    observed_subjects: list[frozenset[str]] = []
    expected_subjects: list[frozenset[str]] = []
    reversed_edge: tuple[str, str] | None = None
    for issue in sorted(issues, key=lambda item: item.path):
        match = re.fullmatch(r"/proposal/agents/([0-9]+)/dependencies", issue.path)
        if match is None:
            return None
        index = int(match.group(1))
        if index >= len(agents):
            return None
        quality_agent = agents[index]
        if quality_agent.capability not in {
            AgentCapability.TESTING,
            AgentCapability.REVIEW,
        }:
            return None
        missing = tuple(
            sorted(
                implementation_id
                for implementation_id in implementation_ids
                if not transitively_depends(quality_agent.id, implementation_id)
            )
        )
        if any(
            subject.kind is not ResponseIssueSubjectKind.AGENT
            for subject in issue.subjects
        ):
            return None
        issue_agent_ids = frozenset(
            subject.identifier
            for subject in issue.subjects
            if subject.kind is ResponseIssueSubjectKind.AGENT
        )
        if not missing:
            return None
        observed_subjects.append(issue_agent_ids)
        expected_subjects.append(frozenset((quality_agent.id, *missing)))
        for implementation_id in missing:
            if not transitively_depends(implementation_id, quality_agent.id):
                continue
            # A direct reversed edge has one exact, atomic repair: remove it
            # from the writer and add the required quality dependency. Keep
            # indirect or multiple reversals fail-closed.
            if (
                reversed_edge is not None
                or quality_agent.id not in dependencies[implementation_id]
            ):
                return None
            reduced_graph = {
                **dependencies,
                implementation_id: tuple(
                    item
                    for item in dependencies[implementation_id]
                    if item != quality_agent.id
                ),
            }
            if transitively_depends(
                implementation_id,
                quality_agent.id,
                reduced_graph,
            ):
                return None
            reversed_edge = (quality_agent.id, implementation_id)
        replacement = list(dict.fromkeys((*quality_agent.dependencies, *missing)))
        slots.append(
            SemanticCorrectionCandidateSlot(
                target_path=issue.path,
                candidates=(
                    SemanticCorrectionCandidate(
                        handle="candidate_1",
                        replacement_value=replacement,
                        source=(
                            "controller-required additive dependency closure for "
                            f"{quality_agent.id}"
                        ),
                    ),
                ),
            )
        )
    combined_subjects = frozenset().union(*expected_subjects)
    if not (
        observed_subjects == expected_subjects
        or all(subjects == combined_subjects for subjects in observed_subjects)
    ):
        # A multi-path invariant projects its complete subject set to every
        # sibling diagnostic. Accept only that exact union or exact leaf sets.
        return None

    if reversed_edge is None:
        return attach_semantic_correction_candidates(plan, tuple(slots))

    quality_id, implementation_id = reversed_edge
    writer_path = f"/proposal/agents/{agent_ids.index(implementation_id)}/dependencies"
    raw_tasks = proposal.get("tasks")
    if not isinstance(raw_tasks, list):
        return None
    try:
        tasks = tuple(ProposedTask.model_validate(item) for item in raw_tasks)
    except ValidationError:
        return None
    task_ids = tuple(task.id for task in tasks)
    if len(task_ids) != len(set(task_ids)):
        return None
    quality_task_ids = {task.id for task in tasks if task.owner_agent_id == quality_id}
    reversed_task_edges = tuple(
        (index, task)
        for index, task in enumerate(tasks)
        if task.owner_agent_id == implementation_id
        and quality_task_ids.intersection(task.dependencies)
    )
    task_paths = tuple(
        f"/proposal/tasks/{index}/dependencies" for index, _ in reversed_task_edges
    )
    target_paths = tuple(
        sorted({*plan.evidence.target_paths, writer_path, *task_paths})
    )
    if (
        len(target_paths) > MAX_CORRECTION_FIELDS
        or len(plan.diagnostic.issues) + 1 + len(task_paths) > MAX_CORRECTION_FIELDS
    ):
        return None
    relation_issues = [
        ResponseValidationIssue(
            path=writer_path,
            code="planning_quality_dependency_order",
            invariant_id="planning_quality_dependency_order",
            message=(
                "the implementation Agent must stop depending on the "
                "quality Agent before the required reverse edge is added"
            ),
            authority=ResponseIssueAuthority.MODEL,
            subjects=_planning_subjects(
                (ResponseIssueSubjectKind.AGENT, quality_id),
                (ResponseIssueSubjectKind.AGENT, implementation_id),
            ),
        ),
        *(
            ResponseValidationIssue(
                path=f"/proposal/tasks/{index}/dependencies",
                code="planning_quality_task_dependency_order",
                invariant_id="planning_quality_task_dependency_order",
                message=(
                    "the implementation task must stop depending on a "
                    "task owned by its downstream quality Agent"
                ),
                authority=ResponseIssueAuthority.MODEL,
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.TASK, task.id),
                    (ResponseIssueSubjectKind.AGENT, quality_id),
                    (ResponseIssueSubjectKind.AGENT, implementation_id),
                ),
            )
            for index, task in reversed_task_edges
        ),
    ]
    diagnostic = ResponseValidationDiagnostic.model_validate(
        {
            **plan.diagnostic.model_dump(mode="json"),
            "issues": [
                *(issue.model_dump(mode="json") for issue in plan.diagnostic.issues),
                *(issue.model_dump(mode="json") for issue in relation_issues),
            ],
            "correction_paths": target_paths,
        }
    )
    expanded = build_semantic_correction_plan(plan.base_payload, diagnostic)
    if expanded is None:
        return None
    writer_dependencies = [
        item for item in dependencies[implementation_id] if item != quality_id
    ]
    slots.append(
        SemanticCorrectionCandidateSlot(
            target_path=writer_path,
            candidates=(
                SemanticCorrectionCandidate(
                    handle="candidate_1",
                    replacement_value=writer_dependencies,
                    source=(
                        "controller-required removal of the reversed quality "
                        f"dependency from {implementation_id}"
                    ),
                ),
            ),
        )
    )
    slots.extend(
        SemanticCorrectionCandidateSlot(
            target_path=f"/proposal/tasks/{index}/dependencies",
            candidates=(
                SemanticCorrectionCandidate(
                    handle="candidate_1",
                    replacement_value=[
                        item
                        for item in task.dependencies
                        if item not in quality_task_ids
                    ],
                    source=(
                        "controller-required removal of the reversed quality "
                        f"task dependency from {task.id}"
                    ),
                ),
            ),
        )
        for index, task in reversed_task_edges
    )
    slots_by_path = {slot.target_path: slot for slot in slots}
    ordered_slots = tuple(slots_by_path[path] for path in target_paths)
    return attach_semantic_correction_candidates(
        require_all_semantic_correction_targets(expanded),
        ordered_slots,
    )


def _planning_product_recommendation_decision_candidates(
    plan: SemanticCorrectionPlan,
    *,
    target_path: str,
) -> tuple[SemanticCorrectionCandidate, ...] | None:
    """Compile exact decision-link repairs for one recommended product dimension."""

    match = re.fullmatch(
        r"/proposal/product_definition/([a-z_]+)",
        target_path,
    )
    if match is None:
        return None
    try:
        dimension = ProductDefinitionDimension(match.group(1))
    except ValueError:
        return None
    issues = tuple(
        issue for issue in plan.diagnostic.issues if issue.path == target_path
    )
    if (
        len(issues) != 1
        or issues[0].authority is not ResponseIssueAuthority.MODEL
        or issues[0].invariant_id
        not in {
            "planning_product_recommendation_authority",
            "planning_product_recommendation_category",
        }
    ):
        return None
    proposal = plan.base_payload.get("proposal")
    definition = (
        None
        if not isinstance(proposal, Mapping)
        else proposal.get("product_definition")
    )
    raw_item = (
        None if not isinstance(definition, Mapping) else definition.get(dimension.value)
    )
    decisions = None if not isinstance(proposal, Mapping) else proposal.get("decisions")
    if not isinstance(raw_item, dict) or not isinstance(decisions, list):
        return None
    try:
        item = ProductDefinitionStatement.model_validate(raw_item)
        parsed_decisions = tuple(
            PlanningDecisionRecord.model_validate(value) for value in decisions
        )
    except ValidationError:
        return None
    if item.disposition is not ProductDefinitionDisposition.PLANNER_RECOMMENDATION:
        return None
    expected_category = _PRODUCT_DIMENSION_DECISION_CATEGORY[dimension]
    eligible_ids = tuple(
        decision.id
        for decision in parsed_decisions
        if decision.authority is PlanningDecisionAuthority.PLANNER_PROPOSAL
        and decision.category is expected_category
    )
    if not eligible_ids:
        return ()
    retained_ids = tuple(
        decision_id for decision_id in item.decision_ids if decision_id in eligible_ids
    )
    candidate_id_sets = (
        (retained_ids,)
        if retained_ids
        else tuple((decision_id,) for decision_id in eligible_ids)
    )
    candidates: list[SemanticCorrectionCandidate] = []
    for decision_ids in candidate_id_sets:
        replacement = deepcopy(raw_item)
        replacement["decision_ids"] = list(decision_ids)
        candidates.append(
            SemanticCorrectionCandidate(
                handle=f"candidate_{len(candidates) + 1}",
                replacement_value=replacement,
                source=(
                    "controller-validated "
                    f"{expected_category.value} Planner decision link"
                ),
            )
        )
    return tuple(candidates)


def _bind_planning_product_recommendation_correction_candidates(
    plan: SemanticCorrectionPlan | None,
) -> SemanticCorrectionPlan | None:
    """Bind category-compatible product recommendation repairs to short handles."""

    if plan is None:
        return None
    slots_by_path = {slot.target_path: slot for slot in plan.candidate_slots}
    for target_path in plan.evidence.target_paths:
        if target_path in slots_by_path:
            continue
        candidates = _planning_product_recommendation_decision_candidates(
            plan,
            target_path=target_path,
        )
        if candidates is None:
            continue
        if not candidates:
            return None
        slots_by_path[target_path] = SemanticCorrectionCandidateSlot(
            target_path=target_path,
            candidates=candidates,
        )
    if len(slots_by_path) == len(plan.candidate_slots):
        return plan
    return attach_semantic_correction_candidates(
        plan,
        tuple(
            slots_by_path[path]
            for path in plan.evidence.target_paths
            if path in slots_by_path
        ),
    )


_CURRENT_DECISION_WIRE_FIELDS = (
    "id",
    "category",
    "provenance",
    "summary",
    "rationale",
)


def _planning_decision_reference_categories(
    proposal: Mapping[str, object],
    *,
    decision_id: str,
) -> tuple[PlanningDecisionCategory, ...] | None:
    """Return categories already constrained by stable decision references."""

    constrained: set[PlanningDecisionCategory] | None = None

    def intersect(values: Collection[PlanningDecisionCategory]) -> None:
        nonlocal constrained
        candidate = set(values)
        constrained = candidate if constrained is None else constrained & candidate

    product_definition = proposal.get("product_definition")
    if isinstance(product_definition, Mapping):
        for dimension in ProductDefinitionDimension:
            item = product_definition.get(dimension.value)
            if not isinstance(item, Mapping):
                continue
            references = item.get("decision_ids")
            if not isinstance(references, list) or decision_id not in references:
                continue
            disposition = item.get("disposition")
            if disposition == ProductDefinitionDisposition.RESOLVED_QUESTION.value:
                intersect((PlanningDecisionCategory.PRODUCT_REQUIREMENT,))
            elif (
                disposition == ProductDefinitionDisposition.PLANNER_RECOMMENDATION.value
            ):
                intersect((_PRODUCT_DIMENSION_DECISION_CATEGORY[dimension],))

    assumption_decision_ids = proposal.get("assumption_decision_ids")
    if (
        isinstance(assumption_decision_ids, list)
        and decision_id in assumption_decision_ids
    ):
        intersect(
            tuple(
                category
                for category, authority in _DECISION_AUTHORITY.items()
                if authority is PlanningDecisionAuthority.AGENT_AUTONOMY
            )
        )

    if constrained is None:
        return None
    return tuple(
        category for category in PlanningDecisionCategory if category in constrained
    )


def _planning_decision_authority_candidates(
    plan: SemanticCorrectionPlan,
    *,
    target_path: str,
) -> tuple[SemanticCorrectionCandidate, ...] | None:
    """Compile valid atomic repairs for one category/provenance mismatch."""

    match = re.fullmatch(r"/proposal/decisions/([0-9]+)", target_path)
    if match is None:
        return None
    proposal = plan.base_payload.get("proposal")
    decisions = None if not isinstance(proposal, Mapping) else proposal.get("decisions")
    index = int(match.group(1))
    if not isinstance(decisions, list) or index >= len(decisions):
        return None
    raw_decision = decisions[index]
    if not isinstance(raw_decision, dict):
        return None
    allowed_fields = {*_CURRENT_DECISION_WIRE_FIELDS, "authority"}
    if set(raw_decision) != allowed_fields:
        return None
    try:
        category = PlanningDecisionCategory(raw_decision["category"])
        provenance = PlanningDecisionProvenance.model_validate(
            raw_decision["provenance"]
        )
    except (KeyError, TypeError, ValueError, ValidationError):
        return None
    category_authority = _DECISION_AUTHORITY[category]
    provenance_authority = _DECISION_PROVENANCE_AUTHORITY[provenance.kind]
    if (
        category_authority is provenance_authority
        or raw_decision.get("authority") != category_authority.value
    ):
        return None
    issues = tuple(
        issue for issue in plan.diagnostic.issues if issue.path == target_path
    )
    if (
        len(issues) != 1
        or issues[0].authority is not ResponseIssueAuthority.MODEL
        or issues[0].code != "value_error"
        or issues[0].invariant_id != "planning_decision_authority_provenance"
    ):
        return None

    constrained = _planning_decision_reference_categories(
        proposal,
        decision_id=str(raw_decision["id"]),
    )
    if constrained is None:
        compatible_with_existing = tuple(
            candidate
            for candidate, authority in _DECISION_AUTHORITY.items()
            if authority is provenance_authority
        )
        candidate_categories = tuple(
            dict.fromkeys((category, *compatible_with_existing))
        )
    else:
        candidate_categories = tuple(
            candidate
            for candidate in (category, *constrained)
            if candidate in constrained
        )
    if not candidate_categories:
        return ()

    existing_provenance = deepcopy(raw_decision["provenance"])
    canonical_provenance = {
        PlanningDecisionAuthority.PLANNER_PROPOSAL: {
            "kind": PlanningDecisionProvenanceKind.PLANNER_RECOMMENDATION.value,
            "source": "planner",
        },
        PlanningDecisionAuthority.AGENT_AUTONOMY: {
            "kind": PlanningDecisionProvenanceKind.AGENT_AUTONOMY.value,
            "source": "agent",
        },
    }
    candidates: list[SemanticCorrectionCandidate] = []
    seen_values: set[str] = set()
    for candidate_category in candidate_categories:
        candidate_authority = _DECISION_AUTHORITY[candidate_category]
        provenance_values: list[object] = []
        if candidate_authority is provenance_authority:
            provenance_values.append(existing_provenance)
        if candidate_authority in canonical_provenance:
            provenance_values.append(canonical_provenance[candidate_authority])
        for provenance_value in provenance_values:
            wire_value = {
                field: deepcopy(raw_decision[field])
                for field in _CURRENT_DECISION_WIRE_FIELDS
            }
            wire_value["category"] = candidate_category.value
            wire_value["provenance"] = deepcopy(provenance_value)
            persisted_value = {
                **wire_value,
                "authority": candidate_authority.value,
            }
            try:
                PlanningDecisionRecord.model_validate(persisted_value)
            except ValidationError:
                continue
            identity = json.dumps(
                wire_value,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            if identity in seen_values:
                continue
            seen_values.add(identity)
            if (
                candidate_category is category
                and provenance_value != existing_provenance
            ):
                source = (
                    f"preserve {category.value} category with canonical "
                    f"{wire_value['provenance']['kind']} provenance"
                )
            elif provenance_value == existing_provenance:
                source = (
                    f"preserve {provenance.kind.value} provenance under "
                    f"{candidate_category.value} category"
                )
            else:
                source = (
                    f"use reference-bound {candidate_category.value} category "
                    f"with canonical {wire_value['provenance']['kind']} provenance"
                )
            candidates.append(
                SemanticCorrectionCandidate(
                    handle=f"candidate_{len(candidates) + 1}",
                    replacement_value=wire_value,
                    source=source,
                )
            )
    return tuple(candidates)


def _bind_planning_decision_authority_correction_candidates(
    plan: SemanticCorrectionPlan | None,
) -> SemanticCorrectionPlan | None:
    """Bind atomic decision repairs without reopening valid record fields."""

    if plan is None:
        return None
    slots_by_path = {slot.target_path: slot for slot in plan.candidate_slots}
    for target_path in plan.evidence.target_paths:
        if target_path in slots_by_path:
            continue
        candidates = _planning_decision_authority_candidates(
            plan,
            target_path=target_path,
        )
        if candidates is None:
            continue
        if not candidates:
            return None
        slots_by_path[target_path] = SemanticCorrectionCandidateSlot(
            target_path=target_path,
            candidates=candidates,
        )
    if len(slots_by_path) == len(plan.candidate_slots):
        return plan
    ordered_slots = tuple(
        slots_by_path[path]
        for path in plan.evidence.target_paths
        if path in slots_by_path
    )
    return attach_semantic_correction_candidates(plan, ordered_slots)


def _bind_planning_correction_candidates(
    plan: SemanticCorrectionPlan | None,
) -> SemanticCorrectionPlan | None:
    """Attach every safe Controller-owned Planning correction vocabulary."""

    return _bind_planning_decision_authority_correction_candidates(
        _bind_planning_product_recommendation_correction_candidates(
            _bind_planning_dependency_correction_candidate(
                _expand_planning_acceptance_relation_correction(
                    _expand_planning_identity_relation_correction(
                        _collapse_wide_planning_schema_correction(plan)
                    )
                )
            )
        )
    )


def _expand_planning_identity_relation_correction(
    plan: SemanticCorrectionPlan | None,
) -> SemanticCorrectionPlan | None:
    """Keep decision and Agent identities consistent with their live references."""

    if (
        plan is None
        or "/proposal" in plan.evidence.target_paths
        or any(
            issue.authority is not ResponseIssueAuthority.MODEL
            for issue in plan.diagnostic.issues
        )
    ):
        return plan
    proposal = plan.base_payload.get("proposal")
    if not isinstance(proposal, dict):
        return plan

    target_paths = set(plan.evidence.target_paths)
    relation_paths: dict[str, str] = {}
    decisions = proposal.get("decisions")
    duplicate_question_sources: set[str] = set()
    if isinstance(decisions, list):
        question_sources: set[str] = set()
        for decision in decisions:
            provenance = (
                decision.get("provenance") if isinstance(decision, dict) else None
            )
            if (
                not isinstance(provenance, dict)
                or provenance.get("kind") != "resolved_question"
                or not isinstance(provenance.get("source"), str)
            ):
                continue
            source = provenance["source"]
            if source in question_sources:
                duplicate_question_sources.add(source)
            question_sources.add(source)

    decision_collection_targeted = "/proposal/decisions" in target_paths
    if (
        not decision_collection_targeted
        and duplicate_question_sources
        and plan.diagnostic.failure_class is ResponseFailureClass.SEMANTIC_SCHEMA
        and any(
            issue.invariant_id == "planning_decision_authority_provenance"
            for issue in plan.diagnostic.issues
        )
    ):
        target_paths = {
            path for path in target_paths if not path.startswith("/proposal/decisions/")
        }
        target_paths.add("/proposal/decisions")
        relation_paths["/proposal/decisions"] = (
            "one answered question must produce one user-owned decision; "
            "repair duplicate decisions and their references atomically"
        )
        decision_collection_targeted = True

    if decision_collection_targeted and duplicate_question_sources:
        definition = proposal.get("product_definition")
        if isinstance(definition, dict):
            for dimension in ProductDefinitionDimension:
                item = definition.get(dimension.value)
                if isinstance(item, dict) and item.get("decision_ids"):
                    relation_paths[
                        f"/proposal/product_definition/{dimension.value}/decision_ids"
                    ] = "decision references must match the replacement decision set"
        if proposal.get("assumptions"):
            relation_paths["/proposal/assumptions"] = (
                "assumptions must cite decisions in the replacement decision set"
            )

    if "/proposal/agents" in target_paths and any(
        issue.invariant_id
        in {
            "planning_criterion_review_scope_ambiguous",
            "planning_profile_review_scope_ambiguous",
        }
        for issue in plan.diagnostic.issues
    ):
        tasks = proposal.get("tasks")
        if isinstance(tasks, list):
            for index, task in enumerate(tasks):
                if isinstance(task, dict) and task.get("owner_agent_id"):
                    relation_paths[f"/proposal/tasks/{index}/owner_agent_id"] = (
                        "task owners must match the replacement Agent set"
                    )
        criteria = proposal.get("acceptance_criteria")
        if isinstance(criteria, list):
            for index, criterion in enumerate(criteria):
                if isinstance(criterion, dict) and criterion.get(
                    "verification_agent_ids"
                ):
                    relation_paths[
                        f"/proposal/acceptance_criteria/{index}/verification_agent_ids"
                    ] = "Review verifiers must match the replacement Agent set"

    if not relation_paths:
        return plan
    paths = tuple(sorted({*target_paths, *relation_paths}))
    minimal_paths = tuple(
        path
        for path in paths
        if not any(
            path.startswith(f"{other.rstrip('/')}/") for other in paths if other != path
        )
    )
    new_issues = tuple(
        ResponseValidationIssue(
            path=path,
            code="planning_identity_relation_atomicity",
            invariant_id="planning_identity_relation_atomicity",
            message=message,
            authority=ResponseIssueAuthority.MODEL,
        )
        for path, message in relation_paths.items()
        if path in minimal_paths
        and (
            (path == "/proposal/decisions" and bool(duplicate_question_sources))
            or not any(
                path == issue.path
                or path.startswith(f"{issue.path.rstrip('/')}/")
                or issue.path.startswith(f"{path.rstrip('/')}/")
                for issue in plan.diagnostic.issues
                if issue.authority is ResponseIssueAuthority.MODEL
            )
        )
    )
    if (
        len(minimal_paths) > MAX_CORRECTION_FIELDS
        or len(plan.diagnostic.issues) + len(new_issues) > MAX_CORRECTION_FIELDS
    ):
        correction_paths = ("/proposal",)
        issues = plan.diagnostic.issues
    else:
        correction_paths = minimal_paths
        issues = (*plan.diagnostic.issues, *new_issues)
    diagnostic = ResponseValidationDiagnostic.model_validate(
        {
            **plan.diagnostic.model_dump(mode="json"),
            "issues": [issue.model_dump(mode="json") for issue in issues],
            "correction_paths": correction_paths,
        }
    )
    expanded = build_semantic_correction_plan(plan.base_payload, diagnostic)
    return (
        None if expanded is None else require_all_semantic_correction_targets(expanded)
    )


def _minimal_planning_correction_paths(paths: Collection[str]) -> tuple[str, ...]:
    """Keep the narrowest disjoint set that still covers every authorized path."""

    unique = set(paths)
    return tuple(
        sorted(
            path
            for path in unique
            if not any(
                path.startswith(f"{other.rstrip('/')}/")
                for other in unique
                if other != path
            )
        )
    )


def _expand_planning_acceptance_relation_correction(
    plan: SemanticCorrectionPlan | None,
) -> SemanticCorrectionPlan | None:
    """Replace criterion identities and every existing reference atomically.

    A whole ``acceptance_criteria`` replacement may add, split, rename, or remove
    criterion records. Product-definition links and task coverage are then part
    of the same model-owned graph edit: preserving their old IDs creates an
    invalid intermediate graph and can make successive corrections oscillate
    between the collection and its references.
    """

    criterion_path = "/proposal/acceptance_criteria"
    if (
        plan is None
        or plan.diagnostic.failure_class is not ResponseFailureClass.SEMANTIC_CONTEXT
        or criterion_path not in plan.evidence.target_paths
    ):
        return plan
    proposal = plan.base_payload.get("proposal")
    if not isinstance(proposal, dict):
        return plan

    related_paths: list[str] = []
    product_definition = proposal.get("product_definition")
    if isinstance(product_definition, dict):
        for dimension in ProductDefinitionDimension:
            item = product_definition.get(dimension.value)
            criterion_ids = (
                item.get("criterion_ids") if isinstance(item, dict) else None
            )
            if isinstance(criterion_ids, list) and criterion_ids:
                related_paths.append(
                    f"/proposal/product_definition/{dimension.value}/criterion_ids"
                )

    tasks = proposal.get("tasks")
    if isinstance(tasks, list):
        related_paths.extend(
            f"/proposal/tasks/{index}/acceptance_criteria"
            for index, task in enumerate(tasks)
            if isinstance(task, dict)
            and isinstance(task.get("acceptance_criteria"), list)
            and task["acceptance_criteria"]
        )
    if not related_paths:
        return plan

    correction_paths = _minimal_planning_correction_paths(
        (*plan.evidence.target_paths, *related_paths)
    )
    uncovered_paths = tuple(
        path
        for path in related_paths
        if not any(
            path == issue.path
            or path.startswith(f"{issue.path.rstrip('/')}/")
            or issue.path.startswith(f"{path.rstrip('/')}/")
            for issue in plan.diagnostic.issues
            if issue.authority is ResponseIssueAuthority.MODEL
        )
    )
    if (
        len(correction_paths) > MAX_CORRECTION_FIELDS
        or len(plan.diagnostic.issues) + len(uncovered_paths) > MAX_CORRECTION_FIELDS
    ):
        diagnostic = ResponseValidationDiagnostic.model_validate(
            {
                **plan.diagnostic.model_dump(mode="json"),
                "correction_paths": ["/proposal"],
            }
        )
    else:
        relation_issues = tuple(
            ResponseValidationIssue(
                path=path,
                code="planning_acceptance_relation_atomicity",
                invariant_id="planning_acceptance_relation_atomicity",
                message=(
                    "existing criterion references must change atomically with "
                    "the acceptance-criteria collection"
                ),
                authority=ResponseIssueAuthority.MODEL,
            )
            for path in uncovered_paths
        )
        diagnostic = ResponseValidationDiagnostic.model_validate(
            {
                **plan.diagnostic.model_dump(mode="json"),
                "issues": [
                    *(item.model_dump(mode="json") for item in plan.diagnostic.issues),
                    *(item.model_dump(mode="json") for item in relation_issues),
                ],
                "correction_paths": correction_paths,
            }
        )
    expanded = build_semantic_correction_plan(plan.base_payload, diagnostic)
    if expanded is None:
        return None
    return require_all_semantic_correction_targets(expanded)


_MAX_PRECISE_PLANNING_CORRECTION_TARGETS = 8
_PLANNING_IDENTITY_COLLECTIONS = frozenset(
    {"requirements", "acceptance_criteria", "decisions", "tasks", "agents"}
)


def _planning_correction_lost_record_identity(
    plan: SemanticCorrectionPlan,
) -> bool:
    """Return whether an authorized record slot has no identity to preserve.

    A whole-record schema failure means the untrusted value is not a record at
    all. Repairing that value independently cannot safely reconstruct references
    carried by sibling proposal fields, so the proposal graph must be replaced
    as one bounded unit.
    """

    proposal = plan.base_payload.get("proposal")
    if not isinstance(proposal, dict):
        return False
    for target_path in plan.evidence.target_paths:
        match = re.fullmatch(
            r"/proposal/([a-z_]+)/([0-9]+)",
            target_path,
        )
        if match is None or match.group(1) not in _PLANNING_IDENTITY_COLLECTIONS:
            continue
        records = proposal.get(match.group(1))
        index = int(match.group(2))
        if not isinstance(records, list) or index >= len(records):
            return True
        record = records[index]
        if not isinstance(record, dict) or not isinstance(record.get("id"), str):
            return True
    return False


def _collapse_wide_planning_schema_correction(
    plan: SemanticCorrectionPlan | None,
) -> SemanticCorrectionPlan | None:
    """Replace an unusable proposal as one typed unit instead of unsafe slots."""

    if (
        plan is None
        or plan.diagnostic.failure_class is not ResponseFailureClass.SEMANTIC_SCHEMA
        or plan.base_payload.get("kind") != PlanningResponseKind.PROPOSAL.value
        or not isinstance(plan.base_payload.get("proposal"), dict)
        or any(
            issue.authority is not ResponseIssueAuthority.MODEL
            or not (issue.path == "/proposal" or issue.path.startswith("/proposal/"))
            for issue in plan.diagnostic.issues
        )
    ):
        return plan
    if (
        len(plan.evidence.target_paths) <= _MAX_PRECISE_PLANNING_CORRECTION_TARGETS
        and not _planning_correction_lost_record_identity(plan)
    ):
        return plan
    diagnostic = ResponseValidationDiagnostic.model_validate(
        {
            **plan.diagnostic.model_dump(mode="json"),
            "correction_paths": ["/proposal"],
        }
    )
    return build_semantic_correction_plan(plan.base_payload, diagnostic)


def _requires_full_proposal_regeneration(
    plan: SemanticCorrectionPlan,
) -> bool:
    """A whole-proposal schema error cannot benefit from a targeted slot edit."""

    return (
        plan.diagnostic.failure_class is ResponseFailureClass.SEMANTIC_SCHEMA
        and plan.base_payload.get("kind") == PlanningResponseKind.PROPOSAL.value
        and plan.evidence.target_paths == ("/proposal",)
    )


def _digest_text(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _safe_validation_detail(error: BaseException | str) -> str:
    if isinstance(error, ValidationError):
        details = []
        for issue in error.errors(
            include_url=False,
            include_context=False,
            include_input=False,
        ):
            location = ".".join(str(item) for item in issue["loc"]) or "response"
            details.append(f"{location}: {issue['msg']}")
        return "; ".join(details)[:1500]
    return str(error)[:1500]


def _planning_invariant_diagnostic(
    payload: dict[str, object],
    invariant: _PlanningInvariant,
    *,
    authority: ResponseIssueAuthority | None = None,
    failure_class: ResponseFailureClass | None = None,
) -> ResponseValidationDiagnostic:
    """Compile validator-owned identity without parsing human error text."""

    return diagnostic_from_invariant(
        payload,
        failure_class=(
            invariant.failure_class if failure_class is None else failure_class
        ),
        authority=invariant.authority if authority is None else authority,
        code="planning_context",
        invariant_id=invariant.invariant_id,
        subjects=invariant.subjects,
        message=invariant.message,
        paths=invariant.paths,
    )


def _planning_invariants_diagnostic(
    payload: dict[str, object],
    invariants: tuple[_PlanningInvariant, ...],
) -> ResponseValidationDiagnostic:
    """Compile independent atomic invariants into one correction request."""

    diagnostics = tuple(
        _planning_invariant_diagnostic(payload, invariant) for invariant in invariants
    )
    needs_user_decision = any(
        issue.authority is ResponseIssueAuthority.USER
        for diagnostic in diagnostics
        for issue in diagnostic.issues
    )
    issues = tuple(issue for diagnostic in diagnostics for issue in diagnostic.issues)
    correction_paths = (
        ()
        if needs_user_decision
        else _minimal_planning_correction_paths(
            path for diagnostic in diagnostics for path in diagnostic.correction_paths
        )
    )
    if (
        len(issues) > MAX_CORRECTION_FIELDS
        or len(correction_paths) > MAX_CORRECTION_FIELDS
    ):
        return diagnostic_from_invariant(
            payload,
            failure_class=ResponseFailureClass.SEMANTIC_CONTEXT,
            authority=ResponseIssueAuthority.CONTROLLER,
            code="planning_context_unclassified",
            invariant_id="planning_validation_issue_overflow",
            subjects=(),
            message="Planning has too many independent failures for bounded correction",
            paths=("/",),
        )
    return ResponseValidationDiagnostic(
        failure_class=(
            ResponseFailureClass.MISSING_USER_DECISION
            if needs_user_decision
            else ResponseFailureClass.SEMANTIC_CONTEXT
        ),
        response_sha256=canonical_json_sha256(payload),
        issues=issues,
        correction_paths=correction_paths,
    )


def _planning_correction_reasons(
    diagnostic: ResponseValidationDiagnostic,
) -> tuple[str, ...]:
    """Expose bounded validator-owned reason labels, never model text or IDs."""

    known = {
        "planning_product_explicit_provenance": "product source",
        "planning_product_explicit_statement": "product quote",
        "planning_product_workflow_required": "primary workflow",
        "planning_product_question_source": "answered-question link",
        "planning_product_recommendation_source": "recommendation link",
        "planning_recommendation_provenance": "decision provenance",
        "planning_decision_authority_provenance": "decision authority",
        "planning_criterion_review_boundaries": "Review boundaries",
        "planning_criterion_review_authority_conflict": "Review authority",
        "planning_criterion_specialist_required": "specialist Reviewer",
        "planning_review_task_scope": "Reviewer task scope",
        "planning_writer_criterion_coverage": "writer task coverage",
        "planning_writer_workspace_dependency_order": "writer workspace order",
        "planning_requirement_acceptance_coverage": "requirement coverage",
        "planning_quality_dependency_coverage": "quality Agent dependencies",
    }

    def label(issue: ResponseValidationIssue) -> str:
        if issue.invariant_id in known:
            return known[issue.invariant_id]
        path = issue.path
        for prefix, reason in (
            ("/proposal/product_definition", "product definition"),
            ("/proposal/acceptance_criteria", "acceptance criteria"),
            ("/proposal/requirements", "requirements"),
            ("/proposal/decisions", "decision records"),
            ("/proposal/agents", "Agent assignments"),
            ("/proposal/tasks", "task assignments"),
        ):
            if path == prefix or path.startswith(f"{prefix}/"):
                return reason
        return "response format"

    reasons = tuple(dict.fromkeys(label(issue) for issue in diagnostic.issues))
    if len(reasons) <= 3:
        return reasons
    return (*reasons[:3], f"{len(reasons) - 3} more checks")


def _clarification_recovery_from_diagnostic(
    diagnostic: ResponseValidationDiagnostic,
    *,
    payload: dict[str, object] | None,
) -> _PlanningClarificationRecovery | None:
    """Recover one atomic user question instead of repairing user authority."""

    if diagnostic.failure_class is not ResponseFailureClass.MISSING_USER_DECISION:
        return None
    for dimension in _USER_DECISION_PRODUCT_DIMENSIONS:
        base_path = f"/proposal/product_definition/{dimension.value}"
        matching = tuple(
            issue
            for issue in diagnostic.issues
            if issue.authority is ResponseIssueAuthority.USER
            and (issue.path == base_path or issue.path.startswith(f"{base_path}/"))
        )
        if matching:
            return _PlanningClarificationRecovery(
                decision_category=PlanningDecisionCategory.PRODUCT_REQUIREMENT,
                invariant_ids=tuple(
                    sorted({issue.invariant_id or issue.code for issue in matching})
                ),
                messages=tuple(issue.message for issue in matching),
                dimension=dimension,
            )
    if payload is None:
        return None
    proposal = payload.get("proposal")
    decisions = None if not isinstance(proposal, dict) else proposal.get("decisions")
    if not isinstance(decisions, list):
        return None
    decisions_by_id = {
        item.get("id"): item
        for item in decisions
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }
    for issue in diagnostic.issues:
        if (
            issue.authority is not ResponseIssueAuthority.USER
            or issue.invariant_id != "planning_question_decision_completeness"
        ):
            continue
        question_ids = tuple(
            subject.identifier
            for subject in issue.subjects
            if subject.kind is ResponseIssueSubjectKind.QUESTION
        )
        decision_ids = tuple(
            subject.identifier
            for subject in issue.subjects
            if subject.kind is ResponseIssueSubjectKind.DECISION
        )
        if len(question_ids) != 1 or len(decision_ids) != 1:
            continue
        decision = decisions_by_id.get(decision_ids[0])
        if not isinstance(decision, dict):
            continue
        try:
            category = PlanningDecisionCategory(decision.get("category"))
        except (TypeError, ValueError):
            continue
        if _DECISION_AUTHORITY[category] is not PlanningDecisionAuthority.USER:
            continue
        summary = decision.get("summary")
        rationale = decision.get("rationale")
        if not isinstance(summary, str) or not isinstance(rationale, str):
            continue
        return _PlanningClarificationRecovery(
            decision_category=category,
            invariant_ids=(issue.invariant_id,),
            messages=(issue.message,),
            question_id=question_ids[0],
            decision_id=decision_ids[0],
            decision_summary=summary,
            decision_rationale=rationale,
        )
    return None


def _planning_wire_user_decision_invariants(
    payload: Mapping[str, object],
) -> tuple[_PlanningInvariant, ...]:
    """Preserve user authority when sibling schema failures mask product intent."""

    proposal = payload.get("proposal")
    definition = (
        None
        if not isinstance(proposal, Mapping)
        else proposal.get("product_definition")
    )
    if not isinstance(definition, Mapping):
        return ()
    invariants: list[_PlanningInvariant] = []
    for dimension in _USER_DECISION_PRODUCT_DIMENSIONS:
        item = definition.get(dimension.value)
        if (
            not isinstance(item, Mapping)
            or item.get("disposition")
            != ProductDefinitionDisposition.PLANNER_RECOMMENDATION.value
        ):
            continue
        invariants.append(_planning_user_decision_invariant(dimension))
    return tuple(invariants)


def _planning_validation_diagnostic(
    error: ValidationError,
    payload: dict[str, object],
) -> ResponseValidationDiagnostic:
    """Recover precise fields from proposal-level relational validators."""

    issues = error.errors(
        include_url=False,
        include_context=True,
        include_input=False,
    )
    typed = tuple(
        context_error.invariant
        for issue in issues
        if isinstance((context := issue.get("ctx")), dict)
        and isinstance(
            (context_error := context.get("error")),
            _PlanningModelInvariantError,
        )
    )
    if len(typed) == 1:
        return _planning_invariant_diagnostic(payload, typed[0])
    if typed:
        return diagnostic_from_invariant(
            payload,
            failure_class=ResponseFailureClass.SEMANTIC_CONTEXT,
            authority=ResponseIssueAuthority.CONTROLLER,
            code="planning_context_unclassified",
            invariant_id="planning_multiple_invariants_unclassified",
            subjects=(),
            message="Planning validation produced multiple relational invariants",
            paths=("/",),
        )
    user_decision_invariants = _planning_wire_user_decision_invariants(payload)
    if user_decision_invariants:
        return _planning_invariants_diagnostic(payload, user_decision_invariants)
    if any(
        tuple(issue["loc"]) == ("proposal",)
        and str(issue["type"]).startswith("value_error")
        for issue in issues
    ):
        return diagnostic_from_invariant(
            payload,
            failure_class=ResponseFailureClass.SEMANTIC_CONTEXT,
            authority=ResponseIssueAuthority.CONTROLLER,
            code="planning_context_unclassified",
            invariant_id="planning_relational_invariant_unclassified",
            subjects=(),
            message="Planning relational validation has no typed correction authority",
            paths=("/",),
        )
    diagnostic = diagnostic_from_validation_error(error, payload)
    proposal = payload.get("proposal")
    decisions = None if not isinstance(proposal, dict) else proposal.get("decisions")
    authority_invariants: dict[str, _PlanningInvariant] = {}
    if isinstance(decisions, list):
        for issue in issues:
            location = tuple(issue["loc"])
            if (
                len(location) != 3
                or location[:2] != ("proposal", "decisions")
                or not isinstance(location[2], int)
                or location[2] >= len(decisions)
                or not str(issue["type"]).startswith("value_error")
            ):
                continue
            decision = decisions[location[2]]
            if not isinstance(decision, dict):
                continue
            try:
                category = PlanningDecisionCategory(decision.get("category"))
                provenance = PlanningDecisionProvenance.model_validate(
                    decision.get("provenance")
                )
            except (TypeError, ValueError, ValidationError):
                continue
            category_authority = _DECISION_AUTHORITY[category]
            provenance_authority = _DECISION_PROVENANCE_AUTHORITY[provenance.kind]
            decision_id = decision.get("id")
            if (
                category_authority is provenance_authority
                or decision.get("authority") != category_authority.value
                or not isinstance(decision_id, str)
            ):
                continue
            path = f"/proposal/decisions/{location[2]}"
            authority_invariants[path] = _PlanningInvariant(
                invariant_id="planning_decision_authority_provenance",
                message=(
                    f"decision {decision_id} category {category.value} belongs to "
                    f"{category_authority.value}, while {provenance.kind.value} "
                    f"provenance belongs to {provenance_authority.value}"
                ),
                paths=(path,),
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.DECISION, decision_id)
                ),
                failure_class=ResponseFailureClass.SEMANTIC_SCHEMA,
            )
    if authority_invariants:
        diagnostic = diagnostic.model_copy(
            update={
                "issues": tuple(
                    issue.model_copy(
                        update={
                            "invariant_id": invariant.invariant_id,
                            "message": invariant.message,
                            "subjects": invariant.subjects,
                            "authority": invariant.authority,
                        }
                    )
                    if (invariant := authority_invariants.get(issue.path)) is not None
                    else issue
                    for issue in diagnostic.issues
                )
            }
        )
    if any(
        issue.path == "/question" or issue.path.startswith("/question/")
        for issue in diagnostic.issues
    ):
        correction_paths = tuple(
            sorted(
                {
                    (
                        "/question"
                        if path == "/question" or path.startswith("/question/")
                        else path
                    )
                    for path in diagnostic.correction_paths
                }
            )
        )
        return diagnostic.model_copy(update={"correction_paths": correction_paths})
    return diagnostic


class PlanningRequest(BaseModel):
    """Direct user input and explicit authorization before any model work."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[
        2,
        3,
        4,
        5,
        6,
        7,
        8,
        9,
        10,
        11,
        12,
        13,
        14,
        15,
        16,
        17,
        18,
        19,
        20,
        21,
        22,
        PLANNING_SCHEMA_VERSION,
    ] = PLANNING_SCHEMA_VERSION
    run_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    project_name: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    source_request: str = Field(min_length=1, max_length=2000)
    destination: str = Field(min_length=1, max_length=4096)
    execution_profile: tuple[str, ...] = Field(min_length=1)
    base_constraints: tuple[str, ...] = ()
    model: str = Field(min_length=3)
    authorization: Literal["user_confirmed"]
    authorized_at: datetime

    @field_validator("source_request", "destination", "model")
    @classmethod
    def require_clean_text(cls, value: str) -> str:
        return _clean_text(value, label="Planning request text")

    @field_validator("execution_profile", "base_constraints")
    @classmethod
    def require_clean_unique_text(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return _clean_unique(values, label="Planning request")

    @field_validator("model")
    @classmethod
    def require_model_reference(cls, value: str) -> str:
        cleaned = value.strip()
        provider, separator, model = cleaned.partition("/")
        if (
            not separator
            or not provider
            or not model
            or any(character.isspace() for character in cleaned)
        ):
            raise ValueError("Planning requires a canonical provider/model reference")
        return cleaned

    @field_validator("authorized_at")
    @classmethod
    def require_authorized_timestamp(cls, value: datetime) -> datetime:
        return _utc(value)


class PlanningOptionValue(BaseModel):
    """One exact product-definition value offered by a suggested answer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    dimension: ProductDefinitionDimension
    value: str = Field(min_length=1, max_length=500)

    @field_validator("value")
    @classmethod
    def require_clean_value(cls, value: str) -> str:
        return _clean_text(value, label="Planning option product value")


PLANNING_OPTION_DESCRIPTION_MAX_LENGTH = 300


class PlanningOption(BaseModel):
    """One suggested answer while preserving a custom-answer path."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    label: str = Field(min_length=1, max_length=80)
    description: str = Field(
        min_length=1, max_length=PLANNING_OPTION_DESCRIPTION_MAX_LENGTH
    )
    product_definition_values: tuple[PlanningOptionValue, ...] = ()

    @field_validator("label", "description")
    @classmethod
    def require_clean_text(cls, value: str) -> str:
        return _clean_text(value, label="Planning option text")

    @model_validator(mode="after")
    def require_unique_product_dimensions(self) -> Self:
        dimensions = [item.dimension for item in self.product_definition_values]
        if len(dimensions) != len(set(dimensions)):
            raise ValueError("Planning option product dimensions must be unique")
        return self


class PlanningQuestion(BaseModel):
    """One high-value clarification selected by the bootstrap Planner."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    text: str = Field(min_length=1, max_length=500)
    why: str = Field(min_length=1, max_length=500)
    decision_category: PlanningDecisionCategory | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    decision_owner: PlanningDecisionAuthority | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    missing_evidence: tuple[str, ...] = Field(
        default=(),
        min_length=1,
        exclude_if=lambda values: not values,
    )
    material_consequences: tuple[str, ...] = Field(
        default=(),
        min_length=1,
        exclude_if=lambda values: not values,
    )
    product_definition_dimensions: tuple[ProductDefinitionDimension, ...] = Field(
        default=(),
        exclude_if=lambda values: not values,
        description=(
            "Every product-depth dimension this answer is intended to resolve; "
            "empty for a material product decision outside the six adequacy "
            "dimensions."
        ),
    )
    options: tuple[PlanningOption, ...] = Field(min_length=2, max_length=3)
    allow_custom: Literal[True] = True

    @field_validator("text", "why")
    @classmethod
    def require_clean_text(cls, value: str) -> str:
        return _clean_text(value, label="Planning question text")

    @field_validator("missing_evidence", "material_consequences")
    @classmethod
    def require_clean_context(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return _clean_unique(values, label="Planning question context")

    @model_validator(mode="after")
    def require_unique_options(self) -> Self:
        option_ids = [option.id for option in self.options]
        if len(option_ids) != len(set(option_ids)):
            raise ValueError("Planning question option IDs must be unique")
        if len(self.product_definition_dimensions) != len(
            set(self.product_definition_dimensions)
        ):
            raise ValueError(
                "Planning question product-definition dimensions must be unique"
            )
        return self


class PlanningQuestionAdmission(BaseModel):
    """Controller-owned provenance for presenting one validated question."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    origin: PlanningQuestionOrigin
    product_definition_dimensions: tuple[ProductDefinitionDimension, ...] = ()
    controller_invariant_ids: tuple[str, ...] = ()
    controller_decision_id: str | None = Field(
        default=None,
        pattern=r"^DECISION_[A-Z0-9_]+$",
        exclude_if=lambda value: value is None,
    )

    @field_validator("controller_invariant_ids")
    @classmethod
    def require_clean_invariant_ids(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return _clean_unique(values, label="Planning question invariant")

    @model_validator(mode="after")
    def require_origin_evidence(self) -> Self:
        if self.origin is PlanningQuestionOrigin.CONTROLLER_REQUIREMENT:
            if len(self.product_definition_dimensions) > 1:
                raise ValueError(
                    "Controller-required questions cannot span product dimensions"
                )
            if not self.controller_invariant_ids:
                raise ValueError(
                    "Controller-required questions need invariant evidence"
                )
            if (
                not self.product_definition_dimensions
                and self.controller_decision_id is None
            ):
                raise ValueError(
                    "Controller-required questions must bind a product dimension, "
                    "a material decision, or both"
                )
        elif self.controller_invariant_ids or self.controller_decision_id is not None:
            raise ValueError(
                "Planner-suggested questions cannot claim Controller recovery evidence"
            )
        return self


class PresentedPlanningQuestion(PlanningQuestion):
    """Validated question plus non-model presentation authority."""

    admission: PlanningQuestionAdmission


class PlanningQuestionAnswer(BaseModel):
    """One user answer with optional exact values from a displayed suggestion."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str = Field(min_length=1, max_length=10_000)
    selected_option_id: str | None = Field(
        default=None,
        pattern=r"^[a-z][a-z0-9_]*$",
    )
    product_definition_values: tuple[PlanningOptionValue, ...] = ()

    @field_validator("text")
    @classmethod
    def require_clean_answer(cls, value: str) -> str:
        return _clean_text(value, label="Planning question answer")

    @model_validator(mode="after")
    def require_selected_option_for_values(self) -> Self:
        if self.product_definition_values and self.selected_option_id is None:
            raise ValueError("Planning answer product values require a selected option")
        return self


@dataclass(frozen=True)
class _PlanningQuestionContract:
    """Controller-recovered authority and adequacy scope for one question."""

    category: PlanningDecisionCategory
    owner: PlanningDecisionAuthority
    product_definition_dimensions: tuple[ProductDefinitionDimension, ...] = ()
    answer: str | None = None
    answer_dimension_values: tuple[tuple[ProductDefinitionDimension, str], ...] = ()
    approved_dimension_values: tuple[tuple[ProductDefinitionDimension, str], ...] = ()
    required_decision_id: str | None = None


class PlanningDecisionRecord(BaseModel):
    """Attributable resolution or proposal for one material decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^DECISION_[A-Z0-9_]+$")
    category: PlanningDecisionCategory
    authority: PlanningDecisionAuthority
    provenance: PlanningDecisionProvenance | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "Current live decisions use an explicit typed source. Absence is kept "
            "only so schema-v2 through schema-v7 evidence remains readable."
        ),
    )
    summary: str = Field(
        min_length=1,
        max_length=MAX_PLANNING_DECISION_SUMMARY_CHARACTERS,
    )
    rationale: str = Field(min_length=1, max_length=500)
    question_id: str | None = Field(
        default=None,
        pattern=r"^[a-z][a-z0-9_]*$",
        exclude_if=lambda value: value is None,
        description="Legacy schema-v2 through schema-v7 question provenance.",
    )

    @field_validator("summary", "rationale")
    @classmethod
    def require_clean_text(cls, value: str) -> str:
        return _clean_text(value, label="Planning decision text")

    @model_validator(mode="after")
    def require_category_authority(self) -> Self:
        expected = _DECISION_AUTHORITY[self.category]
        if self.authority is not expected:
            raise ValueError(
                f"decision category {self.category.value} belongs to {expected.value}"
            )
        if self.provenance is not None:
            expected_provenance_authority = _DECISION_PROVENANCE_AUTHORITY[
                self.provenance.kind
            ]
            if self.authority is not expected_provenance_authority:
                raise ValueError(
                    f"{self.provenance.kind.value} provenance belongs to "
                    f"{expected_provenance_authority.value}"
                )
            if self.question_id is not None and (
                self.provenance.kind
                is not PlanningDecisionProvenanceKind.RESOLVED_QUESTION
                or self.provenance.source != self.question_id
            ):
                raise ValueError(
                    "legacy question_id must match resolved-question provenance"
                )
        if (
            self.authority
            in {
                PlanningDecisionAuthority.AGENT_AUTONOMY,
                PlanningDecisionAuthority.CONTROLLER_POLICY,
            }
            and self.question_id is not None
        ):
            raise ValueError(
                "autonomous or controller-policy decisions cannot claim a user question"
            )
        return self

    @property
    def resolved_question_id(self) -> str | None:
        """Return current or legacy question provenance through one authority."""

        if (
            self.provenance is not None
            and self.provenance.kind is PlanningDecisionProvenanceKind.RESOLVED_QUESTION
        ):
            return self.provenance.source
        return self.question_id


_ALL_REVIEW_BOUNDARIES = tuple(ReviewBoundaryKind)
_ABSOLUTE_GUARANTEE_PATTERN = re.compile(
    r"(?:\bnever\b|\bno\b|\b(?:must|shall|may|can|does?|is|are)\s+not\b|"
    r"\bcannot\b|"
    r"\bunder\s+no\s+circumstances\b|\bat\s+any\s+(?:depth|level|time)\b|"
    r"不得|禁止|永不|绝不|任何(?:层级|深度|情况下)?.{0,8}(?:不|无))",
    flags=re.IGNORECASE,
)
_TRUST_BOUNDARY_PATTERN = re.compile(
    r"\b(?:symlinks?|symbolic links?|path traversal|root escape|"
    r"unauthori[sz]ed|untrusted|access|private|personal data|"
    r"credentials?|secrets?|passwords?|"
    r"permissions?|sandbox|exfiltrat\w*|leak\w*|disclos\w*|"
    r"delet\w*|overwrit\w*|execut\w*|"
    r"outside (?:of )?(?:the )?(?:project|root|workspace|sandbox|directory)|"
    r"network|external (?:service|host|process|command))\b|"
    r"越权|越界|沙箱|符号链接|凭据|密钥|口令|密码|敏感|隐私|"
    r"网络|外部服务|删除|覆盖|泄露|泄漏|执行",
    flags=re.IGNORECASE,
)


def _requires_full_review_boundaries(text: str) -> bool:
    """Distinguish trust-boundary guarantees from ordinary negative behavior."""

    for clause in re.split(r"[.!?;\n。\uFF1B\uFF01\uFF1F]+", text):
        if _ABSOLUTE_GUARANTEE_PATTERN.search(clause) and (
            _TRUST_BOUNDARY_PATTERN.search(clause)
        ):
            return True
    return False


class ProposedRequirement(BaseModel):
    """One model-owned requirement whose identity cannot drift from its meaning."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(
        pattern=r"^REQ_[A-Z0-9_]+$",
        description=(
            "Stable requirement identity. Use one unique uppercase REQ_ identifier."
        ),
    )
    description: str = Field(
        min_length=1,
        max_length=500,
        description=(
            "Requirement meaning only. Do not repeat the stable ID as a prefix."
        ),
    )

    @field_validator("description")
    @classmethod
    def require_clean_description(cls, value: str) -> str:
        return _clean_text(value, label="requirement description")


class ProposedAssumption(BaseModel):
    """One model-owned assumption bound atomically to its autonomy decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    statement: str = Field(
        min_length=1,
        max_length=500,
        description="The implementation or scheduling assumption being made.",
    )
    decision_id: str = Field(
        pattern=r"^DECISION_[A-Z0-9_]+$",
        description=(
            "Stable identity of the Agent-autonomy decision that authorizes this "
            "assumption."
        ),
    )

    @field_validator("statement")
    @classmethod
    def require_clean_statement(cls, value: str) -> str:
        return _clean_text(value, label="assumption statement")


class ProposedCriterion(BaseModel):
    """User-facing acceptance condition proposed during Planning."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[A-Z][A-Z0-9_-]*$")
    description: str = Field(min_length=1, max_length=500)
    verification: str = Field(min_length=1, max_length=500)
    requirement_ids: tuple[str, ...] = Field(
        default=(),
        min_length=1,
        exclude_if=lambda values: not values,
    )
    verification_agent_ids: tuple[str, ...] = Field(
        default=(),
        min_length=1,
        exclude_if=lambda values: not values,
    )
    review_boundaries: tuple[ReviewBoundaryKind, ...] = ()

    @field_validator("description", "verification")
    @classmethod
    def require_clean_text(cls, value: str) -> str:
        return _clean_text(value, label="acceptance criterion text")

    @field_validator("review_boundaries")
    @classmethod
    def require_unique_review_boundaries(
        cls,
        values: tuple[ReviewBoundaryKind, ...],
    ) -> tuple[ReviewBoundaryKind, ...]:
        if len(values) != len(set(values)):
            raise ValueError("proposed Review boundaries must be unique")
        return values

    @field_validator("requirement_ids")
    @classmethod
    def require_requirement_ids(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = _clean_unique(values, label="criterion requirement")
        if any(re.fullmatch(r"REQ_[A-Z0-9_]+", value) is None for value in cleaned):
            raise ValueError("criterion requirements must use stable REQ_ IDs")
        return cleaned

    @field_validator("verification_agent_ids")
    @classmethod
    def require_verification_agents(
        cls,
        values: tuple[str, ...],
    ) -> tuple[str, ...]:
        cleaned = _clean_unique(values, label="criterion verifier")
        if any(re.fullmatch(r"[a-z][a-z0-9_]*", value) is None for value in cleaned):
            raise ValueError("criterion verifiers must use stable Agent IDs")
        return cleaned


class ProposedAgent(BaseModel):
    """Planner recommendation before the controller assigns runtime authority."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    label: str = Field(min_length=1, max_length=80)
    responsibility: str = Field(min_length=1, max_length=500)
    rationale: str = Field(min_length=1, max_length=500)
    capability: AgentCapability
    specialization: AgentSpecialization
    stage_id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    dependencies: tuple[str, ...] = ()
    workspace_scope: str = Field(
        min_length=1,
        max_length=200,
        description=(
            "Use repository for whole-project access or repository/path for a "
            "narrower canonical scope; never repeat the destination directory."
        ),
    )
    workload: AgentWorkload

    @model_validator(mode="before")
    @classmethod
    def infer_legacy_specialization(cls, value: object) -> object:
        """Read proposal records created before specialization became explicit."""

        if not isinstance(value, dict) or value.get("specialization") is not None:
            return value
        payload = dict(value)
        try:
            capability = AgentCapability(payload.get("capability"))
        except (TypeError, ValueError):
            return payload
        payload["specialization"] = default_specialization_for_capability(
            capability
        ).value
        return payload

    @field_validator("label", "responsibility", "rationale")
    @classmethod
    def require_clean_text(cls, value: str) -> str:
        return _clean_text(value, label="proposed Agent text")

    @field_validator("dependencies")
    @classmethod
    def require_unique_dependencies(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return _clean_unique(values, label="Agent dependency")

    @field_validator("workspace_scope")
    @classmethod
    def require_safe_scope(cls, value: str) -> str:
        cleaned = _safe_path(value)
        if PurePosixPath(cleaned).parts[0] != "repository":
            raise ValueError("workspace scopes must start at repository or repository/")
        return cleaned

    @model_validator(mode="after")
    def reject_bootstrap_capability(self) -> Self:
        if self.capability in {
            AgentCapability.CLARIFICATION,
            AgentCapability.PLANNING,
        }:
            raise ValueError(
                "bootstrap Planning and Clarification capabilities are outside "
                "the runtime team"
            )
        if self.id in self.dependencies:
            raise ValueError("a proposed Agent cannot depend on itself")
        if (
            self.capability
            not in specialization_contract(self.specialization).compatible_capabilities
        ):
            raise ValueError(
                "proposed Agent specialization and capability are incompatible"
            )
        return self


class ProposedTask(BaseModel):
    """Run-scoped work intent assigned to one proposed runtime Agent."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(pattern=r"^TASK_[A-Z0-9_]+$")
    owner_agent_id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    description: str = Field(min_length=1, max_length=500)
    dependencies: tuple[str, ...] = Field(
        default=(),
        description=(
            "Local ordering between tasks owned by the same Agent. The Controller "
            "compiles cross-Agent task dependencies from the Agent DAG."
        ),
    )
    acceptance_criteria: tuple[str, ...] = Field(min_length=1)
    expected_paths: tuple[str, ...] = Field(
        default=(),
        description=(
            "Non-binding forecasts of repository paths likely to be relevant to "
            "the task. They are not required outputs, a completion checklist, or "
            "write authority. Paths are canonical and relative to the repository "
            "root; directory paths must not end with a slash. A writer task may "
            "forecast only paths inside its owner's workspace scope."
        ),
    )

    @field_validator("description")
    @classmethod
    def require_clean_description(cls, value: str) -> str:
        return _clean_text(value, label="task description")

    @field_validator("dependencies")
    @classmethod
    def require_clean_dependencies(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return _clean_unique(values, label="task reference")

    @field_validator("acceptance_criteria")
    @classmethod
    def require_criterion_ids(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = _clean_unique(values, label="task acceptance criterion")
        if any(re.fullmatch(r"[A-Z][A-Z0-9_-]*", value) is None for value in cleaned):
            raise ValueError(
                "task acceptance criteria must use stable uppercase criterion IDs"
            )
        return cleaned

    @field_validator("expected_paths")
    @classmethod
    def require_safe_paths(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        cleaned = _clean_unique(values, label="expected path")
        return tuple(_safe_path(value) for value in cleaned)


def validate_writer_task_scope_forecasts(
    tasks: tuple[ProposedTask, ...],
    agents: Collection[ProposedAgent | AgentSpec],
) -> None:
    """Reject writer plans whose own path forecasts exceed their write scope."""

    agents_by_id = {agent.id: (index, agent) for index, agent in enumerate(agents)}
    conflicts: list[
        tuple[int, ProposedTask, int, ProposedAgent | AgentSpec, tuple[str, ...]]
    ] = []
    for task_index, task in enumerate(tasks):
        owner_record = agents_by_id.get(task.owner_agent_id)
        if owner_record is None:
            continue  # The task-owner invariant reports this separately.
        agent_index, owner = owner_record
        if owner.capability not in {
            AgentCapability.IMPLEMENTATION,
            AgentCapability.INTEGRATION,
        }:
            continue
        scope_parts = PurePosixPath(owner.workspace_scope).parts[1:]
        outside = tuple(
            path
            for path in task.expected_paths
            if PurePosixPath(path).parts[: len(scope_parts)] != scope_parts
        )
        if not outside:
            continue
        conflicts.append((task_index, task, agent_index, owner, outside))
    if conflicts:
        details = "; ".join(
            f"{task.id} -> {owner.id} ({owner.workspace_scope}): " + ", ".join(outside)
            for _, task, _, owner, outside in conflicts[:4]
        )
        if len(conflicts) > 4:
            details += f"; plus {len(conflicts) - 4} more writer task(s)"
        raise _planning_model_invariant(
            "planning_writer_task_workspace_consistency",
            "writer tasks forecast paths outside owner workspaces: "
            + details
            + "; align task intent and owner scopes before approval",
            paths=tuple(
                path
                for task_index, _, agent_index, _, _ in conflicts
                for path in (
                    f"/proposal/tasks/{task_index}",
                    f"/proposal/agents/{agent_index}/workspace_scope",
                )
            ),
            subjects=_planning_subjects(
                *(
                    subject
                    for _, task, _, owner, _ in conflicts
                    for subject in (
                        (ResponseIssueSubjectKind.TASK, task.id),
                        (ResponseIssueSubjectKind.AGENT, owner.id),
                    )
                )
            ),
        )


def _validate_dag(
    nodes: tuple[str, ...],
    dependencies: Mapping[str, tuple[str, ...]],
    *,
    label: str,
    path_prefix: str,
    subject_kind: ResponseIssueSubjectKind,
) -> None:
    known = set(nodes)
    indexes = {node: index for index, node in enumerate(nodes)}
    for node, required in dependencies.items():
        unknown = set(required) - known
        if unknown:
            message = (
                f"{label} {node} references unknown dependencies: "
                f"{', '.join(sorted(unknown))}"
            )
            raise _planning_model_invariant(
                f"planning_{subject_kind.value}_dependency_reference",
                message,
                paths=(f"{path_prefix}/{indexes[node]}/dependencies",),
                subjects=_planning_subjects(
                    (subject_kind, node),
                    *((subject_kind, item) for item in sorted(unknown)),
                ),
            )
    visiting: list[str] = []
    active: set[str] = set()
    visited: set[str] = set()

    def visit(node: str) -> None:
        if node in active:
            cycle = tuple(visiting[visiting.index(node) :])
            raise _planning_model_invariant(
                f"planning_{subject_kind.value}_dependency_cycle",
                f"{label} dependencies must be acyclic",
                paths=tuple(
                    f"{path_prefix}/{indexes[item]}/dependencies" for item in cycle
                ),
                subjects=_planning_subjects(*((subject_kind, item) for item in cycle)),
            )
        if node in visited:
            return
        visiting.append(node)
        active.add(node)
        for dependency in dependencies[node]:
            visit(dependency)
        visiting.pop()
        active.remove(node)
        visited.add(node)

    for node in nodes:
        visit(node)


def validate_task_agent_bindings(
    tasks: tuple[ProposedTask, ...],
    agent_dependencies: Mapping[str, tuple[str, ...]],
    writer_agent_ids: Collection[str],
    *,
    require_canonical_cross_agent_projection: bool = False,
) -> None:
    """Validate task ownership and ordering against one approved Agent DAG."""

    task_ids = tuple(task.id for task in tasks)
    if len(task_ids) != len(set(task_ids)):
        duplicates = tuple(
            sorted({task_id for task_id in task_ids if task_ids.count(task_id) > 1})
        )
        raise _planning_model_invariant(
            "planning_task_id_unique",
            "proposed task IDs must be unique",
            paths=("/proposal/tasks",),
            subjects=_planning_subjects(
                *((ResponseIssueSubjectKind.TASK, item) for item in duplicates)
            ),
        )
    _validate_dag(
        task_ids,
        {task.id: task.dependencies for task in tasks},
        label="task",
        path_prefix="/proposal/tasks",
        subject_kind=ResponseIssueSubjectKind.TASK,
    )

    known_agent_ids = set(agent_dependencies)
    unknown_task_owners = {task.owner_agent_id for task in tasks} - known_agent_ids
    if unknown_task_owners:
        message = "tasks reference unknown Agent owners: " + ", ".join(
            sorted(unknown_task_owners)
        )
        raise _planning_model_invariant(
            "planning_task_owner_reference",
            message,
            paths=tuple(
                f"/proposal/tasks/{index}/owner_agent_id"
                for index, task in enumerate(tasks)
                if task.owner_agent_id in unknown_task_owners
            ),
            subjects=_planning_subjects(
                *(
                    (ResponseIssueSubjectKind.AGENT, item)
                    for item in unknown_task_owners
                ),
                *(
                    (ResponseIssueSubjectKind.TASK, task.id)
                    for task in tasks
                    if task.owner_agent_id in unknown_task_owners
                ),
            ),
        )

    writers = set(writer_agent_ids)
    task_owners = {task.owner_agent_id for task in tasks}
    unassigned_writers = writers - task_owners
    if unassigned_writers:
        message = "every implementation Agent must own at least one task: " + ", ".join(
            sorted(unassigned_writers)
        )
        raise _planning_model_invariant(
            "planning_writer_task_required",
            message,
            paths=("/proposal/tasks",),
            subjects=_planning_subjects(
                *((ResponseIssueSubjectKind.AGENT, item) for item in unassigned_writers)
            ),
        )

    def transitively_depends(agent_id: str, target: str) -> bool:
        pending = list(agent_dependencies[agent_id])
        seen: set[str] = set()
        while pending:
            current = pending.pop()
            if current == target:
                return True
            if current not in seen:
                seen.add(current)
                pending.extend(agent_dependencies[current])
        return False

    task_owner_by_id = {task.id: task.owner_agent_id for task in tasks}
    owner_dependency_paths: list[str] = []
    owner_dependency_subjects: list[tuple[ResponseIssueSubjectKind, str]] = []
    owner_dependency_details: list[str] = []
    for task_index, task in enumerate(tasks):
        for dependency_id in task.dependencies:
            dependency_owner = task_owner_by_id[dependency_id]
            if dependency_owner != task.owner_agent_id and not transitively_depends(
                task.owner_agent_id,
                dependency_owner,
            ):
                owner_dependency_paths.append(
                    f"/proposal/tasks/{task_index}/dependencies"
                )
                owner_dependency_details.append(
                    f"task {task.id} depends on {dependency_id}, but Agent "
                    f"{task.owner_agent_id} does not depend on {dependency_owner}"
                )
                owner_dependency_subjects.extend(
                    (
                        (ResponseIssueSubjectKind.AGENT, dependency_owner),
                        (ResponseIssueSubjectKind.AGENT, task.owner_agent_id),
                        (ResponseIssueSubjectKind.TASK, dependency_id),
                        (ResponseIssueSubjectKind.TASK, task.id),
                    )
                )
    if owner_dependency_paths:
        raise _planning_model_invariant(
            "planning_task_owner_dependency",
            "; ".join(owner_dependency_details)[:1500],
            paths=tuple(dict.fromkeys(owner_dependency_paths)),
            subjects=_planning_subjects(*owner_dependency_subjects),
        )

    if require_canonical_cross_agent_projection:
        projection_paths: list[str] = []
        projection_subjects: list[tuple[ResponseIssueSubjectKind, str]] = []
        for task_index, task in enumerate(tasks):
            same_owner = tuple(
                dependency_id
                for dependency_id in task.dependencies
                if task_owner_by_id[dependency_id] == task.owner_agent_id
            )
            direct_upstream = set(agent_dependencies[task.owner_agent_id])
            derived_cross_agent = tuple(
                candidate.id
                for candidate in tasks
                if task_owner_by_id[candidate.id] in direct_upstream
            )
            canonical = tuple(dict.fromkeys((*same_owner, *derived_cross_agent)))
            if task.dependencies == canonical:
                continue
            projection_paths.append(f"/proposal/tasks/{task_index}/dependencies")
            projection_subjects.extend(
                (
                    (ResponseIssueSubjectKind.AGENT, task.owner_agent_id),
                    (ResponseIssueSubjectKind.TASK, task.id),
                    *(
                        (ResponseIssueSubjectKind.TASK, dependency_id)
                        for dependency_id in canonical
                    ),
                )
            )
        if projection_paths:
            raise _planning_model_invariant(
                "planning_task_dependency_projection",
                "task dependencies must match the Controller projection of the "
                "Agent DAG",
                paths=tuple(projection_paths),
                subjects=_planning_subjects(*projection_subjects),
            )


def validate_task_criterion_references(
    tasks: tuple[ProposedTask, ...],
    known_criterion_ids: Collection[str],
) -> None:
    """Reject task bindings outside a controller-known criterion contract."""

    covered = {criterion for task in tasks for criterion in task.acceptance_criteria}
    unknown = covered - set(known_criterion_ids)
    if unknown:
        message = "tasks reference unknown acceptance criteria: " + ", ".join(
            sorted(unknown)
        )
        raise _planning_model_invariant(
            "planning_task_criterion_reference",
            message,
            paths=tuple(
                f"/proposal/tasks/{index}/acceptance_criteria"
                for index, task in enumerate(tasks)
                if set(task.acceptance_criteria) & unknown
            ),
            subjects=_planning_subjects(
                *((ResponseIssueSubjectKind.CRITERION, item) for item in unknown),
                *(
                    (ResponseIssueSubjectKind.TASK, task.id)
                    for task in tasks
                    if set(task.acceptance_criteria) & unknown
                ),
            ),
        )


def validate_test_suite_writer_ownership(
    criteria: tuple[ProposedCriterion, ...],
    tasks: tuple[ProposedTask, ...],
    agents: tuple[ProposedAgent, ...],
) -> None:
    """Require a writable test author when a proposal promises a pytest suite."""

    agents_by_id = {agent.id: agent for agent in agents}
    for criterion in criteria:
        evidence = f"{criterion.description} {criterion.verification}"
        test_identity = "test" in criterion.id.lower() or any(
            "test" in requirement_id.lower()
            for requirement_id in criterion.requirement_ids
        )
        explicitly_promises_suite = re.search(
            r"\b(?:pytest|test) suite\b", criterion.description, re.IGNORECASE
        )
        if not explicitly_promises_suite and not (
            test_identity and re.search(r"\bpytest\b", evidence, re.IGNORECASE)
        ):
            continue
        candidates = [
            (index, task, agents_by_id[task.owner_agent_id])
            for index, task in enumerate(tasks)
            if criterion.id in task.acceptance_criteria
            and task.owner_agent_id in agents_by_id
            and agents_by_id[task.owner_agent_id].capability
            in {AgentCapability.IMPLEMENTATION, AgentCapability.INTEGRATION}
        ]
        if any(
            owner.workspace_scope in {"repository", "repository/tests"}
            and re.search(
                r"\b(?:write|create|author|add|implement|develop|extend|"
                r"maintain|update|build)\b.{0,250}\b(?:tests|test suite|test cases)\b",
                task.description,
                re.IGNORECASE,
            )
            for _, task, owner in candidates
        ):
            continue
        raise _planning_model_invariant(
            "planning_test_suite_writer_ownership",
            (
                f"criterion {criterion.id} requires a pytest test suite but no "
                "implementation or integration task explicitly authors tests "
                "within repository/tests; assign that work to a writer before "
                "a read-only Testing Agent verifies it"
            ),
            paths=tuple(
                f"/proposal/tasks/{index}/description" for index, _, _ in candidates
            )
            or ("/proposal/tasks",),
            subjects=_planning_subjects(
                (ResponseIssueSubjectKind.CRITERION, criterion.id),
                *(
                    (ResponseIssueSubjectKind.AGENT, owner.id)
                    for _, _, owner in candidates
                ),
            ),
        )


class PlanningProposalBody(BaseModel):
    """Complete semantic proposal returned before user approval."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str = Field(min_length=1, max_length=120)
    product_definition: ProductDefinition | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    requirements: tuple[str, ...] = Field(min_length=1)
    requirement_ids: tuple[str, ...] = Field(
        default=(),
        min_length=1,
        exclude_if=lambda values: not values,
    )
    non_goals: tuple[str, ...] = Field(
        default=(),
        min_length=1,
        exclude_if=lambda values: not values,
    )
    acceptance_criteria: tuple[ProposedCriterion, ...] = Field(
        min_length=1,
    )
    constraints: tuple[str, ...] = ()
    assumptions: tuple[str, ...] = ()
    assumption_decision_ids: tuple[str, ...] = Field(
        default=(),
        exclude_if=lambda values: not values,
    )
    decisions: tuple[PlanningDecisionRecord, ...] = Field(
        default=(),
        min_length=1,
        exclude_if=lambda values: not values,
    )
    objective: str = Field(min_length=1, max_length=1000)
    approach: tuple[str, ...] = Field(min_length=1)
    tasks: tuple[ProposedTask, ...] = Field(
        min_length=1,
        description=(
            "Work intent for proposed runtime Agents. Tasks describe approved "
            "focus but do not create Agents or grant permissions."
        ),
    )
    risks: tuple[str, ...] = ()
    agents: tuple[ProposedAgent, ...] = Field(min_length=2)
    iteration_limit: int = Field(ge=1)
    max_concurrency: int = Field(ge=1)
    revision_enabled: bool

    @field_validator("title", "objective")
    @classmethod
    def require_clean_text(cls, value: str) -> str:
        return _clean_text(value, label="proposal text")

    @field_validator(
        "requirements",
        "non_goals",
        "constraints",
        "assumptions",
        "approach",
        "risks",
    )
    @classmethod
    def require_clean_unique_text(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return _clean_unique(values, label="proposal")

    @field_validator("requirement_ids")
    @classmethod
    def require_stable_requirement_ids(
        cls,
        values: tuple[str, ...],
    ) -> tuple[str, ...]:
        cleaned = _clean_unique(values, label="proposal requirement ID")
        if any(re.fullmatch(r"REQ_[A-Z0-9_]+", value) is None for value in cleaned):
            raise ValueError("proposal requirements must use stable REQ_ IDs")
        return cleaned

    @field_validator("assumption_decision_ids")
    @classmethod
    def require_assumption_decision_ids(
        cls,
        values: tuple[str, ...],
    ) -> tuple[str, ...]:
        if any(re.fullmatch(r"DECISION_[A-Z0-9_]+", value) is None for value in values):
            raise ValueError("assumptions must reference stable DECISION_ IDs")
        return values

    @model_validator(mode="after")
    def validate_complete_proposal(self) -> Self:
        criterion_ids = tuple(item.id for item in self.acceptance_criteria)
        if len(criterion_ids) != len(set(criterion_ids)):
            duplicates = tuple(
                sorted(
                    {
                        criterion_id
                        for criterion_id in criterion_ids
                        if criterion_ids.count(criterion_id) > 1
                    }
                )
            )
            raise _planning_model_invariant(
                "planning_criterion_id_unique",
                "proposal acceptance criterion IDs must be unique",
                paths=("/proposal/acceptance_criteria",),
                subjects=_planning_subjects(
                    *((ResponseIssueSubjectKind.CRITERION, item) for item in duplicates)
                ),
            )
        agent_ids = tuple(agent.id for agent in self.agents)
        if len(agent_ids) != len(set(agent_ids)):
            duplicates = tuple(
                sorted(
                    {
                        agent_id
                        for agent_id in agent_ids
                        if agent_ids.count(agent_id) > 1
                    }
                )
            )
            raise _planning_model_invariant(
                "planning_agent_id_unique",
                "proposed Agent IDs must be unique",
                paths=("/proposal/agents",),
                subjects=_planning_subjects(
                    *((ResponseIssueSubjectKind.AGENT, item) for item in duplicates)
                ),
            )
        decision_ids = tuple(item.id for item in self.decisions)
        if len(decision_ids) != len(set(decision_ids)):
            duplicates = tuple(
                sorted(
                    {
                        decision_id
                        for decision_id in decision_ids
                        if decision_ids.count(decision_id) > 1
                    }
                )
            )
            raise _planning_model_invariant(
                "planning_decision_id_unique",
                "proposal decision IDs must be unique",
                paths=("/proposal/decisions",),
                subjects=_planning_subjects(
                    *((ResponseIssueSubjectKind.DECISION, item) for item in duplicates)
                ),
            )
        _validate_dag(
            agent_ids,
            {agent.id: agent.dependencies for agent in self.agents},
            label="Agent",
            path_prefix="/proposal/agents",
            subject_kind=ResponseIssueSubjectKind.AGENT,
        )
        implementation_agents = {
            agent.id
            for agent in self.agents
            if agent.capability
            in {AgentCapability.IMPLEMENTATION, AgentCapability.INTEGRATION}
        }
        if not implementation_agents:
            raise _planning_model_invariant(
                "planning_implementation_agent_required",
                "proposal requires an implementation Agent",
                paths=("/proposal/agents",),
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.CAPABILITY, "implementation")
                ),
            )
        quality_agents = {
            agent.id
            for agent in self.agents
            if agent.capability in {AgentCapability.TESTING, AgentCapability.REVIEW}
        }
        if not quality_agents:
            raise _planning_model_invariant(
                "planning_quality_agent_required",
                "proposal requires an independent quality Agent",
                paths=("/proposal/agents",),
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.CAPABILITY, "read_only_quality")
                ),
            )

        dependencies = {agent.id: agent.dependencies for agent in self.agents}

        def transitively_depends(agent_id: str, target: str) -> bool:
            pending = list(dependencies[agent_id])
            seen: set[str] = set()
            while pending:
                current = pending.pop()
                if current == target:
                    return True
                if current not in seen:
                    seen.add(current)
                    pending.extend(dependencies[current])
            return False

        quality_dependency_paths: list[str] = []
        quality_dependency_subjects: list[tuple[ResponseIssueSubjectKind, str]] = []
        for quality_agent in sorted(quality_agents):
            missing_dependencies = tuple(
                sorted(
                    implementation_agent
                    for implementation_agent in implementation_agents
                    if not transitively_depends(quality_agent, implementation_agent)
                )
            )
            if missing_dependencies:
                quality_dependency_paths.append(
                    f"/proposal/agents/{agent_ids.index(quality_agent)}/dependencies",
                )
                quality_dependency_subjects.extend(
                    (
                        (ResponseIssueSubjectKind.AGENT, quality_agent),
                        *(
                            (ResponseIssueSubjectKind.AGENT, item)
                            for item in missing_dependencies
                        ),
                    )
                )
        if quality_dependency_paths:
            raise _planning_model_invariant(
                "planning_quality_dependency_coverage",
                "every quality Agent must depend on every implementation path",
                paths=tuple(quality_dependency_paths),
                subjects=_planning_subjects(*quality_dependency_subjects),
            )

        validate_task_agent_bindings(
            self.tasks,
            dependencies,
            implementation_agents,
        )
        implementation_by_id = {
            agent.id: agent
            for agent in self.agents
            if agent.id in implementation_agents
        }
        unordered_writer_pairs: list[tuple[str, str]] = []
        ordered_writer_ids = tuple(
            agent.id for agent in self.agents if agent.id in implementation_agents
        )
        for index, agent_id in enumerate(ordered_writer_ids):
            agent = implementation_by_id[agent_id]
            for other_id in ordered_writer_ids[index + 1 :]:
                other = implementation_by_id[other_id]
                if not workspace_scopes_overlap(
                    agent.workspace_scope,
                    other.workspace_scope,
                ):
                    continue
                if not (
                    transitively_depends(agent_id, other_id)
                    or transitively_depends(other_id, agent_id)
                ):
                    unordered_writer_pairs.append((agent_id, other_id))
        if unordered_writer_pairs:
            involved_writer_ids = tuple(
                sorted(
                    {agent_id for pair in unordered_writer_pairs for agent_id in pair}
                )
            )
            conflicts = ", ".join(
                (
                    f"{first} ({implementation_by_id[first].workspace_scope}) <> "
                    f"{second} ({implementation_by_id[second].workspace_scope})"
                )
                for first, second in unordered_writer_pairs
            )
            raise _planning_model_invariant(
                "planning_writer_workspace_dependency_order",
                (
                    "overlapping writer workspace scopes must be dependency "
                    "ordered or made disjoint: "
                    f"{conflicts}. Add a dependency so one writer waits for "
                    "the other, or narrow the overlapping workspace_scope "
                    "values. The controller does not choose writer order."
                ),
                paths=tuple(
                    path
                    for agent_id in involved_writer_ids
                    for path in (
                        (f"/proposal/agents/{agent_ids.index(agent_id)}/dependencies"),
                        (
                            "/proposal/agents/"
                            f"{agent_ids.index(agent_id)}/workspace_scope"
                        ),
                    )
                ),
                subjects=_planning_subjects(
                    *(
                        (ResponseIssueSubjectKind.AGENT, agent_id)
                        for agent_id in involved_writer_ids
                    )
                ),
            )
        covered = {
            criterion
            for task in self.tasks
            if task.owner_agent_id in implementation_agents
            for criterion in task.acceptance_criteria
        }
        expected = set(criterion_ids)
        missing = expected - covered
        if missing:
            writer_task_indexes = tuple(
                index
                for index, task in enumerate(self.tasks)
                if task.owner_agent_id in implementation_agents
            )
            message = (
                "writer tasks do not cover proposal acceptance criteria: "
                + ", ".join(sorted(missing))
            )
            raise _planning_model_invariant(
                "planning_writer_criterion_coverage",
                message,
                paths=(
                    (f"/proposal/tasks/{writer_task_indexes[0]}/acceptance_criteria")
                    if len(writer_task_indexes) == 1
                    else "/proposal/tasks",
                ),
                subjects=_planning_subjects(
                    *((ResponseIssueSubjectKind.CRITERION, item) for item in missing)
                ),
            )
        if self.max_concurrency > len(self.agents):
            raise _planning_model_invariant(
                "planning_concurrency_agent_bound",
                "proposal concurrency cannot exceed its Agent count",
                paths=("/proposal/max_concurrency",),
            )
        if self.revision_enabled != (self.iteration_limit > 1):
            raise _planning_model_invariant(
                "planning_revision_iteration_consistency",
                "revision_enabled must equal whether iteration_limit exceeds one",
                paths=(
                    "/proposal/iteration_limit",
                    "/proposal/revision_enabled",
                ),
            )
        return self


def validate_question_admission(
    question: PlanningQuestion,
    *,
    previous_question_ids: Collection[str] = (),
) -> None:
    """Reject questions outside the deterministic responsibility matrix."""

    if question.id in set(previous_question_ids):
        raise _planning_context_invariant(
            "planning_question_id_reused",
            f"Planning question ID was already used: {question.id}",
            paths=("/question",),
            subjects=_planning_subjects(
                (ResponseIssueSubjectKind.QUESTION, question.id)
            ),
        )
    if question.decision_category is None or question.decision_owner is None:
        raise _planning_context_invariant(
            "planning_question_contract_required",
            "Planning question is missing decision category or owner",
            paths=("/question",),
            subjects=_planning_subjects(
                (ResponseIssueSubjectKind.QUESTION, question.id)
            ),
        )
    expected = _DECISION_AUTHORITY[question.decision_category]
    if question.decision_owner is not expected:
        message = (
            f"Planning question category {question.decision_category.value} belongs "
            f"to {expected.value}, not {question.decision_owner.value}"
        )
        raise _planning_context_invariant(
            "planning_question_authority",
            message,
            paths=("/question",),
            subjects=_planning_subjects(
                (ResponseIssueSubjectKind.QUESTION, question.id)
            ),
        )
    if expected in {
        PlanningDecisionAuthority.AGENT_AUTONOMY,
        PlanningDecisionAuthority.CONTROLLER_POLICY,
    }:
        raise _planning_context_invariant(
            "planning_question_user_authority",
            (
                "Planning cannot ask the user to decide "
                f"{question.decision_category.value}"
            ),
            paths=("/question",),
            subjects=_planning_subjects(
                (ResponseIssueSubjectKind.QUESTION, question.id)
            ),
        )
    if (
        question.product_definition_dimensions
        and question.decision_category
        is not PlanningDecisionCategory.PRODUCT_REQUIREMENT
    ):
        raise _planning_context_invariant(
            "planning_product_question_authority",
            "product-definition clarification belongs to user product requirements",
            paths=("/question",),
            subjects=_planning_subjects(
                (ResponseIssueSubjectKind.QUESTION, question.id)
            ),
        )
    if not question.missing_evidence:
        raise _planning_context_invariant(
            "planning_question_missing_evidence",
            "Planning question must name the missing evidence",
            paths=("/question",),
            subjects=_planning_subjects(
                (ResponseIssueSubjectKind.QUESTION, question.id)
            ),
        )
    if not question.material_consequences:
        raise _planning_context_invariant(
            "planning_question_material_consequence",
            "Planning question must name a material consequence",
            paths=("/question",),
            subjects=_planning_subjects(
                (ResponseIssueSubjectKind.QUESTION, question.id)
            ),
        )
    expected_dimensions = question.product_definition_dimensions
    invalid_options = tuple(
        option.id
        for option in question.options
        if tuple(value.dimension for value in option.product_definition_values)
        != expected_dimensions
    )
    if invalid_options:
        raise _planning_context_invariant(
            "planning_question_option_scope",
            (
                "Planning question option values must exactly match the declared "
                "product-definition dimension order; invalid options: "
                + ", ".join(invalid_options)
            ),
            paths=("/question",),
            subjects=_planning_subjects(
                (ResponseIssueSubjectKind.QUESTION, question.id)
            ),
        )
    maturity_values = tuple(
        value.value
        for option in question.options
        for value in option.product_definition_values
        if value.dimension is ProductDefinitionDimension.DELIVERY_MATURITY
    )
    allowed_maturity = {item.value for item in DeliveryMaturity}
    if any(value not in allowed_maturity for value in maturity_values):
        raise _planning_context_invariant(
            "planning_question_maturity_option",
            "Planning maturity options must use canonical delivery-maturity values",
            paths=("/question",),
            subjects=_planning_subjects(
                (ResponseIssueSubjectKind.QUESTION, question.id)
            ),
        )


def _normalized_evidence_text(value: str) -> str:
    """Normalize user-visible text only enough for attributable quote matching."""

    return " ".join(value.casefold().split())


_MATURITY_EVIDENCE_ALIASES = {
    DeliveryMaturity.THROWAWAY_PROTOTYPE: (
        "throwaway prototype",
        "personal local one time helper",
    ),
    DeliveryMaturity.USABLE_LOCAL_PRODUCT: (
        "usable local product",
        "personal reusable local tool",
    ),
    DeliveryMaturity.RELEASABLE_SMALL_PRODUCT: (
        "releasable small product",
        "reusable for others",
    ),
}


def _maturity_levels_in_answer(value: str) -> frozenset[DeliveryMaturity]:
    """Recognize only the canonical levels and labels exposed by Planning."""

    normalized = re.sub(r"[_-]+", " ", _normalized_evidence_text(value))
    normalized = " ".join(re.findall(r"[\w]+", normalized))
    return frozenset(
        level
        for level, aliases in _MATURITY_EVIDENCE_ALIASES.items()
        if any(alias in normalized for alias in aliases)
    )


def _validate_decision_provenance(
    body: PlanningProposalBody,
    *,
    normalized_inputs: tuple[str, ...],
    require_current_provenance: bool,
) -> None:
    """Separate model-authored quote defects from genuinely missing user input."""

    quote_invariants: list[_PlanningInvariant] = []
    for decision_index, decision in enumerate(body.decisions):
        provenance = decision.provenance
        if provenance is None:
            if not require_current_provenance:
                if (
                    decision.authority is PlanningDecisionAuthority.USER
                    and decision.question_id is None
                ):
                    raise _planning_context_invariant(
                        "planning_legacy_user_decision_source",
                        (
                            f"decision {decision.id} has neither direct-input nor "
                            "question provenance"
                        ),
                        paths=(f"/proposal/decisions/{decision_index}",),
                        subjects=_planning_subjects(
                            (ResponseIssueSubjectKind.DECISION, decision.id)
                        ),
                        failure_class=ResponseFailureClass.MISSING_USER_DECISION,
                        authority=ResponseIssueAuthority.USER,
                    )
                continue
            authority = (
                ResponseIssueAuthority.USER
                if decision.authority is PlanningDecisionAuthority.USER
                else ResponseIssueAuthority.MODEL
            )
            failure_class = (
                ResponseFailureClass.MISSING_USER_DECISION
                if authority is ResponseIssueAuthority.USER
                else ResponseFailureClass.SEMANTIC_CONTEXT
            )
            raise _planning_context_invariant(
                "planning_decision_provenance_required",
                f"current decision {decision.id} requires typed provenance",
                paths=(f"/proposal/decisions/{decision_index}/provenance",),
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.DECISION, decision.id)
                ),
                failure_class=failure_class,
                authority=authority,
            )
        if provenance.kind is PlanningDecisionProvenanceKind.EXPLICIT_INPUT and not any(
            _normalized_evidence_text(provenance.source) in value
            for value in normalized_inputs
        ):
            invariant = _PlanningInvariant(
                invariant_id="planning_decision_explicit_source",
                message=(
                    f"decision {decision.id} claims explicit user input that is "
                    "not present in the Planning request or a user revision; "
                    "source must quote one contiguous verbatim substring of "
                    "the existing user input, not a label or invented permission"
                ),
                paths=(f"/proposal/decisions/{decision_index}/provenance/source",),
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.DECISION, decision.id)
                ),
            )
            if not normalized_inputs:
                raise _PlanningContextInvariantError(
                    invariant,
                    failure_class=ResponseFailureClass.MISSING_USER_DECISION,
                    authority=ResponseIssueAuthority.USER,
                )
            quote_invariants.append(invariant)
            continue
        if (
            provenance.kind is PlanningDecisionProvenanceKind.EXPLICIT_INPUT
            and _normalized_evidence_text(decision.summary)
            not in _normalized_evidence_text(provenance.source)
        ):
            raise _planning_context_invariant(
                "planning_decision_explicit_summary",
                (
                    f"decision {decision.id} summary must be one contiguous "
                    "direct-input excerpt of at most "
                    f"{MAX_PLANNING_DECISION_SUMMARY_CHARACTERS} characters"
                ),
                paths=(f"/proposal/decisions/{decision_index}/summary",),
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.DECISION, decision.id)
                ),
            )

    if quote_invariants:
        raise _PlanningContextInvariantsError(tuple(quote_invariants))


def _product_definition_dimension_invariant(
    *,
    dimension: ProductDefinitionDimension,
    item: ProductDefinitionBasis,
    definition: ProductDefinition,
    requirement_ids: set[str],
    criterion_ids: set[str],
    decision_ids: set[str],
    decisions: Mapping[str, PlanningDecisionRecord],
    normalized_inputs: tuple[str, ...],
    question_contracts: Mapping[str, _PlanningQuestionContract] | None,
    allow_legacy_decision_links: bool,
    allow_legacy_workflow_exemption: bool,
) -> _PlanningInvariant | None:
    """Return one atomic, coherently repairable issue for a product dimension."""

    path = f"/proposal/product_definition/{dimension.value}"

    def issue(
        invariant_id: str,
        message: str,
        *,
        subjects: tuple[ResponseIssueSubject, ...] = (),
        failure_class: ResponseFailureClass = ResponseFailureClass.SEMANTIC_CONTEXT,
        authority: ResponseIssueAuthority = ResponseIssueAuthority.MODEL,
        related_paths: tuple[str, ...] = (),
    ) -> _PlanningInvariant:
        return _PlanningInvariant(
            invariant_id=invariant_id,
            message=message,
            paths=tuple(sorted({path, *related_paths})),
            subjects=subjects,
            failure_class=failure_class,
            authority=authority,
        )

    if (
        dimension is ProductDefinitionDimension.PRIMARY_WORKFLOW
        and item.disposition is ProductDefinitionDisposition.NOT_MATERIAL
        and not allow_legacy_workflow_exemption
    ):
        return issue(
            "planning_product_workflow_required",
            "primary workflow is always material, including a throwaway prototype; "
            "preserve its explicit user input or ask a focused question, and link "
            "the workflow to the requirements it drives",
        )

    if (
        item.disposition is ProductDefinitionDisposition.NOT_MATERIAL
        and not allow_legacy_decision_links
        and (item.requirement_ids or item.criterion_ids or item.decision_ids)
    ):
        return issue(
            "planning_product_not_material_trace",
            (
                f"{dimension.value} is not material and cannot claim a "
                "downstream requirement, criterion, or decision effect"
            ),
        )

    unknown_requirements = set(item.requirement_ids) - requirement_ids
    unknown_criteria = set(item.criterion_ids) - criterion_ids
    unknown_decisions = set(item.decision_ids) - decision_ids
    if unknown_requirements or unknown_criteria or unknown_decisions:
        details = []
        reference_paths = []
        if unknown_requirements:
            details.append("requirements " + ", ".join(sorted(unknown_requirements)))
            reference_paths.append(f"{path}/requirement_ids")
        if unknown_criteria:
            details.append("criteria " + ", ".join(sorted(unknown_criteria)))
            reference_paths.append(f"{path}/criterion_ids")
        if unknown_decisions:
            details.append("decisions " + ", ".join(sorted(unknown_decisions)))
            reference_paths.append(f"{path}/decision_ids")
        return _PlanningInvariant(
            invariant_id="planning_product_definition_reference",
            message=(
                f"{dimension.value} references unknown downstream " + "; ".join(details)
            ),
            paths=tuple(reference_paths),
        )

    if item.disposition is ProductDefinitionDisposition.EXPLICIT_INPUT:
        source_is_exact = bool(normalized_inputs) and any(
            _normalized_evidence_text(item.source) in value
            for value in normalized_inputs
        )
        statement = getattr(item, "statement", None)
        source_text = _normalized_evidence_text(item.source)
        statement_text = (
            None if statement is None else _normalized_evidence_text(statement)
        )
        statement_preserves_source = (
            statement_text is None
            or statement_text == source_text
            or (not source_text.endswith(".") and statement_text == f"{source_text}.")
        )
        if not source_is_exact:
            return issue(
                "planning_product_explicit_provenance",
                (
                    f"{dimension.value} explicit_input requires source to be one "
                    "contiguous verbatim substring of a user input, with no label, "
                    "quote delimiters, stitched excerpts, ellipsis, or commentary. "
                    "If the dimension is not explicit, choose the truthful "
                    "disposition and its source."
                ),
            )
        if not statement_preserves_source:
            return issue(
                "planning_product_explicit_statement",
                (
                    f"{dimension.value} source already quotes user input correctly; "
                    "keep that source and set statement to the same wording. "
                    "Only case, whitespace, and one final sentence period may "
                    "differ: do not omit leading words or paraphrase."
                ),
            )
        if item.decision_ids and not allow_legacy_decision_links:
            return issue(
                "planning_product_explicit_decision_trace",
                (
                    f"{dimension.value} explicit_input is already attributable to "
                    "its exact user source and cannot cite a separate decision record"
                ),
            )
        return None

    if item.disposition is ProductDefinitionDisposition.RESOLVED_QUESTION:
        linked = tuple(
            decision
            for decision in decisions.values()
            if decision.resolved_question_id == item.source
        )
        if (
            len(linked) != 1
            or linked[0].authority is not PlanningDecisionAuthority.USER
            or linked[0].category is not PlanningDecisionCategory.PRODUCT_REQUIREMENT
        ):
            return issue(
                "planning_product_question_source",
                (
                    f"{dimension.value} must reference one user-owned product "
                    "question decision and cite its ID. If no admitted user "
                    "question exists, do not invent one: change the dimension to "
                    "explicit_input with identical verbatim source and statement "
                    "when the user supplied it, or to planner_recommendation with "
                    "source 'planner' and a corresponding Planner decision."
                ),
                related_paths=("/proposal/decisions",),
            )
        if (
            linked[0].id not in item.decision_ids
            if allow_legacy_decision_links
            else set(item.decision_ids) != {linked[0].id}
        ):
            return issue(
                "planning_product_question_decision_trace",
                (f"{dimension.value} must cite only its resolved question decision"),
            )
        if question_contracts is None:
            return None
        contract = question_contracts.get(item.source)
        subjects = _planning_subjects((ResponseIssueSubjectKind.QUESTION, item.source))
        if (
            contract is None
            or contract.category is not PlanningDecisionCategory.PRODUCT_REQUIREMENT
            or contract.owner is not PlanningDecisionAuthority.USER
        ):
            return issue(
                "planning_product_question_dimension",
                f"{dimension.value} was not resolved by its declared question",
                subjects=subjects,
            )
        if dimension not in contract.product_definition_dimensions:
            if dimension not in _USER_DECISION_PRODUCT_DIMENSIONS:
                return issue(
                    "planning_product_question_dimension",
                    (
                        f"{dimension.value} was not resolved by its declared "
                        "question; use an attributable Planner recommendation "
                        "or an exact explicit user input instead"
                    ),
                    subjects=subjects,
                )
            return issue(
                "planning_product_question_dimension",
                f"{dimension.value} was not resolved by its declared question",
                subjects=subjects,
                failure_class=ResponseFailureClass.MISSING_USER_DECISION,
                authority=ResponseIssueAuthority.USER,
            )
        resolved_value = (
            definition.delivery_maturity.level.value.replace("_", " ")
            if dimension is ProductDefinitionDimension.DELIVERY_MATURITY
            else getattr(item, "statement", "")
        )
        if contract.answer is not None:
            exact_dimension_value = dict(contract.answer_dimension_values).get(
                dimension
            )
            maturity_levels = (
                _maturity_levels_in_answer(contract.answer)
                if dimension is ProductDefinitionDimension.DELIVERY_MATURITY
                and exact_dimension_value is None
                else frozenset()
            )
            answer_preserves_value = (
                _normalized_evidence_text(resolved_value)
                == _normalized_evidence_text(exact_dimension_value.replace("_", " "))
                if exact_dimension_value is not None
                else maturity_levels == {definition.delivery_maturity.level}
                if dimension is ProductDefinitionDimension.DELIVERY_MATURITY
                else _normalized_evidence_text(resolved_value)
                in _normalized_evidence_text(contract.answer)
            )
            if not answer_preserves_value:
                missing_maturity_answer = (
                    dimension is ProductDefinitionDimension.DELIVERY_MATURITY
                    and exact_dimension_value is None
                    and not maturity_levels
                )
                return issue(
                    "planning_product_question_answer",
                    f"{dimension.value} is not preserved in its user answer",
                    subjects=subjects,
                    failure_class=(
                        ResponseFailureClass.MISSING_USER_DECISION
                        if missing_maturity_answer
                        else ResponseFailureClass.SEMANTIC_CONTEXT
                    ),
                    authority=(
                        ResponseIssueAuthority.USER
                        if missing_maturity_answer
                        else ResponseIssueAuthority.MODEL
                    ),
                )
        else:
            approved_values = dict(contract.approved_dimension_values)
            previous_value = approved_values.get(dimension)
            if previous_value is None or _normalized_evidence_text(
                resolved_value
            ) != _normalized_evidence_text(previous_value):
                return issue(
                    "planning_product_question_revision",
                    f"{dimension.value} changed without a new user answer",
                    subjects=subjects,
                )
        return None

    if item.disposition is ProductDefinitionDisposition.PLANNER_RECOMMENDATION:
        if dimension in _USER_DECISION_PRODUCT_DIMENSIONS:
            return _planning_user_decision_invariant(dimension)
        expected_category = {
            ProductDefinitionDimension.USABILITY_EXPECTATIONS: (
                PlanningDecisionCategory.ACCEPTANCE_SCOPE
            ),
            ProductDefinitionDimension.OPERATIONAL_EXPECTATIONS: (
                PlanningDecisionCategory.ACCEPTANCE_SCOPE
            ),
            ProductDefinitionDimension.DELIVERY_EXPECTATIONS: (
                PlanningDecisionCategory.DELIVERY
            ),
        }[dimension]
        decision_related_paths = (
            ()
            if any(
                decision.authority is PlanningDecisionAuthority.PLANNER_PROPOSAL
                and decision.category is expected_category
                for decision in decisions.values()
            )
            else ("/proposal/decisions",)
        )
        if item.source != "planner" or not item.decision_ids:
            return issue(
                "planning_product_recommendation_source",
                f"{dimension.value} Planner recommendation needs decision provenance",
                related_paths=decision_related_paths,
            )
        if any(
            decisions[decision_id].authority
            is not PlanningDecisionAuthority.PLANNER_PROPOSAL
            for decision_id in item.decision_ids
        ):
            return issue(
                "planning_product_recommendation_authority",
                f"{dimension.value} references a non-Planner decision",
                related_paths=decision_related_paths,
            )
        category_matches = tuple(
            decisions[decision_id].category is expected_category
            for decision_id in item.decision_ids
        )
        if not (
            any(category_matches)
            if allow_legacy_decision_links
            else all(category_matches)
        ):
            return issue(
                "planning_product_recommendation_category",
                (
                    f"{dimension.value} may cite only its corresponding "
                    "Planner decision category"
                ),
                related_paths=decision_related_paths,
            )
        return None

    if dimension is ProductDefinitionDimension.DELIVERY_MATURITY:
        return issue(
            "planning_product_maturity_required",
            "delivery maturity is always material to the approved product",
            failure_class=ResponseFailureClass.MISSING_USER_DECISION,
            authority=ResponseIssueAuthority.USER,
        )
    if (
        dimension
        in {
            ProductDefinitionDimension.TARGET_USERS,
            ProductDefinitionDimension.PRIMARY_WORKFLOW,
        }
        and definition.delivery_maturity.level
        is not DeliveryMaturity.THROWAWAY_PROTOTYPE
    ):
        return issue(
            "planning_product_user_decision_required",
            f"{dimension.value} may be not_material only for a throwaway prototype",
            failure_class=ResponseFailureClass.MISSING_USER_DECISION,
            authority=ResponseIssueAuthority.USER,
        )
    if item.source != "planner":
        return issue(
            "planning_product_not_material_source",
            (
                f"{dimension.value} not_material disposition must be "
                "attributable to Planning"
            ),
        )
    return None


def _validate_product_definition(
    body: PlanningProposalBody,
    *,
    decisions: Mapping[str, PlanningDecisionRecord],
    user_inputs: Collection[str],
    question_contracts: Mapping[str, _PlanningQuestionContract] | None,
    allowed_criterion_ids: Collection[str] = (),
    allow_legacy_decision_links: bool = False,
    allow_legacy_workflow_exemption: bool = False,
) -> None:
    """Require attributable product depth with real downstream plan effects."""

    definition = body.product_definition
    if definition is None:
        raise _planning_context_invariant(
            "planning_product_definition_required",
            "current proposals require an approved product definition",
            paths=("/proposal/product_definition",),
        )

    requirement_ids = set(body.requirement_ids)
    criterion_ids = {
        *(criterion.id for criterion in body.acceptance_criteria),
        *allowed_criterion_ids,
    }
    decision_ids = set(decisions)
    normalized_inputs = tuple(_normalized_evidence_text(value) for value in user_inputs)
    dimension_invariants = tuple(
        invariant
        for dimension, item in definition.dimensions()
        if (
            invariant := _product_definition_dimension_invariant(
                dimension=dimension,
                item=item,
                definition=definition,
                requirement_ids=requirement_ids,
                criterion_ids=criterion_ids,
                decision_ids=decision_ids,
                decisions=decisions,
                normalized_inputs=normalized_inputs,
                question_contracts=question_contracts,
                allow_legacy_decision_links=allow_legacy_decision_links,
                allow_legacy_workflow_exemption=allow_legacy_workflow_exemption,
            )
        )
        is not None
    )
    if dimension_invariants:
        raise _PlanningContextInvariantsError(dimension_invariants)

    if (
        definition.target_users.disposition
        is not ProductDefinitionDisposition.NOT_MATERIAL
        and not definition.target_users.requirement_ids
    ):
        raise _planning_context_invariant(
            "planning_product_audience_effect",
            "target users must affect at least one requirement",
            paths=("/proposal/product_definition/target_users/requirement_ids",),
        )
    if (
        definition.primary_workflow.disposition
        is not ProductDefinitionDisposition.NOT_MATERIAL
        and not definition.primary_workflow.requirement_ids
    ):
        raise _planning_context_invariant(
            "planning_product_workflow_effect",
            "primary workflow must affect at least one requirement",
            paths=("/proposal/product_definition/primary_workflow/requirement_ids",),
        )
    for dimension, item in (
        (
            ProductDefinitionDimension.USABILITY_EXPECTATIONS,
            definition.usability_expectations,
        ),
        (
            ProductDefinitionDimension.OPERATIONAL_EXPECTATIONS,
            definition.operational_expectations,
        ),
    ):
        if (
            item.disposition is not ProductDefinitionDisposition.NOT_MATERIAL
            and not item.criterion_ids
        ):
            raise _planning_context_invariant(
                "planning_product_quality_effect",
                f"{dimension.value} must affect at least one acceptance criterion",
                paths=(
                    f"/proposal/product_definition/{dimension.value}/criterion_ids",
                ),
            )


def _specialized_review_authority(
    criterion: ProposedCriterion,
    definition: ProductDefinition | None,
) -> AcceptanceAuthority | None:
    """Derive specialist authority from existing typed acceptance relationships."""

    requires_security = set(criterion.review_boundaries) == set(_ALL_REVIEW_BOUNDARIES)
    requires_experience = bool(
        definition is not None
        and criterion.id in definition.primary_workflow.criterion_ids
        and criterion.id in definition.usability_expectations.criterion_ids
    )
    if requires_security and requires_experience:
        raise ValueError(
            f"criterion {criterion.id} combines security and user-experience "
            "acceptance authority; split the claims into independently assigned "
            "criteria"
        )
    if requires_security:
        return AcceptanceAuthority.SECURITY
    if requires_experience:
        return AcceptanceAuthority.USER_EXPERIENCE
    return None


def _resolve_review_scope_assignments(
    *,
    criteria: Collection[ProposedCriterion],
    definition: ProductDefinition | None,
    agents: Collection[ProposedAgent | AgentSpec],
    profile_criterion_ids: Collection[str] = (),
) -> tuple[dict[str, tuple[str, ...]], tuple[_PlanningInvariant, ...]]:
    """Resolve one non-overlapping Reviewer owner for every manual criterion."""

    criterion_items = tuple(criteria)
    fixed_criteria = tuple(dict.fromkeys(profile_criterion_ids))
    agent_items = tuple(agents)
    agents_by_id = {agent.id: agent for agent in agent_items}
    reviewers = tuple(
        agent for agent in agent_items if agent.capability is AgentCapability.REVIEW
    )
    reviewer_ids = {agent.id for agent in reviewers}
    general_reviewers = tuple(
        agent
        for agent in reviewers
        if specialization_contract(agent.specialization).acceptance_authority
        is AcceptanceAuthority.GENERAL_REVIEW
    )
    scopes: dict[str, list[str]] = {agent.id: [] for agent in reviewers}
    invariants: list[_PlanningInvariant] = []

    if (criterion_items or fixed_criteria) and not reviewers:
        return {}, (
            _PlanningInvariant(
                invariant_id="planning_review_scope_reviewer_required",
                message=("manual acceptance requires an independent review Agent"),
                paths=("/proposal/agents",),
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.CAPABILITY, "review")
                ),
            ),
        )

    def generic_owner(
        explicit: tuple[ProposedAgent | AgentSpec, ...],
    ) -> ProposedAgent | AgentSpec | None:
        explicit_general = tuple(
            agent
            for agent in explicit
            if specialization_contract(agent.specialization).acceptance_authority
            is AcceptanceAuthority.GENERAL_REVIEW
        )
        if len(explicit_general) == 1:
            return explicit_general[0]
        if len(explicit_general) > 1:
            return None
        if len(explicit) == 1:
            return explicit[0]
        if explicit:
            return None
        if len(general_reviewers) == 1:
            return general_reviewers[0]
        if len(reviewers) == 1:
            return reviewers[0]
        return None

    for criterion_index, criterion in enumerate(criterion_items):
        explicit_reviewers = tuple(
            agents_by_id[agent_id]
            for agent_id in criterion.verification_agent_ids
            if agent_id in reviewer_ids
        )
        try:
            required_authority = _specialized_review_authority(
                criterion,
                definition,
            )
        except ValueError as error:
            invariants.append(
                _PlanningInvariant(
                    invariant_id="planning_criterion_review_authority_conflict",
                    message=str(error),
                    paths=(
                        f"/proposal/acceptance_criteria/{criterion_index}",
                        "/proposal/product_definition/primary_workflow/criterion_ids",
                        "/proposal/product_definition/usability_expectations/criterion_ids",
                    ),
                    subjects=_planning_subjects(
                        (ResponseIssueSubjectKind.CRITERION, criterion.id)
                    ),
                )
            )
            continue

        if required_authority is None:
            owner = generic_owner(explicit_reviewers)
            if owner is None:
                invariants.append(
                    _PlanningInvariant(
                        invariant_id="planning_criterion_review_scope_ambiguous",
                        message=(
                            f"criterion {criterion.id} does not identify one "
                            "unambiguous Review owner"
                        ),
                        paths=(
                            f"/proposal/acceptance_criteria/{criterion_index}/"
                            "verification_agent_ids",
                        ),
                        subjects=_planning_subjects(
                            (ResponseIssueSubjectKind.CRITERION, criterion.id),
                            *(
                                (ResponseIssueSubjectKind.AGENT, agent.id)
                                for agent in explicit_reviewers
                            ),
                        ),
                    )
                )
                continue
        else:
            matching = tuple(
                agent
                for agent in explicit_reviewers
                if specialization_contract(agent.specialization).acceptance_authority
                is required_authority
            )
            if len(matching) != 1 or len(explicit_reviewers) != 1:
                label = (
                    "security"
                    if required_authority is AcceptanceAuthority.SECURITY
                    else "user-experience"
                )
                available_matching = tuple(
                    agent
                    for agent in reviewers
                    if specialization_contract(
                        agent.specialization
                    ).acceptance_authority
                    is required_authority
                )
                correction_paths = (
                    f"/proposal/acceptance_criteria/{criterion_index}/"
                    "verification_agent_ids",
                )
                if len(available_matching) != 1:
                    correction_paths = ("/proposal/agents", *correction_paths)
                invariants.append(
                    _PlanningInvariant(
                        invariant_id="planning_criterion_specialist_required",
                        message=(
                            f"criterion {criterion.id} requires exactly one Review "
                            f"owner with {label} acceptance authority in its "
                            "verification assignment"
                        ),
                        paths=correction_paths,
                        subjects=_planning_subjects(
                            (ResponseIssueSubjectKind.CRITERION, criterion.id),
                            (
                                ResponseIssueSubjectKind.CAPABILITY,
                                required_authority.value,
                            ),
                            *(
                                (ResponseIssueSubjectKind.AGENT, agent.id)
                                for agent in explicit_reviewers
                            ),
                        ),
                    )
                )
                continue
            owner = matching[0]
        scopes[owner.id].append(criterion.id)

    if fixed_criteria:
        profile_owner = generic_owner(())
        if profile_owner is None:
            invariants.append(
                _PlanningInvariant(
                    invariant_id="planning_profile_review_scope_ambiguous",
                    message=(
                        "controller-owned profile criteria require one unambiguous "
                        "general Review owner"
                    ),
                    paths=("/proposal/agents",),
                    subjects=_planning_subjects(
                        (ResponseIssueSubjectKind.CAPABILITY, "general_review")
                    ),
                )
            )
        else:
            scopes[profile_owner.id].extend(fixed_criteria)

    if not invariants:
        unused = tuple(agent for agent in reviewers if not scopes[agent.id])
        if unused:
            invariants.append(
                _PlanningInvariant(
                    invariant_id="planning_review_agent_scope_required",
                    message=(
                        "every Review Agent requires an assigned acceptance scope: "
                        + ", ".join(agent.id for agent in unused)
                    ),
                    paths=("/proposal/agents",),
                    subjects=_planning_subjects(
                        *(
                            (ResponseIssueSubjectKind.AGENT, agent.id)
                            for agent in unused
                        )
                    ),
                )
            )

    return (
        {agent_id: tuple(criterion_ids) for agent_id, criterion_ids in scopes.items()},
        tuple(invariants),
    )


def _review_task_scope_invariants(
    *,
    tasks: Collection[ProposedTask],
    review_scope_by_agent: Mapping[str, Collection[str]],
) -> tuple[_PlanningInvariant, ...]:
    """Reject Review work that claims another Reviewer's acceptance authority."""

    invariants: list[_PlanningInvariant] = []
    normalized_scopes = {
        agent_id: set(criterion_ids)
        for agent_id, criterion_ids in review_scope_by_agent.items()
    }
    for task_index, task in enumerate(tasks):
        scope = normalized_scopes.get(task.owner_agent_id)
        if scope is None:
            continue
        outside_scope = tuple(
            criterion_id
            for criterion_id in task.acceptance_criteria
            if criterion_id not in scope
        )
        if not outside_scope:
            continue
        invariants.append(
            _PlanningInvariant(
                invariant_id="planning_review_task_scope",
                message=(
                    f"Review task {task.id} owned by {task.owner_agent_id} claims "
                    "criteria outside its compiled Review scope: "
                    + ", ".join(outside_scope)
                ),
                paths=(f"/proposal/tasks/{task_index}",),
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.TASK, task.id),
                    (ResponseIssueSubjectKind.AGENT, task.owner_agent_id),
                    *(
                        (ResponseIssueSubjectKind.CRITERION, criterion_id)
                        for criterion_id in outside_scope
                    ),
                ),
            )
        )
    return tuple(invariants)


def _compile_team_topology_projection(
    body: PlanningProposalBody,
) -> tuple[ProductDefinition | None, tuple[PlanningDecisionRecord, ...]]:
    """Project team and topology-dependent cost text from the typed Agent graph."""

    specialization_counts: dict[AgentSpecialization, int] = {}
    for agent in body.agents:
        specialization_counts[agent.specialization] = (
            specialization_counts.get(agent.specialization, 0) + 1
        )
    composition = ", ".join(
        f"{specialization.value}={count}"
        for specialization, count in specialization_counts.items()
    )
    summary = (
        f"Controller-derived from the typed Agent graph: {len(body.agents)} runtime "
        f"Agents; specialization composition: {composition}. The typed Agent "
        "identities and dependencies are the sole runtime-team authority."
    )
    rationale = (
        "The Planner proposes the typed Agent graph; the Controller validates its "
        "capabilities, permissions, dependencies, outputs, and acceptance scopes. "
        "Per-Agent rationales below explain the task-specific composition."
    )
    cost_summary = (
        "Controller-derived execution-cost scope from the typed Agent graph: "
        f"{len(body.agents)} runtime Agents across {composition}. Planning and "
        "Agent calls share the approved task-wide model budget, and actual cost is "
        "metered from settled calls. This summary cannot authorize another Agent "
        "or an independent budget."
    )
    product_definition = body.product_definition
    if product_definition is not None:
        product_definition = product_definition.model_copy(
            update={
                "impact": product_definition.impact.model_copy(
                    update={"team": summary, "cost": cost_summary}
                )
            }
        )
    decisions = tuple(
        decision.model_copy(update={"summary": summary, "rationale": rationale})
        if decision.category is PlanningDecisionCategory.TEAM
        else decision
        for decision in body.decisions
    )
    return product_definition, decisions


def _compile_model_route_projection(
    decisions: Collection[PlanningDecisionRecord],
    model_routes: ModelRoutePlan,
) -> tuple[PlanningDecisionRecord, ...]:
    """Project model-route decisions from the resolved Controller plan."""

    primary_route_count = len(
        {assignment.primary_route_id for assignment in model_routes.assignments}
    )
    switch_conditions = (
        ", ".join(
            condition.value for condition in model_routes.authorized_switch_conditions
        )
        or "none"
    )
    summary = (
        "Controller-derived from the approved model route plan: "
        f"runtime Agent assignments: {len(model_routes.assignments)}; authorized "
        f"route count: {len(model_routes.routes)}; primary route count: "
        f"{primary_route_count}; mode: {model_routes.mode.value}; authorized switch "
        f"conditions: {switch_conditions}. Per-Agent assignments shown below are "
        "the sole runtime model-routing authority."
    )
    rationale = (
        "The Controller resolves every Agent from the user-authorized routing "
        "policy, executable capability, and any approved per-Agent override. "
        "Planner prose cannot create, remove, or switch a model route."
    )
    return tuple(
        decision.model_copy(update={"summary": summary, "rationale": rationale})
        if decision.category is PlanningDecisionCategory.MODEL_ROUTE
        else decision
        for decision in decisions
    )


def validate_planning_clarity(
    body: PlanningProposalBody,
    *,
    source_request: str | None = None,
    additional_user_inputs: Collection[str] = (),
    question_contracts: Mapping[str, _PlanningQuestionContract] | None = None,
    allowed_criterion_ids: Collection[str] = (),
    require_current_decision_provenance: bool = True,
    allow_legacy_product_decision_links: bool = False,
    allow_legacy_workflow_exemption: bool = False,
    enforce_specialized_review_authority: bool = False,
    enforce_test_suite_writer_ownership: bool = False,
) -> None:
    """Enforce the current decision and requirement-to-evidence contract."""

    allowed_criterion_ids = tuple(allowed_criterion_ids)
    if enforce_test_suite_writer_ownership:
        validate_test_suite_writer_ownership(
            body.acceptance_criteria, body.tasks, body.agents
        )

    if len(body.requirement_ids) != len(body.requirements):
        raise _planning_context_invariant(
            "planning_requirement_id_cardinality",
            (
                "legacy proposal requirement fields do not contain one stable ID "
                "for every description; replace the complete requirements relation "
                "with atomic id/description objects"
            ),
            paths=("/proposal/requirements",),
        )
    if not body.non_goals:
        raise _planning_context_invariant(
            "planning_non_goal_required",
            "current proposals must state at least one non-goal",
            paths=("/proposal/non_goals",),
        )
    if not body.decisions:
        raise _planning_context_invariant(
            "planning_decision_provenance_required",
            "current proposals must record decision provenance",
            paths=("/proposal/decisions",),
        )

    decisions = {decision.id: decision for decision in body.decisions}
    if len(decisions) != len(body.decisions):
        decision_ids = tuple(decision.id for decision in body.decisions)
        duplicates = tuple(
            sorted(
                {
                    decision_id
                    for decision_id in decision_ids
                    if decision_ids.count(decision_id) > 1
                }
            )
        )
        raise _planning_context_invariant(
            "planning_decision_id_unique",
            "proposal decision IDs must be unique",
            paths=("/proposal/decisions",),
            subjects=_planning_subjects(
                *((ResponseIssueSubjectKind.DECISION, item) for item in duplicates)
            ),
        )
    if any(
        decision.authority is PlanningDecisionAuthority.CONTROLLER_POLICY
        for decision in body.decisions
    ):
        invalid_decisions = tuple(
            (index, decision)
            for index, decision in enumerate(body.decisions)
            if decision.authority is PlanningDecisionAuthority.CONTROLLER_POLICY
        )
        raise _planning_context_invariant(
            "planning_controller_authority_claim",
            "Planner output cannot claim controller-policy decision authority",
            paths=tuple(
                f"/proposal/decisions/{index}/category"
                for index, _decision in invalid_decisions
            ),
            subjects=_planning_subjects(
                *(
                    (ResponseIssueSubjectKind.DECISION, decision.id)
                    for _index, decision in invalid_decisions
                )
            ),
            authority=ResponseIssueAuthority.CONTROLLER,
        )

    normalized_inputs = tuple(
        _normalized_evidence_text(value)
        for value in (source_request, *additional_user_inputs)
        if value is not None
    )
    _validate_decision_provenance(
        body,
        normalized_inputs=normalized_inputs,
        require_current_provenance=require_current_decision_provenance,
    )

    independent_invariants: list[_PlanningInvariant] = []
    try:
        _validate_product_definition(
            body,
            decisions=decisions,
            user_inputs=tuple(
                value
                for value in (source_request, *additional_user_inputs)
                if value is not None
            ),
            question_contracts=question_contracts,
            allowed_criterion_ids=allowed_criterion_ids,
            allow_legacy_decision_links=allow_legacy_product_decision_links,
            allow_legacy_workflow_exemption=allow_legacy_workflow_exemption,
        )
    except _PlanningContextInvariantError as error:
        if (
            error.authority is not ResponseIssueAuthority.MODEL
            or error.failure_class is not ResponseFailureClass.SEMANTIC_CONTEXT
        ):
            raise
        independent_invariants.append(error.invariant)
    except _PlanningContextInvariantsError as error:
        if any(
            invariant.authority is not ResponseIssueAuthority.MODEL
            or invariant.failure_class is not ResponseFailureClass.SEMANTIC_CONTEXT
            for invariant in error.invariants
        ):
            raise
        independent_invariants.extend(error.invariants)

    required_recommendations = {
        PlanningDecisionCategory.ACCEPTANCE_SCOPE,
        PlanningDecisionCategory.DELIVERY,
        PlanningDecisionCategory.TEAM,
        PlanningDecisionCategory.MODEL_ROUTE,
    }
    recorded_recommendations = {
        decision.category
        for decision in body.decisions
        if decision.authority is PlanningDecisionAuthority.PLANNER_PROPOSAL
    }
    missing_recommendations = required_recommendations - recorded_recommendations
    if missing_recommendations:
        message = "proposal omits Planner recommendation provenance for: " + ", ".join(
            sorted(item.value for item in missing_recommendations)
        )
        independent_invariants.append(
            _PlanningInvariant(
                invariant_id="planning_recommendation_provenance",
                message=message,
                paths=("/proposal/decisions",),
                subjects=_planning_subjects(
                    *(
                        (ResponseIssueSubjectKind.DECISION, item.value)
                        for item in missing_recommendations
                    )
                ),
            )
        )

    if len(body.assumption_decision_ids) != len(body.assumptions):
        raise _planning_context_invariant(
            "planning_assumption_decision_cardinality",
            "every assumption must identify its autonomous decision record",
            paths=("/proposal/assumptions",),
        )
    for decision_id in body.assumption_decision_ids:
        decision = decisions.get(decision_id)
        if decision is None:
            raise _planning_context_invariant(
                "planning_assumption_decision_reference",
                f"assumption references an unknown decision: {decision_id}",
                paths=("/proposal/assumptions",),
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.DECISION, decision_id)
                ),
            )
        if decision.authority is not PlanningDecisionAuthority.AGENT_AUTONOMY:
            raise _planning_context_invariant(
                "planning_assumption_decision_authority",
                f"assumption {decision_id} is not an autonomous implementation choice",
                paths=("/proposal/assumptions",),
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.DECISION, decision_id)
                ),
            )

    requirement_ids = set(body.requirement_ids)
    covered_requirements: set[str] = set()
    agents = {agent.id: agent for agent in body.agents}
    tasks_by_criterion: dict[str, list[ProposedTask]] = {
        criterion.id: [] for criterion in body.acceptance_criteria
    }
    for task in body.tasks:
        for criterion_id in task.acceptance_criteria:
            if criterion_id in tasks_by_criterion:
                tasks_by_criterion[criterion_id].append(task)

    dependencies = {agent.id: agent.dependencies for agent in body.agents}

    def transitively_depends(agent_id: str, target: str) -> bool:
        pending = list(dependencies[agent_id])
        seen: set[str] = set()
        while pending:
            current = pending.pop()
            if current == target:
                return True
            if current not in seen:
                seen.add(current)
                pending.extend(dependencies[current])
        return False

    agent_indexes = {agent.id: index for index, agent in enumerate(body.agents)}

    def validate_criterion(criterion_index: int, criterion: ProposedCriterion) -> None:
        # Keep prerequisite order within a criterion, but do not hide errors in
        # independent siblings behind another model round trip.
        unknown_requirements = set(criterion.requirement_ids) - requirement_ids
        if unknown_requirements:
            message = (
                f"criterion {criterion.id} references unknown requirements: "
                + ", ".join(sorted(unknown_requirements))
            )
            raise _planning_context_invariant(
                "planning_criterion_requirement_reference",
                message,
                paths=(
                    f"/proposal/acceptance_criteria/{criterion_index}/requirement_ids",
                ),
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.CRITERION, criterion.id),
                    *(
                        (ResponseIssueSubjectKind.REQUIREMENT, item)
                        for item in unknown_requirements
                    ),
                ),
            )
        if not criterion.requirement_ids:
            raise _planning_context_invariant(
                "planning_criterion_requirement_required",
                f"criterion {criterion.id} must reference at least one requirement",
                paths=(
                    f"/proposal/acceptance_criteria/{criterion_index}/requirement_ids",
                ),
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.CRITERION, criterion.id)
                ),
            )
        covered_requirements.update(criterion.requirement_ids)
        writers = {
            task.owner_agent_id
            for task in tasks_by_criterion[criterion.id]
            if agents[task.owner_agent_id].capability
            in {AgentCapability.IMPLEMENTATION, AgentCapability.INTEGRATION}
        }
        if not writers:
            raise _planning_context_invariant(
                "planning_criterion_writer_required",
                f"criterion {criterion.id} has no responsible writer task",
                paths=("/proposal/tasks",),
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.CRITERION, criterion.id)
                ),
            )
        if not criterion.verification_agent_ids:
            raise _planning_context_invariant(
                "planning_criterion_verifier_required",
                f"criterion {criterion.id} must name an independent verifier",
                paths=(
                    f"/proposal/acceptance_criteria/{criterion_index}/verification_agent_ids",
                ),
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.CRITERION, criterion.id)
                ),
            )
        for verifier_id in criterion.verification_agent_ids:
            verifier = agents.get(verifier_id)
            if verifier is None:
                message = (
                    f"criterion {criterion.id} references unknown verifier "
                    f"{verifier_id}"
                )
                raise _planning_context_invariant(
                    "planning_criterion_verifier_reference",
                    message,
                    paths=(
                        f"/proposal/acceptance_criteria/{criterion_index}/verification_agent_ids",
                    ),
                    subjects=_planning_subjects(
                        (ResponseIssueSubjectKind.AGENT, verifier_id),
                        (ResponseIssueSubjectKind.CRITERION, criterion.id),
                    ),
                )
            if verifier.capability not in {
                AgentCapability.TESTING,
                AgentCapability.REVIEW,
            }:
                message = (
                    f"criterion {criterion.id} verifier {verifier_id} is not "
                    "read-only quality"
                )
                raise _planning_context_invariant(
                    "planning_criterion_verifier_capability",
                    message,
                    paths=(
                        f"/proposal/acceptance_criteria/{criterion_index}/verification_agent_ids",
                    ),
                    subjects=_planning_subjects(
                        (ResponseIssueSubjectKind.AGENT, verifier_id),
                        (ResponseIssueSubjectKind.CRITERION, criterion.id),
                    ),
                )
            missing_writers = tuple(
                sorted(
                    writer
                    for writer in writers
                    if not transitively_depends(verifier_id, writer)
                )
            )
            if missing_writers:
                message = (
                    f"criterion {criterion.id} verifier {verifier_id} is not "
                    "downstream of every responsible writer"
                )
                raise _planning_context_invariant(
                    "planning_criterion_verifier_dependency",
                    message,
                    paths=(
                        f"/proposal/agents/{agent_indexes[verifier_id]}/dependencies",
                    ),
                    subjects=_planning_subjects(
                        (ResponseIssueSubjectKind.AGENT, verifier_id),
                        (ResponseIssueSubjectKind.CRITERION, criterion.id),
                        *(
                            (ResponseIssueSubjectKind.AGENT, item)
                            for item in missing_writers
                        ),
                    ),
                )
        if _requires_full_review_boundaries(criterion.description) and set(
            criterion.review_boundaries
        ) != set(_ALL_REVIEW_BOUNDARIES):
            raise _planning_context_invariant(
                "planning_criterion_review_boundaries",
                (
                    f"criterion {criterion.id} contains an unqualified trust-"
                    "boundary prohibition or safety guarantee and must "
                    "require top-level, "
                    "nested, alias-or-indirection, and failure-path Review "
                    "boundaries"
                ),
                paths=(
                    f"/proposal/acceptance_criteria/{criterion_index}/review_boundaries",
                ),
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.CRITERION, criterion.id)
                ),
            )

    criterion_invariants = []
    for criterion_index, criterion in enumerate(body.acceptance_criteria):
        try:
            validate_criterion(criterion_index, criterion)
        except _PlanningContextInvariantError as error:
            criterion_invariants.append(error.invariant)
    independent_invariants.extend(criterion_invariants)

    if enforce_specialized_review_authority:
        review_scope_by_agent, review_scope_invariants = (
            _resolve_review_scope_assignments(
                criteria=body.acceptance_criteria,
                definition=body.product_definition,
                agents=body.agents,
                profile_criterion_ids=allowed_criterion_ids,
            )
        )
        independent_invariants.extend(review_scope_invariants)
        if not review_scope_invariants:
            independent_invariants.extend(
                _review_task_scope_invariants(
                    tasks=body.tasks,
                    review_scope_by_agent=review_scope_by_agent,
                )
            )

    if (
        source_request is not None
        and _requires_full_review_boundaries(source_request)
        and not any(
            set(criterion.review_boundaries) == set(_ALL_REVIEW_BOUNDARIES)
            for criterion in body.acceptance_criteria
        )
    ):
        independent_invariants.append(
            _PlanningInvariant(
                invariant_id="planning_request_review_boundaries",
                message=(
                    "the user request contains an unqualified trust-boundary "
                    "prohibition or safety guarantee, but no proposed acceptance "
                    "criterion preserves all "
                    "four Review boundaries"
                ),
                paths=("/proposal/acceptance_criteria",),
            )
        )

    missing_requirement_coverage = requirement_ids - covered_requirements
    if missing_requirement_coverage:
        message = "requirements lack observable acceptance coverage: " + ", ".join(
            sorted(missing_requirement_coverage)
        )
        independent_invariants.append(
            _PlanningInvariant(
                invariant_id="planning_requirement_acceptance_coverage",
                message=message,
                paths=("/proposal/acceptance_criteria",),
                subjects=_planning_subjects(
                    *(
                        (ResponseIssueSubjectKind.REQUIREMENT, item)
                        for item in missing_requirement_coverage
                    )
                ),
            )
        )

    if independent_invariants:
        raise _PlanningContextInvariantsError(tuple(independent_invariants))

    if question_contracts is None:
        return
    linked = {
        decision.resolved_question_id: decision
        for decision in body.decisions
        if decision.resolved_question_id is not None
    }
    if len(linked) != sum(
        decision.resolved_question_id is not None for decision in body.decisions
    ):
        duplicate_questions = tuple(
            sorted(
                {
                    decision.resolved_question_id
                    for decision in body.decisions
                    if decision.resolved_question_id is not None
                    and sum(
                        item.resolved_question_id == decision.resolved_question_id
                        for item in body.decisions
                    )
                    > 1
                }
            )
        )
        raise _planning_context_invariant(
            "planning_question_decision_unique",
            "a Planning question can resolve only one decision record",
            paths=("/proposal/decisions",),
            subjects=_planning_subjects(
                *(
                    (ResponseIssueSubjectKind.QUESTION, item)
                    for item in duplicate_questions
                )
            ),
        )
    if set(linked) != set(question_contracts):
        missing = set(question_contracts) - set(linked)
        invented = set(linked) - set(question_contracts)
        invariants: list[_PlanningInvariant] = []
        if missing:
            invariants.append(
                _PlanningInvariant(
                    invariant_id="planning_question_decision_completeness",
                    message=(
                        "proposal question-decision provenance is incomplete: missing "
                        + ", ".join(sorted(missing))
                    ),
                    paths=("/proposal/decisions",),
                    subjects=_planning_subjects(
                        *((ResponseIssueSubjectKind.QUESTION, item) for item in missing)
                    ),
                )
            )
        decision_ids = tuple(item.id for item in body.decisions)
        for question_id in sorted(invented):
            decision = linked[question_id]
            decision_index = decision_ids.index(decision.id)
            invariants.append(
                _PlanningInvariant(
                    invariant_id="planning_question_decision_completeness",
                    message=(
                        "proposal question-decision provenance is incomplete: "
                        f"unknown {question_id} for user-owned decision {decision.id}"
                    ),
                    paths=(f"/proposal/decisions/{decision_index}/provenance",),
                    subjects=_planning_subjects(
                        (ResponseIssueSubjectKind.DECISION, decision.id),
                        (ResponseIssueSubjectKind.QUESTION, question_id),
                    ),
                    failure_class=ResponseFailureClass.MISSING_USER_DECISION,
                    authority=ResponseIssueAuthority.USER,
                )
            )
        raise _PlanningContextInvariantsError(tuple(invariants))
    for question_id, contract in question_contracts.items():
        decision = linked[question_id]
        if (
            decision.category is not contract.category
            or decision.authority is not contract.owner
        ):
            decision_index = tuple(item.id for item in body.decisions).index(
                decision.id
            )
            raise _planning_context_invariant(
                "planning_question_decision_contract",
                f"decision for question {question_id} changed its category",
                paths=(f"/proposal/decisions/{decision_index}/category",),
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.DECISION, decision.id),
                    (ResponseIssueSubjectKind.QUESTION, question_id),
                ),
            )
        if (
            contract.required_decision_id is not None
            and decision.id != contract.required_decision_id
        ):
            decision_index = tuple(item.id for item in body.decisions).index(
                decision.id
            )
            raise _planning_context_invariant(
                "planning_question_decision_identity",
                (
                    f"decision for question {question_id} must preserve Controller-"
                    f"bound ID {contract.required_decision_id}"
                ),
                paths=(f"/proposal/decisions/{decision_index}/id",),
                subjects=_planning_subjects(
                    (ResponseIssueSubjectKind.DECISION, decision.id),
                    (ResponseIssueSubjectKind.QUESTION, question_id),
                ),
            )


class PlanningModelResponse(BaseModel):
    """Strict either-question-or-proposal response from bootstrap Planning."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: PlanningResponseKind
    question: PlanningQuestion | None = None
    proposal: PlanningProposalBody | None = None

    @model_validator(mode="after")
    def require_exact_payload(self) -> Self:
        if self.kind is PlanningResponseKind.QUESTION:
            if self.question is None or self.proposal is not None:
                raise ValueError("question responses require only question")
        elif self.proposal is None or self.question is not None:
            raise ValueError("proposal responses require only proposal")
        if self.proposal is not None:
            validate_writer_task_scope_forecasts(
                self.proposal.tasks, self.proposal.agents
            )
        return self


def _planning_response_schema() -> dict[str, object]:
    """Require every field in the current live Planning contract."""

    schema = PlanningModelResponse.model_json_schema()
    definitions = schema.get("$defs")
    if not isinstance(definitions, dict):
        raise PlanningError("Planning response schema has no definitions")
    required_by_definition = {
        "PlanningQuestion": (
            "decision_category",
            "missing_evidence",
            "material_consequences",
            "product_definition_dimensions",
        ),
        "PlanningOption": ("product_definition_values",),
        "ProposedCriterion": (
            "requirement_ids",
            "verification_agent_ids",
            "review_boundaries",
        ),
        "PlanningDecisionRecord": ("provenance",),
        "PlanningProposalBody": (
            "product_definition",
            "non_goals",
            "decisions",
        ),
    }
    for definition_name, field_names in required_by_definition.items():
        definition = definitions.get(definition_name)
        if not isinstance(definition, dict):
            raise PlanningError(
                f"Planning response schema has no {definition_name} definition"
            )
        properties = definition.get("properties")
        required = definition.setdefault("required", [])
        if not isinstance(properties, dict) or not isinstance(required, list):
            raise PlanningError(
                f"Planning response schema has invalid {definition_name} fields"
            )
        for field_name in field_names:
            field_schema = properties.get(field_name)
            if not isinstance(field_schema, dict):
                raise PlanningError(
                    f"Planning response schema has no {definition_name}.{field_name}"
                )
            field_schema.pop("default", None)
            if field_name not in required:
                required.append(field_name)
    question_properties = definitions["PlanningQuestion"]["properties"]
    dimension_schema = question_properties["product_definition_dimensions"]
    dimension_schema["maxItems"] = len(ProductDefinitionDimension)
    option_properties = definitions["PlanningOption"]["properties"]
    option_values_schema = option_properties["product_definition_values"]
    option_values_schema["maxItems"] = len(ProductDefinitionDimension)
    for field_name in ("decision_category",):
        field_schema = question_properties[field_name]
        options = field_schema.get("anyOf")
        if not isinstance(options, list):
            raise PlanningError(
                f"Planning response schema has no nullable {field_name} union"
            )
        non_null = [option for option in options if option.get("type") != "null"]
        if len(non_null) != 1:
            raise PlanningError(
                f"Planning response schema has an invalid {field_name} union"
            )
        question_properties[field_name] = non_null[0]
    question_required = definitions["PlanningQuestion"]["required"]
    question_properties.pop("decision_owner", None)
    while "decision_owner" in question_required:
        question_required.remove("decision_owner")
    decision_definition = definitions["PlanningDecisionRecord"]
    decision_properties = decision_definition["properties"]
    provenance_schema = decision_properties["provenance"]
    provenance_options = provenance_schema.get("anyOf")
    if not isinstance(provenance_options, list):
        raise PlanningError(
            "Planning response schema has no nullable decision provenance union"
        )
    if (
        len([option for option in provenance_options if option.get("type") != "null"])
        != 1
    ):
        raise PlanningError("Planning response schema has invalid decision provenance")
    common_properties = {
        field: json.loads(json.dumps(decision_properties[field]))
        for field in ("id", "summary", "rationale")
    }

    def decision_branch(
        *,
        categories: tuple[PlanningDecisionCategory, ...],
        provenance_kind: PlanningDecisionProvenanceKind,
        source_schema: dict[str, object],
    ) -> dict[str, object]:
        return {
            "additionalProperties": False,
            "properties": {
                **json.loads(json.dumps(common_properties)),
                "category": {
                    "enum": [item.value for item in categories],
                    "type": "string",
                },
                "provenance": {
                    "additionalProperties": False,
                    "properties": {
                        "kind": {
                            "const": provenance_kind.value,
                            "type": "string",
                        },
                        "source": source_schema,
                    },
                    "required": ["kind", "source"],
                    "type": "object",
                },
            },
            "required": ["id", "category", "provenance", "summary", "rationale"],
            "type": "object",
        }

    user_categories = tuple(
        category
        for category, authority in _DECISION_AUTHORITY.items()
        if authority is PlanningDecisionAuthority.USER
    )
    planner_categories = tuple(
        category
        for category, authority in _DECISION_AUTHORITY.items()
        if authority is PlanningDecisionAuthority.PLANNER_PROPOSAL
    )
    agent_categories = tuple(
        category
        for category, authority in _DECISION_AUTHORITY.items()
        if authority is PlanningDecisionAuthority.AGENT_AUTONOMY
    )
    definitions["PlanningDecisionRecord"] = {
        "description": (
            "One decision whose category and typed provenance form an authorized "
            "atomic combination."
        ),
        "oneOf": [
            decision_branch(
                categories=user_categories,
                provenance_kind=PlanningDecisionProvenanceKind.EXPLICIT_INPUT,
                source_schema={"minLength": 1, "maxLength": 2000, "type": "string"},
            ),
            decision_branch(
                categories=user_categories,
                provenance_kind=PlanningDecisionProvenanceKind.RESOLVED_QUESTION,
                source_schema={
                    "maxLength": 2000,
                    "minLength": 1,
                    "pattern": "^[a-z][a-z0-9_]*$",
                    "type": "string",
                },
            ),
            decision_branch(
                categories=planner_categories,
                provenance_kind=PlanningDecisionProvenanceKind.PLANNER_RECOMMENDATION,
                source_schema={"const": "planner", "type": "string"},
            ),
            decision_branch(
                categories=agent_categories,
                provenance_kind=PlanningDecisionProvenanceKind.AGENT_AUTONOMY,
                source_schema={"const": "agent", "type": "string"},
            ),
        ],
        "title": "PlanningDecisionRecord",
    }
    proposal_properties = definitions["PlanningProposalBody"]["properties"]
    requirement_definition = ProposedRequirement.model_json_schema()
    nested_definitions = requirement_definition.pop("$defs", None)
    if nested_definitions:
        raise PlanningError("requirement response schema unexpectedly has definitions")
    definitions["ProposedRequirement"] = requirement_definition
    proposal_properties["requirements"] = {
        "description": (
            "Atomic requirement records. The controller compiles their IDs and "
            "descriptions into the backward-compatible internal representation."
        ),
        "items": {"$ref": "#/$defs/ProposedRequirement"},
        "minItems": 1,
        "title": "Requirements",
        "type": "array",
    }
    proposal_properties.pop("requirement_ids", None)
    proposal_required = definitions["PlanningProposalBody"]["required"]
    while "requirement_ids" in proposal_required:
        proposal_required.remove("requirement_ids")
    assumption_definition = ProposedAssumption.model_json_schema()
    nested_definitions = assumption_definition.pop("$defs", None)
    if nested_definitions:
        raise PlanningError("assumption response schema unexpectedly has definitions")
    definitions["ProposedAssumption"] = assumption_definition
    proposal_properties["assumptions"] = {
        "description": (
            "Atomic assumption records. The controller compiles each statement "
            "and its autonomy decision reference into the backward-compatible "
            "internal representation."
        ),
        "items": {"$ref": "#/$defs/ProposedAssumption"},
        "title": "Assumptions",
        "type": "array",
    }
    proposal_properties.pop("assumption_decision_ids", None)
    while "assumption_decision_ids" in proposal_required:
        proposal_required.remove("assumption_decision_ids")
    product_definition_schema = proposal_properties["product_definition"]
    product_options = product_definition_schema.get("anyOf")
    if not isinstance(product_options, list):
        raise PlanningError(
            "Planning response schema has no nullable product_definition union"
        )
    product_non_null = [
        option for option in product_options if option.get("type") != "null"
    ]
    if len(product_non_null) != 1:
        raise PlanningError(
            "Planning response schema has an invalid product_definition union"
        )
    proposal_properties["product_definition"] = product_non_null[0]
    workflow_schema = deepcopy(definitions["ProductDefinitionStatement"])
    workflow_schema["title"] = "PrimaryWorkflowStatement"
    workflow_schema["description"] = (
        "The product's core user workflow is always material, even for a "
        "one-time prototype. Reuse explicit input without unnecessary questions; "
        "ask only when the workflow is missing. Link it to its requirements."
    )
    workflow_properties = workflow_schema["properties"]
    workflow_properties["disposition"] = {
        "type": "string",
        "enum": [
            ProductDefinitionDisposition.EXPLICIT_INPUT.value,
            ProductDefinitionDisposition.RESOLVED_QUESTION.value,
        ],
    }
    workflow_properties["requirement_ids"].pop("default", None)
    workflow_properties["requirement_ids"]["minItems"] = 1
    workflow_schema["required"].append("requirement_ids")
    definitions["PrimaryWorkflowStatement"] = workflow_schema
    definitions["ProductDefinition"]["properties"]["primary_workflow"] = {
        "$ref": "#/$defs/PrimaryWorkflowStatement"
    }
    return schema


def _planning_regeneration_transport_schema(
    response_schema: dict[str, object],
) -> dict[str, object]:
    """Expose only JSON container and primitive types during proposal regeneration.

    The semantic schema remains the Controller's authority. This projection lets
    the model-facing tool reject scalar placeholders for proposal records without
    making upstream tool validation decide required fields, IDs, or policy.
    """

    def project(node: dict[str, object]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key in ("type", "$ref"):
            if key in node:
                result[key] = node[key]
        for key in ("properties", "$defs"):
            values = node.get(key)
            if isinstance(values, dict):
                result[key] = {
                    name: project(value)
                    for name, value in values.items()
                    if isinstance(name, str) and isinstance(value, dict)
                }
        items = node.get("items")
        if isinstance(items, dict):
            result["items"] = project(items)
        for key in ("anyOf", "oneOf", "allOf"):
            branches = node.get(key)
            if isinstance(branches, list):
                # Stripping discriminator constraints can make former oneOf
                # branches overlap; anyOf still preserves their type shapes.
                projected_key = "anyOf" if key == "oneOf" else key
                result[projected_key] = [
                    project(branch) for branch in branches if isinstance(branch, dict)
                ]
        return result

    projected = project(response_schema)
    if projected.get("type") != "object":
        raise PlanningError("Planning regeneration transport schema is not an object")
    return projected


def _validate_current_planning_response_wire(
    payload: dict[str, object],
    *,
    response_schema: dict[str, object],
) -> None:
    """Enforce current wire keys without breaking persisted legacy records."""

    definitions = response_schema.get("$defs")
    if not isinstance(definitions, dict):
        raise PlanningError("Planning response schema has no definitions")
    if payload.get("kind") == PlanningResponseKind.PROPOSAL.value:
        proposal = payload.get("proposal")
        agents = None if not isinstance(proposal, dict) else proposal.get("agents")
        missing = (
            ()
            if not isinstance(agents, list)
            else tuple(
                index
                for index, agent in enumerate(agents)
                if isinstance(agent, dict) and "specialization" not in agent
            )
        )
        if missing:
            raise _planning_model_invariant(
                "planning_current_specialization_wire_contract",
                "current Planning proposal Agents require specialization IDs",
                paths=tuple(
                    f"/proposal/agents/{index}/specialization" for index in missing
                ),
                subjects=_planning_subjects(
                    *(
                        (ResponseIssueSubjectKind.AGENT, str(agents[index].get("id")))
                        for index in missing
                        if isinstance(agents[index].get("id"), str)
                    )
                ),
            )
        return
    if payload.get("kind") != PlanningResponseKind.QUESTION.value:
        return
    question = payload.get("question")
    if not isinstance(question, dict):
        return
    definition = definitions.get("PlanningQuestion")
    if not isinstance(definition, dict):
        raise PlanningError("Planning response schema has no question definition")
    properties = definition.get("properties")
    required = definition.get("required")
    if not isinstance(properties, dict) or not isinstance(required, list):
        raise PlanningError("Planning response schema has invalid question fields")
    missing = sorted(set(required) - set(question))
    # decision_owner is compiled by the Controller after transport capture and is
    # therefore valid in the normalized payload even though models cannot submit it.
    unknown = sorted(set(question) - set(properties) - {"decision_owner"})
    options = question.get("options")
    missing_option_fields = (
        []
        if not isinstance(options, list)
        else [
            f"options[{index}].product_definition_values"
            for index, option in enumerate(options)
            if isinstance(option, dict) and "product_definition_values" not in option
        ]
    )
    if not missing and not unknown and not missing_option_fields:
        return
    details: list[str] = []
    if missing:
        details.append("missing current fields: " + ", ".join(missing))
    if unknown:
        details.append("unknown current fields: " + ", ".join(unknown))
    if missing_option_fields:
        details.append("missing current fields: " + ", ".join(missing_option_fields))
    question_id = question.get("id")
    subjects = (
        ()
        if not isinstance(question_id, str) or not question_id
        else _planning_subjects((ResponseIssueSubjectKind.QUESTION, question_id))
    )
    raise _planning_model_invariant(
        "planning_current_question_wire_contract",
        "Planning question violates its current wire contract ("
        + "; ".join(details)
        + ")",
        paths=("/question",),
        subjects=subjects,
    )


def _planning_proposal_body_for_model(
    body: PlanningProposalBody,
) -> dict[str, object]:
    """Project canonical persisted fields into the current model-facing contract."""

    payload = body.model_dump(mode="json")
    if len(body.requirements) == len(body.requirement_ids):
        payload["requirements"] = [
            {"id": requirement_id, "description": description}
            for requirement_id, description in zip(
                body.requirement_ids,
                body.requirements,
                strict=True,
            )
        ]
        payload.pop("requirement_ids", None)
    if len(body.assumptions) == len(body.assumption_decision_ids):
        payload["assumptions"] = [
            {"statement": statement, "decision_id": decision_id}
            for statement, decision_id in zip(
                body.assumptions,
                body.assumption_decision_ids,
                strict=True,
            )
        ]
        payload.pop("assumption_decision_ids", None)
    return payload


def _planning_question_response_schema(
    recovery: _PlanningClarificationRecovery,
) -> dict[str, object]:
    """Constrain recovery to one atomic Controller-identified user decision."""

    schema = _planning_response_schema()
    properties = schema.get("properties")
    definitions = schema.get("$defs")
    required = schema.get("required")
    if (
        not isinstance(properties, dict)
        or not isinstance(definitions, dict)
        or not isinstance(required, list)
    ):
        raise PlanningError("Planning response schema has an invalid root")
    question_schema = properties.get("question")
    question_options = (
        None if not isinstance(question_schema, dict) else question_schema.get("anyOf")
    )
    if not isinstance(question_options, list):
        raise PlanningError("Planning response schema has no nullable question union")
    question_non_null = [
        option for option in question_options if option.get("type") != "null"
    ]
    if len(question_non_null) != 1:
        raise PlanningError("Planning response schema has an invalid question union")
    properties["kind"] = {
        "const": PlanningResponseKind.QUESTION.value,
        "type": "string",
    }
    properties["question"] = question_non_null[0]
    properties.pop("proposal", None)
    required[:] = ["kind", "question"]

    definition = definitions.get("PlanningQuestion")
    question_properties = (
        None if not isinstance(definition, dict) else definition.get("properties")
    )
    if not isinstance(question_properties, dict):
        raise PlanningError("Planning response schema has no question definition")
    question_properties["decision_category"] = {
        "const": recovery.decision_category.value,
        "type": "string",
    }
    if recovery.question_id is not None:
        question_properties["id"] = {
            "const": recovery.question_id,
            "type": "string",
        }
    decision_may_bind_product_dimension = (
        recovery.dimension is None
        and recovery.decision_id is not None
        and recovery.decision_category is PlanningDecisionCategory.PRODUCT_REQUIREMENT
    )
    if decision_may_bind_product_dimension:
        question_properties["product_definition_dimensions"] = {
            "items": {
                "enum": [item.value for item in ProductDefinitionDimension],
                "type": "string",
            },
            "maxItems": 1,
            "type": "array",
            "uniqueItems": True,
        }
    elif recovery.dimension is None:
        question_properties["product_definition_dimensions"] = {
            "maxItems": 0,
            "type": "array",
        }
    else:
        question_properties["product_definition_dimensions"] = {
            "items": {"const": recovery.dimension.value, "type": "string"},
            "maxItems": 1,
            "minItems": 1,
            "type": "array",
        }
    option_definition = definitions.get("PlanningOption")
    option_properties = (
        None
        if not isinstance(option_definition, dict)
        else option_definition.get("properties")
    )
    option_value_definition = definitions.get("PlanningOptionValue")
    option_value_properties = (
        None
        if not isinstance(option_value_definition, dict)
        else option_value_definition.get("properties")
    )
    if not isinstance(option_properties, dict) or not isinstance(
        option_value_properties, dict
    ):
        raise PlanningError("Planning response schema has no option value definition")
    option_values = option_properties["product_definition_values"]
    if decision_may_bind_product_dimension:
        option_values.pop("minItems", None)
        option_values["maxItems"] = 1
    elif recovery.dimension is None:
        option_values.pop("minItems", None)
        option_values["maxItems"] = 0
    else:
        option_values.update({"maxItems": 1, "minItems": 1})
        option_value_properties["dimension"] = {
            "const": recovery.dimension.value,
            "type": "string",
        }
    return schema


def _planning_response_schema_for_correction(
    plan: SemanticCorrectionPlan,
    *,
    base_schema: dict[str, object] | None = None,
    profile_criterion_ids: Collection[str] = (),
) -> dict[str, object]:
    """Bind stable correction references when their identity owners are immutable."""

    schema = deepcopy(
        _planning_response_schema() if base_schema is None else base_schema
    )
    if "/question" in plan.evidence.target_paths:
        question_schema = schema["properties"]["question"]
        question_options = question_schema.get("anyOf")
        if isinstance(question_options, list):
            question_non_null = [
                option for option in question_options if option.get("type") != "null"
            ]
            if len(question_non_null) != 1:
                raise PlanningError(
                    "Planning response schema has an invalid question union"
                )
            schema["properties"]["question"] = question_non_null[0]
    if "/proposal" in plan.evidence.target_paths:
        proposal_schema = schema["properties"]["proposal"]
        proposal_options = proposal_schema.get("anyOf")
        if isinstance(proposal_options, list):
            proposal_non_null = [
                option for option in proposal_options if option.get("type") != "null"
            ]
            if len(proposal_non_null) != 1:
                raise PlanningError(
                    "Planning response schema has an invalid proposal union"
                )
            schema["properties"]["proposal"] = proposal_non_null[0]
    proposal = plan.base_payload.get("proposal")
    if not isinstance(proposal, dict):
        return schema

    target_paths = plan.evidence.target_paths

    def identity_owner_is_mutable(collection_path: str) -> bool:
        prefix = f"{collection_path}/"
        for target_path in target_paths:
            if target_path == "/" or target_path == collection_path:
                return True
            if collection_path.startswith(f"{target_path.rstrip('/')}/"):
                return True
            if not target_path.startswith(prefix):
                continue
            suffix = target_path[len(prefix) :].split("/")
            if len(suffix) > 1 and suffix[1] == "id":
                return True
        return False

    def record_ids(collection_name: str) -> list[str]:
        values = proposal.get(collection_name)
        if not isinstance(values, list):
            return []
        return list(
            dict.fromkeys(
                identifier
                for value in values
                if isinstance(value, dict)
                and isinstance((identifier := value.get("id")), str)
            )
        )

    requirement_ids = proposal.get("requirement_ids")
    stable_requirement_ids = (
        list(
            dict.fromkeys(value for value in requirement_ids if isinstance(value, str))
        )
        if isinstance(requirement_ids, list)
        else record_ids("requirements")
    )
    proposal_criterion_ids = record_ids("acceptance_criteria")
    stable_criterion_ids = list(
        dict.fromkeys((*proposal_criterion_ids, *profile_criterion_ids))
    )
    stable_decision_ids = record_ids("decisions")
    stable_agent_ids = record_ids("agents")
    stable_task_ids = record_ids("tasks")
    autonomous_ids = [
        decision["id"]
        for decision in proposal.get("decisions", [])
        if isinstance(decision, dict)
        and isinstance(decision.get("id"), str)
        and decision.get("authority") == PlanningDecisionAuthority.AGENT_AUTONOMY.value
    ]

    definitions = schema.get("$defs")
    if not isinstance(definitions, dict):
        raise PlanningError("Planning response schema has no definitions")

    def definition_properties(definition_name: str) -> dict[str, object]:
        definition = definitions.get(definition_name)
        properties = (
            definition.get("properties") if isinstance(definition, dict) else None
        )
        if not isinstance(properties, dict):
            raise PlanningError(
                f"Planning response schema has no {definition_name} fields"
            )
        return properties

    def bind_array_items(
        definition_name: str,
        field_name: str,
        allowed_ids: list[str],
    ) -> None:
        field_schema = definition_properties(definition_name).get(field_name)
        items = field_schema.get("items") if isinstance(field_schema, dict) else None
        if not isinstance(items, dict):
            raise PlanningError(
                "Planning response schema has no "
                f"{definition_name}.{field_name} item contract"
            )
        items["enum"] = allowed_ids

    def bind_scalar(
        definition_name: str,
        field_name: str,
        allowed_ids: list[str],
    ) -> None:
        field_schema = definition_properties(definition_name).get(field_name)
        if not isinstance(field_schema, dict):
            raise PlanningError(
                f"Planning response schema has no {definition_name}.{field_name}"
            )
        field_schema["enum"] = allowed_ids

    def pin_record_identity(
        item: dict[str, object],
        identifier: str,
    ) -> dict[str, object]:
        """Bind one record slot to its stable ID without dropping its contract.

        Record identity has exactly one owner. Scope projections that rebuild a
        collection's ``prefixItems`` re-apply this binding instead of replacing
        it, so a later writer cannot silently release an untargeted record.
        """

        properties = item.get("properties")
        if not isinstance(properties, dict):
            properties = {}
            item["properties"] = properties
        properties["id"] = {"const": identifier, "type": "string"}
        required = item.get("required")
        if isinstance(required, list):
            if "id" not in required:
                required.append("id")
        else:
            item["required"] = ["id"]
        item.setdefault("type", "object")
        return item

    def pin_collection_identities(
        items: list[dict[str, object]],
        stable_ids: list[str],
    ) -> list[dict[str, object]]:
        """Re-apply stable identity across one rebuilt record collection."""

        if len(items) != len(stable_ids):
            raise PlanningError(
                "Planning response schema record projection lost its identity alignment"
            )
        return [
            pin_record_identity(item, identifier)
            for item, identifier in zip(items, stable_ids, strict=True)
        ]

    def bind_record_ids(
        collection_name: str,
        definition_name: str,
        stable_ids: list[str],
    ) -> None:
        collection_schema = definition_properties("PlanningProposalBody").get(
            collection_name
        )
        definition = definitions.get(definition_name)
        if not isinstance(collection_schema, dict) or not isinstance(definition, dict):
            raise PlanningError(
                "Planning response schema has no stable identity contract for "
                f"{collection_name}"
            )
        collection_schema["prefixItems"] = [
            pin_record_identity({"$ref": f"#/$defs/{definition_name}"}, identifier)
            for identifier in stable_ids
        ]

    if not identity_owner_is_mutable("/proposal/requirements"):
        for definition_name in (
            "ProductDefinitionStatement",
            "PrimaryWorkflowStatement",
            "ProductMaturityDefinition",
            "ProposedCriterion",
        ):
            bind_array_items(
                definition_name,
                "requirement_ids",
                stable_requirement_ids,
            )
    if not identity_owner_is_mutable("/proposal/acceptance_criteria"):
        for definition_name in (
            "ProductDefinitionStatement",
            "PrimaryWorkflowStatement",
            "ProductMaturityDefinition",
        ):
            bind_array_items(
                definition_name,
                "criterion_ids",
                stable_criterion_ids,
            )
        bind_array_items(
            "ProposedTask",
            "acceptance_criteria",
            stable_criterion_ids,
        )
    if not identity_owner_is_mutable("/proposal/decisions"):
        for definition_name in (
            "ProductDefinitionStatement",
            "PrimaryWorkflowStatement",
            "ProductMaturityDefinition",
        ):
            bind_array_items(
                definition_name,
                "decision_ids",
                stable_decision_ids,
            )
        bind_scalar("ProposedAssumption", "decision_id", autonomous_ids)
    if not identity_owner_is_mutable("/proposal/agents"):
        bind_array_items(
            "ProposedCriterion",
            "verification_agent_ids",
            stable_agent_ids,
        )
        bind_array_items("ProposedAgent", "dependencies", stable_agent_ids)
        bind_scalar("ProposedTask", "owner_agent_id", stable_agent_ids)
    if not identity_owner_is_mutable("/proposal/tasks"):
        bind_array_items("ProposedTask", "dependencies", stable_task_ids)

    stable_identity_collections = (
        (
            "requirements",
            "ProposedRequirement",
            stable_requirement_ids,
        ),
        (
            "acceptance_criteria",
            "ProposedCriterion",
            proposal_criterion_ids,
        ),
        ("decisions", "PlanningDecisionRecord", stable_decision_ids),
        ("agents", "ProposedAgent", stable_agent_ids),
        ("tasks", "ProposedTask", stable_task_ids),
    )
    for collection_name, definition_name, stable_ids in stable_identity_collections:
        if not identity_owner_is_mutable(f"/proposal/{collection_name}"):
            bind_record_ids(collection_name, definition_name, stable_ids)

    review_task_paths = {
        issue.path
        for issue in plan.diagnostic.issues
        if issue.invariant_id == "planning_review_task_scope"
        and issue.path in target_paths
        and re.fullmatch(r"/proposal/tasks/[0-9]+", issue.path) is not None
    }
    if review_task_paths:
        mutable_scope_inputs = tuple(
            path
            for path in (
                "/proposal/acceptance_criteria",
                "/proposal/agents",
                "/proposal/product_definition",
            )
            if identity_owner_is_mutable(path)
        )
        if mutable_scope_inputs:
            raise PlanningError(
                "Review task correction scope cannot be compiled while its "
                "acceptance authority inputs are mutable: "
                + ", ".join(mutable_scope_inputs)
            )

        raw_criteria = proposal.get("acceptance_criteria")
        raw_agents = proposal.get("agents")
        raw_definition = proposal.get("product_definition")
        raw_tasks = proposal.get("tasks")
        if not isinstance(raw_criteria, list) or not isinstance(raw_agents, list):
            raise PlanningError(
                "Review task correction requires typed criteria and Agents"
            )
        if not isinstance(raw_tasks, list):
            raise PlanningError("Review task correction requires typed tasks")
        try:
            criteria = tuple(
                ProposedCriterion.model_validate(item) for item in raw_criteria
            )
            agents = tuple(ProposedAgent.model_validate(item) for item in raw_agents)
            definition = (
                None
                if raw_definition is None
                else ProductDefinition.model_validate(raw_definition)
            )
            tasks = tuple(ProposedTask.model_validate(item) for item in raw_tasks)
        except ValidationError as error:
            raise PlanningError(
                "Review task correction authority inputs are not structurally valid"
            ) from error

        review_scopes, scope_invariants = _resolve_review_scope_assignments(
            criteria=criteria,
            definition=definition,
            agents=agents,
            profile_criterion_ids=profile_criterion_ids,
        )
        if scope_invariants:
            raise PlanningError(
                "Review task correction scope cannot be compiled from unresolved "
                "Review authority"
            )

        task_definition = definitions.get("ProposedTask")
        if not isinstance(task_definition, dict):
            raise PlanningError("Planning response schema has no task definition")
        task_items: list[dict[str, object]] = [
            {"$ref": "#/$defs/ProposedTask"} for _ in tasks
        ]
        for path in review_task_paths:
            task_index = int(path.rsplit("/", 1)[1])
            if task_index >= len(tasks):
                raise PlanningError("Review task correction index is out of range")
            task = tasks[task_index]
            scope = review_scopes.get(task.owner_agent_id)
            if scope is None:
                raise PlanningError(
                    "Review task correction owner has no compiled Review scope"
                )
            scoped_task = deepcopy(task_definition)
            scoped_properties = scoped_task.get("properties")
            if not isinstance(scoped_properties, dict):
                raise PlanningError(
                    "Planning response schema has no task field contract"
                )
            scoped_properties["id"] = {
                "const": task.id,
                "type": "string",
            }
            scoped_properties["owner_agent_id"] = {
                "const": task.owner_agent_id,
                "type": "string",
            }
            acceptance_schema = scoped_properties.get("acceptance_criteria")
            acceptance_items = (
                acceptance_schema.get("items")
                if isinstance(acceptance_schema, dict)
                else None
            )
            if not isinstance(acceptance_items, dict):
                raise PlanningError(
                    "Planning response schema has no task acceptance contract"
                )
            acceptance_items["enum"] = list(scope)
            acceptance_schema["uniqueItems"] = True
            task_items[task_index] = scoped_task

        tasks_schema = definition_properties("PlanningProposalBody").get("tasks")
        if not isinstance(tasks_schema, dict):
            raise PlanningError("Planning response schema has no task collection")
        if not identity_owner_is_mutable("/proposal/tasks"):
            task_items = pin_collection_identities(
                task_items,
                [task.id for task in tasks],
            )
        tasks_schema["prefixItems"] = task_items

    writer_coverage_issues = tuple(
        issue
        for issue in plan.diagnostic.issues
        if issue.invariant_id == "planning_writer_criterion_coverage"
        and issue.path in target_paths
        and (
            issue.path == "/proposal/tasks"
            or re.fullmatch(
                r"/proposal/tasks/[0-9]+/acceptance_criteria",
                issue.path,
            )
            is not None
        )
    )
    if writer_coverage_issues:
        coverage_only_task_rewrite = any(
            issue.path == "/proposal/tasks" for issue in writer_coverage_issues
        ) and all(
            issue.invariant_id == "planning_writer_criterion_coverage"
            for issue in plan.diagnostic.issues
            if issue.authority is ResponseIssueAuthority.MODEL
        )
        mutable_coverage_inputs = tuple(
            path
            for path in (
                "/proposal/acceptance_criteria",
                "/proposal/agents",
            )
            if identity_owner_is_mutable(path)
        )
        if mutable_coverage_inputs:
            raise PlanningError(
                "Writer coverage correction cannot be compiled while its "
                "criterion or Agent authority is mutable: "
                + ", ".join(mutable_coverage_inputs)
            )

        raw_agents = proposal.get("agents")
        raw_tasks = proposal.get("tasks")
        if not isinstance(raw_agents, list) or not isinstance(raw_tasks, list):
            raise PlanningError(
                "Writer coverage correction requires typed Agents and tasks"
            )
        try:
            agents = tuple(ProposedAgent.model_validate(item) for item in raw_agents)
            tasks = tuple(ProposedTask.model_validate(item) for item in raw_tasks)
        except ValidationError as error:
            raise PlanningError(
                "Writer coverage correction authority inputs are not structurally valid"
            ) from error

        missing_criterion_ids = tuple(
            dict.fromkeys(
                subject.identifier
                for issue in writer_coverage_issues
                for subject in issue.subjects
                if subject.kind is ResponseIssueSubjectKind.CRITERION
            )
        )
        if not missing_criterion_ids or any(
            criterion_id not in stable_criterion_ids
            for criterion_id in missing_criterion_ids
        ):
            raise PlanningError(
                "Writer coverage correction has no exact known criterion subjects"
            )
        writer_ids = tuple(
            agent.id
            for agent in agents
            if agent.capability
            in {AgentCapability.IMPLEMENTATION, AgentCapability.INTEGRATION}
        )
        if not writer_ids:
            raise PlanningError("Writer coverage correction has no writer Agents")

        task_definition = definitions.get("ProposedTask")
        if not isinstance(task_definition, dict):
            raise PlanningError("Planning response schema has no task definition")
        exact_task_indexes = {
            int(issue.path.split("/")[3])
            for issue in writer_coverage_issues
            if issue.path != "/proposal/tasks"
        }
        if any(index >= len(tasks) for index in exact_task_indexes):
            raise PlanningError("Writer coverage correction index is out of range")
        task_items: list[dict[str, object]] = []
        for task_index, task in enumerate(tasks):
            scoped_task = deepcopy(task_definition)
            scoped_properties = scoped_task.get("properties")
            if not isinstance(scoped_properties, dict):
                raise PlanningError(
                    "Planning response schema has no task field contract"
                )
            scoped_properties["id"] = {
                "const": task.id,
                "type": "string",
            }
            scoped_properties["owner_agent_id"] = {
                "const": task.owner_agent_id,
                "type": "string",
            }
            acceptance_schema = scoped_properties.get("acceptance_criteria")
            acceptance_items = (
                acceptance_schema.get("items")
                if isinstance(acceptance_schema, dict)
                else None
            )
            dependencies_schema = scoped_properties.get("dependencies")
            dependency_items = (
                dependencies_schema.get("items")
                if isinstance(dependencies_schema, dict)
                else None
            )
            if not isinstance(acceptance_items, dict) or not isinstance(
                dependency_items, dict
            ):
                raise PlanningError(
                    "Planning response schema has no task relation contract"
                )
            acceptance_items["enum"] = stable_criterion_ids
            acceptance_schema["uniqueItems"] = True
            if coverage_only_task_rewrite:
                scoped_properties["description"] = {
                    "const": task.description,
                    "type": "string",
                }
                scoped_properties["dependencies"] = {
                    "const": list(task.dependencies),
                    "type": "array",
                }
                scoped_properties["expected_paths"] = {
                    "const": list(task.expected_paths),
                    "type": "array",
                }
                if task.owner_agent_id in writer_ids:
                    acceptance_schema["allOf"] = [
                        {"contains": {"const": criterion_id}}
                        for criterion_id in task.acceptance_criteria
                    ]
                else:
                    scoped_properties["acceptance_criteria"] = {
                        "const": list(task.acceptance_criteria),
                        "type": "array",
                    }
            if task_index in exact_task_indexes:
                acceptance_schema["allOf"] = [
                    {"contains": {"const": criterion_id}}
                    for criterion_id in missing_criterion_ids
                ]
            dependency_items["enum"] = stable_task_ids
            dependencies_schema["uniqueItems"] = True
            task_items.append(scoped_task)

        tasks_schema = definition_properties("PlanningProposalBody").get("tasks")
        if not isinstance(tasks_schema, dict):
            raise PlanningError("Planning response schema has no task collection")
        if not identity_owner_is_mutable("/proposal/tasks"):
            task_items = pin_collection_identities(
                task_items,
                [task.id for task in tasks],
            )
        tasks_schema["prefixItems"] = task_items
        if any(issue.path == "/proposal/tasks" for issue in writer_coverage_issues):
            tasks_schema.pop("items", None)
            tasks_schema.update(
                {
                    "minItems": len(tasks),
                    "maxItems": len(tasks),
                    "allOf": [
                        {
                            "contains": {
                                "type": "object",
                                "properties": {
                                    "owner_agent_id": {
                                        "type": "string",
                                        "enum": list(writer_ids),
                                    },
                                    "acceptance_criteria": {
                                        "type": "array",
                                        "contains": {"const": criterion_id},
                                    },
                                },
                                "required": [
                                    "owner_agent_id",
                                    "acceptance_criteria",
                                ],
                            },
                            "minContains": 1,
                        }
                        for criterion_id in missing_criterion_ids
                    ],
                }
            )
    return schema


def _planning_request_prompt_context(request: PlanningRequest) -> dict[str, object]:
    """Project only model-relevant request facts into the Planning prompt."""

    return {
        "project_name": request.project_name,
        "source_request": request.source_request,
        "execution_profile": list(request.execution_profile),
        "base_constraints": list(request.base_constraints),
    }


class AdaptiveImplementationPlan(BaseModel):
    """Approved task-to-Agent intent bound by an adaptive TeamPlan."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[
        2,
        3,
        4,
        5,
        6,
        7,
        8,
        9,
        10,
        11,
        12,
        13,
        14,
        15,
        16,
        17,
        18,
        19,
        20,
        21,
        22,
        PLANNING_SCHEMA_VERSION,
    ] = PLANNING_SCHEMA_VERSION
    run_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    team_id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    revision: int = Field(ge=1)
    created_at: datetime
    objective: str
    product_definition: ProductDefinition | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    requirement_ids: tuple[str, ...] = Field(
        default=(),
        exclude_if=lambda values: not values,
    )
    requirements: tuple[str, ...] = Field(
        default=(),
        exclude_if=lambda values: not values,
    )
    acceptance_criteria: tuple[ProposedCriterion, ...] = Field(
        default=(),
        exclude_if=lambda values: not values,
    )
    non_goals: tuple[str, ...] = Field(
        default=(),
        exclude_if=lambda values: not values,
    )
    approach: tuple[str, ...]
    tasks: tuple[ProposedTask, ...]
    risks: tuple[str, ...]
    assumptions: tuple[str, ...]
    assumption_decision_ids: tuple[str, ...] = Field(
        default=(),
        exclude_if=lambda values: not values,
    )
    decisions: tuple[PlanningDecisionRecord, ...] = Field(
        default=(),
        exclude_if=lambda values: not values,
    )

    @field_validator("created_at")
    @classmethod
    def require_timestamp(cls, value: datetime) -> datetime:
        return _utc(value)


class PlanningExecutionEvidence(BaseModel):
    """Bounded provider and usage evidence copied from one execution result."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: AgentExecutionStatus
    session_key: str
    started_at: datetime
    finished_at: datetime
    duration_ms: int = Field(ge=0)
    provider: str | None = None
    model: str | None = None
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    estimated_cost_usd: Decimal | None = Field(default=None, ge=0)
    pricing_source: ModelMetadataSource | None = None
    budget_usage: AgentBudgetUsage | None = None
    budget_error: str | None = Field(default=None, min_length=1, max_length=2000)
    provider_liveness: ProviderLivenessEvidence | None = None
    tool_evidence_status: AgentToolEvidenceStatus | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    session_transcript_sha256: str | None = Field(
        default=None,
        pattern=r"^[0-9a-f]{64}$",
        exclude_if=lambda value: value is None,
    )
    session_record_count: int | None = Field(
        default=None,
        ge=1,
        le=4096,
        exclude_if=lambda value: value is None,
    )
    tool_evidence_error: str | None = Field(
        default=None,
        min_length=1,
        max_length=2000,
        exclude_if=lambda value: value is None,
    )
    error: str | None = None
    invocation_lifecycle: InvocationLifecycleEvidence | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    cost_record: ModelCallCostRecord | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    runtime_rejection_evidence: RuntimeRejectionEvidence | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def require_consistent_cost_record(self) -> Self:
        record = self.cost_record
        if record is not None and (
            record.input_tokens != self.input_tokens
            or record.output_tokens != self.output_tokens
            or record.duration_ms != self.duration_ms
            or record.cost_usd != self.estimated_cost_usd
            or record.pricing_source != self.pricing_source
        ):
            raise ValueError("Planning cost record differs from execution evidence")
        if self.tool_evidence_status is None:
            if (
                self.session_transcript_sha256 is not None
                or self.session_record_count is not None
                or self.tool_evidence_error is not None
            ):
                raise ValueError(
                    "Planning tool evidence details require a collection status"
                )
        else:
            validate_tool_evidence_collection(
                status=self.tool_evidence_status,
                transcript_sha256=self.session_transcript_sha256,
                record_count=self.session_record_count,
                tool_calls=(),
                error=self.tool_evidence_error,
            )
        return self

    @field_validator("started_at", "finished_at")
    @classmethod
    def require_timestamp(cls, value: datetime) -> datetime:
        return _utc(value)


class PlanningTurn(BaseModel):
    """One append-only model invocation, including invalid response evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[
        2,
        3,
        4,
        5,
        6,
        7,
        8,
        9,
        10,
        11,
        12,
        13,
        14,
        15,
        16,
        17,
        18,
        19,
        20,
        21,
        22,
        PLANNING_SCHEMA_VERSION,
    ] = PLANNING_SCHEMA_VERSION
    run_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    sequence: int = Field(ge=1)
    previous_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    user_message: str = Field(min_length=1, max_length=10_000)
    prompt: str = Field(min_length=1, max_length=MAX_PLANNING_EVIDENCE_CHARACTERS)
    prompt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    response_text: str | None = Field(
        default=None,
        max_length=MAX_PLANNING_EVIDENCE_CHARACTERS,
    )
    response_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    submission_payload: dict[str, JsonValue] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    submission_evidence: AgentSubmissionEvidence | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    parsed_response: PlanningModelResponse | None = None
    question_admission: PlanningQuestionAdmission | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    response_normalizations: tuple[str, ...] = Field(
        default=(),
        exclude_if=lambda values: not values,
    )
    validation_error: str | None = Field(default=None, min_length=1, max_length=2000)
    response_validation: ResponseValidationDiagnostic | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    semantic_correction_request: SemanticCorrectionRequestEvidence | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    semantic_correction_outcome: SemanticCorrectionOutcome | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    recovery_action: PlanningRecoveryAction | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
    )
    execution: PlanningExecutionEvidence

    @field_validator("response_normalizations")
    @classmethod
    def require_unique_normalizations(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(values) > MAX_RESPONSE_NORMALIZATIONS:
            raise ValueError("too many Planning response normalizations")
        if any(len(value) > MAX_RESPONSE_NORMALIZATION_CHARACTERS for value in values):
            raise ValueError("Planning response normalization entries are too long")
        return _clean_unique(values, label="Planning response normalization")

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        parsed_question = (
            None if self.parsed_response is None else self.parsed_response.question
        )
        if self.schema_version >= 17:
            if (parsed_question is None) != (self.question_admission is None):
                raise ValueError(
                    "current Planning question requires Controller admission evidence"
                )
            if (
                parsed_question is not None
                and self.question_admission is not None
                and self.question_admission.product_definition_dimensions
                != parsed_question.product_definition_dimensions
            ):
                raise ValueError(
                    "Planning question admission scope differs from the question"
                )
            if (
                parsed_question is not None
                and self.question_admission is not None
                and self.question_admission.controller_decision_id is not None
                and self.question_admission.product_definition_dimensions
                and parsed_question.decision_category
                is not PlanningDecisionCategory.PRODUCT_REQUIREMENT
            ):
                raise ValueError(
                    "only a product-requirement question may bind a Controller "
                    "decision and product dimension together"
                )
        elif self.question_admission is not None:
            raise ValueError(
                "legacy Planning turns cannot contain question admission evidence"
            )
        if (
            self.schema_version < 18
            and self.question_admission is not None
            and self.question_admission.controller_decision_id is not None
        ):
            raise ValueError(
                "legacy Planning turns cannot contain Controller decision binding"
            )
        if (
            self.schema_version < 20
            and self.question_admission is not None
            and self.question_admission.controller_decision_id is not None
            and self.question_admission.product_definition_dimensions
        ):
            raise ValueError(
                "legacy Planning turns cannot combine Controller decision and "
                "product-dimension binding"
            )
        lifecycle = self.execution.invocation_lifecycle
        if (
            self.schema_version < 15
            and lifecycle is not None
            and lifecycle.schema_version >= 5
        ):
            raise ValueError("legacy Planning turns cannot contain lifecycle v5")
        if (
            self.schema_version < 14
            and lifecycle is not None
            and lifecycle.schema_version >= 4
        ):
            raise ValueError("legacy Planning turns cannot contain lifecycle v4")
        if self.schema_version < 13 and (
            "invocation_lifecycle" in self.execution.model_fields_set
        ):
            raise ValueError(
                "legacy Planning turns cannot contain invocation lifecycle"
            )
        if self.schema_version < 12 and (
            "runtime_rejection_evidence" in self.execution.model_fields_set
        ):
            raise ValueError("legacy Planning turns cannot contain runtime rejections")
        tool_evidence_fields = {
            "tool_evidence_status",
            "session_transcript_sha256",
            "session_record_count",
            "tool_evidence_error",
        }
        if self.schema_version < 21 and tool_evidence_fields.intersection(
            self.execution.model_fields_set
        ):
            raise ValueError("legacy Planning turns cannot contain tool evidence state")
        if self.schema_version < 21 and self.recovery_action is not None:
            raise ValueError("legacy Planning turns cannot schedule typed recovery")
        if self.schema_version >= 21 and self.execution.tool_evidence_status is None:
            raise ValueError("current Planning turns require tool evidence state")
        if self.recovery_action is not None:
            diagnostic_code = (
                None
                if self.submission_evidence is None
                else self.submission_evidence.diagnostic_code
            )
            if (
                self.execution.status
                in {
                    AgentExecutionStatus.COMPLETED,
                    AgentExecutionStatus.INTERRUPTED,
                }
                or self.execution.budget_error is not None
                or self.submission_payload is not None
                or diagnostic_code not in RECOVERABLE_SUBMISSION_EVIDENCE_CODES
            ):
                raise ValueError("Planning recovery lacks a safe failed invocation")
            lifecycle = self.execution.invocation_lifecycle
            if lifecycle is not None and not lifecycle.shutdown.cleanup_completed:
                raise ValueError("Planning recovery requires completed cleanup")
            if (self.recovery_action is PlanningRecoveryAction.FALLBACK_ROUTE) != (
                self.execution.status is AgentExecutionStatus.PROVIDER_FAILED
            ):
                raise ValueError("Planning recovery action differs from failure class")
            if (
                self.recovery_action is PlanningRecoveryAction.SAME_ROUTE_RETRY
                and self.execution.status not in RECOVERABLE_PLANNING_EXECUTION_STATUSES
            ):
                raise ValueError("Planning failure class cannot be retried")
        cost_record = self.execution.cost_record
        if self.schema_version < 11 and cost_record is not None:
            raise ValueError("legacy Planning turns cannot contain a cost record")
        if self.schema_version >= 11:
            if self.execution.budget_usage is not None and cost_record is None:
                raise ValueError("accounted Planning turn requires its cost record")
            if cost_record is not None and (
                cost_record.run_id != self.run_id
                or cost_record.stage != "planning"
                or cost_record.agent_id != "clarifier"
            ):
                raise ValueError("Planning cost record belongs to another invocation")
        if self.schema_version < 7 and (
            self.submission_payload is not None or self.submission_evidence is not None
        ):
            raise ValueError(
                "legacy Planning turns cannot contain typed submission evidence"
            )
        if self.schema_version < 6 and (
            self.execution.status is AgentExecutionStatus.RESPONSE_FINALIZATION_STALLED
            or (
                self.execution.provider_liveness is not None
                and self.execution.provider_liveness.terminal_response_observed
            )
        ):
            raise ValueError(
                "legacy Planning turns cannot contain response-finalization state"
            )
        if _digest_text(self.prompt) != self.prompt_sha256:
            raise ValueError("Planning prompt digest does not match its content")
        if self.response_text is None:
            if self.response_sha256 is not None:
                raise ValueError("missing response text cannot have a digest")
            if self.schema_version < 7 and (
                self.parsed_response is not None or self.response_normalizations
            ):
                raise ValueError(
                    "legacy missing response text cannot have parsed evidence"
                )
        elif _digest_text(self.response_text) != self.response_sha256:
            raise ValueError("Planning response digest does not match its content")
        if self.submission_payload is not None:
            if (
                self.submission_evidence is None
                or self.submission_evidence.status is not AgentSubmissionStatus.ACCEPTED
                or (
                    self.submission_evidence.semantic_payload_sha256
                    or self.submission_evidence.payload_sha256
                )
                != canonical_json_sha256(self.submission_payload)
            ):
                raise ValueError(
                    "Planning submission payload requires matching accepted evidence"
                )
        elif (
            self.submission_evidence is not None
            and self.submission_evidence.status is AgentSubmissionStatus.ACCEPTED
        ):
            raise ValueError(
                "accepted Planning submission evidence requires its payload"
            )
        if self.schema_version >= 7 and self.submission_evidence is not None:
            expected_purpose = (
                AgentSubmissionPurpose.SEMANTIC_CORRECTION
                if self.semantic_correction_request is not None
                else AgentSubmissionPurpose.PLANNING_RESPONSE
            )
            if self.submission_evidence.purpose is not expected_purpose:
                raise ValueError(
                    "Planning submission purpose does not match the turn contract"
                )
        if (
            self.schema_version >= 7
            and self.parsed_response is not None
            and self.submission_payload is None
        ):
            raise ValueError(
                "current parsed Planning response requires its typed submission"
            )
        if self.parsed_response is not None and self.validation_error is not None:
            raise ValueError("valid Planning turns cannot contain a validation error")
        if (
            self.schema_version >= 16
            and self.parsed_response is not None
            and self.parsed_response.proposal is not None
        ):
            proposal = self.parsed_response.proposal
            validate_task_agent_bindings(
                proposal.tasks,
                {agent.id: agent.dependencies for agent in proposal.agents},
                {
                    agent.id
                    for agent in proposal.agents
                    if agent.capability
                    in {AgentCapability.IMPLEMENTATION, AgentCapability.INTEGRATION}
                },
                require_canonical_cross_agent_projection=True,
            )
        if (self.semantic_correction_request is None) != (
            self.semantic_correction_outcome is None
        ):
            raise ValueError(
                "Planning correction request and outcome must appear together"
            )
        if self.execution.status is AgentExecutionStatus.COMPLETED:
            if self.schema_version >= 7 and (
                self.submission_evidence is None
                or self.submission_evidence.status is not AgentSubmissionStatus.ACCEPTED
            ):
                raise ValueError(
                    "current completed Planning execution requires accepted typed "
                    "submission evidence"
                )
            if self.response_text is None and self.submission_payload is None:
                raise ValueError(
                    "completed Planning execution requires response text or a typed "
                    "submission"
                )
            if self.parsed_response is None and self.validation_error is None:
                raise ValueError(
                    "completed Planning response requires validation state"
                )
        elif self.validation_error is None:
            raise ValueError("failed Planning execution requires a validation error")
        return self


class PlanningProposal(BaseModel):
    """Immutable, validated proposal revision shown to the user."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[
        2,
        3,
        4,
        5,
        6,
        7,
        8,
        9,
        10,
        11,
        12,
        13,
        14,
        15,
        16,
        17,
        18,
        19,
        20,
        21,
        22,
        PLANNING_SCHEMA_VERSION,
    ] = PLANNING_SCHEMA_VERSION
    run_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    revision: int = Field(ge=1)
    created_at: datetime
    source: PlanningProposalSource
    source_turn_sequence: int | None = Field(default=None, ge=1)
    change_request: str | None = Field(default=None, min_length=1, max_length=2000)
    body: PlanningProposalBody
    timeout_overrides_seconds: dict[str, int] = Field(default_factory=dict)
    model_profile_overrides: dict[str, str] = Field(default_factory=dict)

    @field_validator("created_at")
    @classmethod
    def require_timestamp(cls, value: datetime) -> datetime:
        return _utc(value)

    @model_validator(mode="after")
    def require_source_evidence(self) -> Self:
        if self.source is PlanningProposalSource.MODEL:
            if self.source_turn_sequence is None:
                raise ValueError("model proposal requires its source turn")
            if self.timeout_overrides_seconds:
                raise ValueError("model proposals cannot authorize timeout overrides")
            if self.model_profile_overrides:
                raise ValueError("model proposals cannot authorize model overrides")
        elif self.source_turn_sequence is not None:
            raise ValueError("structured edit cannot claim a model turn")
        known_agents = {agent.id for agent in self.body.agents}
        unknown_agents = set(self.timeout_overrides_seconds) - known_agents
        if unknown_agents:
            raise ValueError(
                "timeout overrides reference unknown Agents: "
                + ", ".join(sorted(unknown_agents))
            )
        unknown_model_agents = set(self.model_profile_overrides) - known_agents
        if unknown_model_agents:
            raise ValueError(
                "model overrides reference unknown Agents: "
                + ", ".join(sorted(unknown_model_agents))
            )
        if any(
            re.fullmatch(r"[a-z][a-z0-9_]*", profile_id) is None
            for profile_id in self.model_profile_overrides.values()
        ):
            raise ValueError("model overrides require safe profile IDs")
        if any(
            not 30 <= seconds <= 3600
            for seconds in self.timeout_overrides_seconds.values()
        ):
            raise ValueError("timeout overrides must be within 30..3600s")
        if self.schema_version >= 16:
            validate_task_agent_bindings(
                self.body.tasks,
                {agent.id: agent.dependencies for agent in self.body.agents},
                {
                    agent.id
                    for agent in self.body.agents
                    if agent.capability
                    in {AgentCapability.IMPLEMENTATION, AgentCapability.INTEGRATION}
                },
                require_canonical_cross_agent_projection=True,
            )
        if self.schema_version >= 22:
            validate_writer_task_scope_forecasts(self.body.tasks, self.body.agents)
        return self


class PlanningSession(BaseModel):
    """Atomic index anchoring all write-once Planning evidence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[
        2,
        3,
        4,
        5,
        6,
        7,
        8,
        9,
        10,
        11,
        12,
        13,
        14,
        15,
        16,
        17,
        18,
        19,
        20,
        21,
        22,
        PLANNING_SCHEMA_VERSION,
    ] = PLANNING_SCHEMA_VERSION
    run_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    request_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: PlanningSessionStatus
    created_at: datetime
    updated_at: datetime
    turn_count: int = Field(default=0, ge=0)
    turn_head_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    latest_proposal_revision: int | None = Field(default=None, ge=1)
    approved_revision: int | None = Field(default=None, ge=1)

    @field_validator("created_at", "updated_at")
    @classmethod
    def require_timestamp(cls, value: datetime) -> datetime:
        return _utc(value)

    @model_validator(mode="after")
    def validate_state(self) -> Self:
        if self.schema_version < 13 and self.status is PlanningSessionStatus.FAILED:
            raise ValueError("legacy Planning sessions cannot contain failed state")
        if self.updated_at < self.created_at:
            raise ValueError("Planning session cannot update before creation")
        if (self.turn_count == 0) != (self.turn_head_sha256 is None):
            raise ValueError("Planning turn count and head digest are inconsistent")
        if (
            self.status is PlanningSessionStatus.PROPOSED
            and self.latest_proposal_revision is None
        ):
            raise ValueError("proposed Planning session requires a proposal")
        if self.status is PlanningSessionStatus.APPROVED:
            if self.approved_revision != self.latest_proposal_revision:
                raise ValueError("approved Planning session must bind latest proposal")
        elif self.approved_revision is not None:
            raise ValueError("only approved Planning sessions have approval evidence")
        return self


class StructuredPlanEdit(BaseModel):
    """One safe controller-owned edit selected through the product UI."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: StructuredEditKind
    value: int | str
    agent_id: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]*$")

    @model_validator(mode="after")
    def require_target(self) -> Self:
        if self.kind is StructuredEditKind.AGENT_MODEL:
            if self.agent_id is None:
                raise ValueError("Agent-specific edits require an Agent target")
        elif self.agent_id is not None:
            raise ValueError("only Agent-specific edits accept an Agent target")
        if self.kind is StructuredEditKind.AGENT_MODEL:
            if (
                not isinstance(self.value, str)
                or re.fullmatch(r"[a-z][a-z0-9_]*", self.value) is None
            ):
                raise ValueError("Agent model edits require a safe profile ID")
            return self
        if not isinstance(self.value, int):
            raise ValueError("numeric plan edits require an integer")
        if self.value < 1:
            raise ValueError("numeric plan edits require a positive value")
        return self


class CapabilityTimeoutPolicy(BaseModel):
    """Controller-owned evaluation timeout or disabled product timeout."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    default_seconds: int = Field(ge=0)
    ceiling_seconds: int = Field(ge=0)

    @model_validator(mode="after")
    def require_ordered_envelope(self) -> Self:
        if self.default_seconds > self.ceiling_seconds:
            raise ValueError("timeout default cannot exceed its ceiling")
        if (self.default_seconds == 0) != (self.ceiling_seconds == 0):
            raise ValueError("a disabled product timeout requires a zero-only envelope")
        if 0 < self.default_seconds < 30:
            raise ValueError("positive invocation timeouts must be at least 30s")
        return self

    def resolve(self, workload: AgentWorkload) -> int:
        """Map a qualitative estimate to a deterministic policy value."""

        if workload is AgentWorkload.ROUTINE:
            return self.default_seconds
        if workload is AgentWorkload.COMPLEX:
            return self.ceiling_seconds
        return self.default_seconds + (self.ceiling_seconds - self.default_seconds) // 2


class AgentTimeoutResolution(BaseModel):
    """Explain how the controller resolved one approved invocation timeout."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    agent_id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    workload: AgentWorkload
    default_seconds: int = Field(ge=0)
    ceiling_seconds: int = Field(ge=0)
    minimum_seconds: int | None = Field(default=None, ge=0)
    scope_criterion_count: int | None = Field(default=None, ge=1, le=100)
    scope_boundary_obligation_count: int | None = Field(
        default=None,
        ge=0,
        le=400,
    )
    resolved_seconds: int = Field(ge=0)
    source: Literal[
        "policy_workload",
        "policy_scope_floor",
        "user_override",
        "provider_activity",
    ]

    @model_validator(mode="after")
    def require_valid_resolution(self) -> Self:
        if self.source == "provider_activity":
            if any(
                value != 0
                for value in (
                    self.default_seconds,
                    self.ceiling_seconds,
                    self.resolved_seconds,
                )
            ):
                raise ValueError(
                    "provider-activity liveness cannot carry a wall-clock limit"
                )
            if self.minimum_seconds not in {None, 0}:
                raise ValueError(
                    "provider-activity liveness cannot carry a timeout minimum"
                )
            if (
                self.scope_criterion_count is not None
                or self.scope_boundary_obligation_count is not None
            ):
                raise ValueError(
                    "provider-activity liveness cannot use review scope as time"
                )
            return self
        policy = CapabilityTimeoutPolicy(
            default_seconds=self.default_seconds,
            ceiling_seconds=self.ceiling_seconds,
        )
        minimum = self.minimum_seconds or self.default_seconds
        if not self.default_seconds <= minimum <= self.ceiling_seconds:
            raise ValueError("timeout minimum must remain inside its policy envelope")
        if self.scope_criterion_count is None and minimum != self.default_seconds:
            raise ValueError("a raised timeout minimum requires review scope evidence")
        if self.scope_criterion_count is not None and self.minimum_seconds is None:
            raise ValueError("review scope evidence requires an explicit minimum")
        if (
            self.scope_boundary_obligation_count is not None
            and self.scope_criterion_count is None
        ):
            raise ValueError("boundary obligations require criterion scope evidence")
        if not minimum <= self.resolved_seconds <= self.ceiling_seconds:
            raise ValueError("resolved timeout must remain inside its policy envelope")
        workload_seconds = policy.resolve(self.workload)
        if self.source == "policy_workload":
            if self.resolved_seconds != workload_seconds or workload_seconds < minimum:
                raise ValueError("policy timeout does not match the workload mapping")
        elif self.source == "policy_scope_floor" and (
            self.scope_criterion_count is None
            or minimum <= workload_seconds
            or self.resolved_seconds != minimum
        ):
            raise ValueError("scope timeout does not match its controller floor")
        return self


class PlanningApproval(BaseModel):
    """Explicit user authorization for one exact proposal and compiled plan."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[
        2,
        3,
        4,
        5,
        6,
        7,
        8,
        9,
        10,
        11,
        12,
        13,
        14,
        15,
        16,
        17,
        18,
        19,
        20,
        21,
        22,
        PLANNING_SCHEMA_VERSION,
    ] = PLANNING_SCHEMA_VERSION
    run_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    revision: int = Field(ge=1)
    approved_at: datetime
    confirmation: Literal["user_approved"]
    proposal_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    task_brief_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    implementation_plan_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    team_plan_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    timeout_resolutions: tuple[AgentTimeoutResolution, ...] = Field(min_length=2)

    @field_validator("approved_at")
    @classmethod
    def require_timestamp(cls, value: datetime) -> datetime:
        return _utc(value)

    @field_validator("timeout_resolutions")
    @classmethod
    def require_unique_timeout_agents(
        cls,
        values: tuple[AgentTimeoutResolution, ...],
    ) -> tuple[AgentTimeoutResolution, ...]:
        agent_ids = [resolution.agent_id for resolution in values]
        if len(agent_ids) != len(set(agent_ids)):
            raise ValueError("timeout resolutions must identify unique Agents")
        return values


class PlanningPolicy(BaseModel):
    """Controller limits around dialogue and adaptive proposal compilation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    max_clarification_rounds: int | None = Field(default=3, ge=0)
    max_proposal_revisions: int | None = Field(default=3, ge=1)
    response_repair_limit: int | None = Field(default=None, ge=0, le=2)
    planning_timeout_seconds: int = Field(default=180, ge=0)
    max_agents: int | None = Field(default=8, ge=2)
    max_concurrency: int = Field(default=4, ge=1)
    max_review_agents: int | None = Field(default=16, ge=1)
    max_iterations: int | None = Field(default=3, ge=1)
    run_deadline_seconds: int | None = Field(default=None, ge=1)
    review_substantial_work_unit_threshold: int = Field(default=6, ge=2, le=499)
    review_complex_work_unit_threshold: int = Field(default=11, ge=3, le=500)
    budget: AgentBudget
    capability_timeouts: dict[AgentCapability, CapabilityTimeoutPolicy]
    model_routing: ModelRoutingPolicy | None = None
    profile_acceptance_criteria: tuple[AcceptanceCriterion, ...] = ()
    require_review_agent: bool = False

    @field_validator("capability_timeouts")
    @classmethod
    def require_runtime_capabilities(
        cls,
        values: dict[AgentCapability, CapabilityTimeoutPolicy],
    ) -> dict[AgentCapability, CapabilityTimeoutPolicy]:
        required = {
            AgentCapability.IMPLEMENTATION,
            AgentCapability.INTEGRATION,
            AgentCapability.TESTING,
            AgentCapability.REVIEW,
        }
        if set(values) != required:
            raise ValueError(
                "Planning policy requires every runtime capability timeout"
            )
        return values

    @field_validator("profile_acceptance_criteria")
    @classmethod
    def require_unique_profile_criteria(
        cls,
        values: tuple[AcceptanceCriterion, ...],
    ) -> tuple[AcceptanceCriterion, ...]:
        identifiers = [criterion.id for criterion in values]
        if len(identifiers) != len(set(identifiers)):
            raise ValueError("profile acceptance criterion IDs must be unique")
        return values

    @model_validator(mode="after")
    def require_ordered_review_scope_thresholds(self) -> Self:
        if (
            self.review_substantial_work_unit_threshold
            >= self.review_complex_work_unit_threshold
        ):
            raise ValueError("review scope timeout thresholds must be ordered")
        return self

    def review_scope_workload(
        self,
        criterion_count: int,
        boundary_obligation_count: int = 0,
    ) -> AgentWorkload:
        """Classify Review work from criteria plus explicit boundary obligations."""

        if not 1 <= criterion_count <= 100:
            raise ValueError("review criterion count must be within 1..100")
        if not 0 <= boundary_obligation_count <= 400:
            raise ValueError("review boundary obligation count must be within 0..400")
        work_units = criterion_count + boundary_obligation_count
        if work_units >= self.review_complex_work_unit_threshold:
            return AgentWorkload.COMPLEX
        if work_units >= self.review_substantial_work_unit_threshold:
            return AgentWorkload.SUBSTANTIAL
        return AgentWorkload.ROUTINE


class PlanningPreview(BaseModel):
    """Validated controller interpretation shown before user approval."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    destination: str
    execution_profile: tuple[str, ...]
    execution_profile_constraints: tuple[str, ...]
    planner_constraints: tuple[str, ...]
    task_brief: TaskBrief
    implementation_plan: AdaptiveImplementationPlan
    team_plan: TeamPlan
    timeout_resolutions: tuple[AgentTimeoutResolution, ...]
    review_scope_by_agent: dict[str, tuple[str, ...]] = Field(default_factory=dict)


class ApprovedPlanningResult(BaseModel):
    """Approved inputs ready for the dynamic controller runtime."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_brief: TaskBrief
    implementation_plan: AdaptiveImplementationPlan
    team_plan: TeamPlan
    approval: PlanningApproval

    @model_validator(mode="after")
    def validate_approval_boundary(self) -> Self:
        """Bind execution inputs to the exact proposal revision the user approved."""

        if self.implementation_plan.schema_version >= 16:
            validate_task_agent_bindings(
                self.implementation_plan.tasks,
                {agent.id: agent.dependencies for agent in self.team_plan.agents},
                {
                    agent.id
                    for agent in self.team_plan.agents
                    if agent.capability
                    in {AgentCapability.IMPLEMENTATION, AgentCapability.INTEGRATION}
                },
                require_canonical_cross_agent_projection=True,
            )
        if self.implementation_plan.schema_version >= 22:
            validate_writer_task_scope_forecasts(
                self.implementation_plan.tasks, self.team_plan.agents
            )

        run_ids = {
            self.task_brief.run_id,
            self.implementation_plan.run_id,
            self.team_plan.run_id,
            self.approval.run_id,
        }
        if len(run_ids) != 1:
            raise ValueError("approved Planning inputs use different run IDs")
        if (
            self.implementation_plan.revision != self.approval.revision
            or self.team_plan.revision != self.approval.revision
        ):
            raise ValueError("approved Planning inputs use different revisions")
        if self.implementation_plan.team_id != self.team_plan.team_id:
            raise ValueError(
                "approved implementation and team plans use different teams"
            )
        if self.team_plan.task_brief_sha256 != canonical_model_sha256(self.task_brief):
            raise ValueError("approved TeamPlan does not bind the supplied TaskBrief")
        if self.team_plan.implementation_plan_sha256 != canonical_model_sha256(
            self.implementation_plan
        ):
            raise ValueError(
                "approved TeamPlan does not bind the supplied implementation plan"
            )
        expected_digests = {
            "task brief": (
                self.approval.task_brief_sha256,
                canonical_model_sha256(self.task_brief),
            ),
            "implementation plan": (
                self.approval.implementation_plan_sha256,
                canonical_model_sha256(self.implementation_plan),
            ),
            "TeamPlan": (
                self.approval.team_plan_sha256,
                canonical_model_sha256(self.team_plan),
            ),
        }
        mismatched = [
            label
            for label, (approved, actual) in expected_digests.items()
            if approved != actual
        ]
        if mismatched:
            raise ValueError(
                "Planning approval does not bind the supplied " + ", ".join(mismatched)
            )
        agents_by_id = {agent.id: agent for agent in self.team_plan.agents}
        resolutions_by_id = {
            resolution.agent_id: resolution
            for resolution in self.approval.timeout_resolutions
        }
        if set(resolutions_by_id) != set(agents_by_id):
            raise ValueError(
                "Planning approval timeout resolutions do not cover the TeamPlan Agents"
            )
        mismatched_timeouts = [
            agent_id
            for agent_id, resolution in resolutions_by_id.items()
            if resolution.resolved_seconds != agents_by_id[agent_id].timeout_seconds
        ]
        if mismatched_timeouts:
            raise ValueError(
                "Planning approval timeout resolutions do not match the TeamPlan for "
                + ", ".join(sorted(mismatched_timeouts))
            )
        return self


def compile_approved_review_scopes(
    approved: ApprovedPlanningResult,
    *,
    manual_review_criteria: Collection[str] | None = None,
) -> dict[str, tuple[str, ...]] | None:
    """Compile the approved criterion contract into runtime Reviewer scopes."""

    implementation = approved.implementation_plan
    if implementation.schema_version < 19 or not implementation.acceptance_criteria:
        return None
    proposed_by_id = {
        criterion.id: criterion for criterion in implementation.acceptance_criteria
    }
    proposed_ids = set(proposed_by_id)
    task_brief_ids = tuple(
        criterion.id for criterion in approved.task_brief.acceptance_criteria
    )
    if not proposed_ids.issubset(set(task_brief_ids)):
        raise PlanningError(
            "approved implementation criteria are absent from the TaskBrief"
        )
    manual_ids = (
        task_brief_ids
        if manual_review_criteria is None
        else tuple(dict.fromkeys(manual_review_criteria))
    )
    if not set(manual_ids).issubset(set(task_brief_ids)):
        raise PlanningError("manual Review scope references an unknown criterion")
    selected_criteria = tuple(
        proposed_by_id[criterion_id]
        for criterion_id in manual_ids
        if criterion_id in proposed_by_id
    )
    profile_criterion_ids = tuple(
        criterion_id for criterion_id in manual_ids if criterion_id not in proposed_ids
    )
    scopes, invariants = _resolve_review_scope_assignments(
        criteria=selected_criteria,
        definition=implementation.product_definition,
        agents=approved.team_plan.agents,
        profile_criterion_ids=profile_criterion_ids,
    )
    if invariants:
        raise PlanningError(
            "approved review-scope contract is invalid: "
            + "; ".join(invariant.message for invariant in invariants)
        )
    task_invariants = _review_task_scope_invariants(
        tasks=implementation.tasks,
        review_scope_by_agent=scopes,
    )
    if task_invariants:
        raise PlanningError(
            "approved Review task contract is invalid: "
            + "; ".join(invariant.message for invariant in task_invariants)
        )
    return scopes


Clock = Callable[[], datetime]
QuestionAnswerer = Callable[
    [PresentedPlanningQuestion],
    str | PlanningQuestionAnswer | None,
]
InputReader = Callable[[str], str]
OutputWriter = Callable[[str], None]


def _system_clock() -> datetime:
    return datetime.now(UTC)


def _normalize_question_answer(
    question: PresentedPlanningQuestion,
    value: str | PlanningQuestionAnswer,
) -> PlanningQuestionAnswer:
    """Accept custom text or verify one exact Controller-presented option."""

    answer = (
        PlanningQuestionAnswer(text=value)
        if isinstance(value, str)
        else PlanningQuestionAnswer.model_validate(value)
    )
    if answer.selected_option_id is None:
        if answer.product_definition_values:
            raise PlanningError(
                "custom Planning answers cannot claim suggested product values"
            )
        return answer
    selected = next(
        (
            option
            for option in question.options
            if option.id == answer.selected_option_id
        ),
        None,
    )
    if selected is None:
        raise PlanningError("Planning answer selected an unknown option")
    if answer.product_definition_values != selected.product_definition_values:
        raise PlanningError("Planning answer changed the selected option values")
    return answer


def _compiled_writer_role(
    agent: ProposedAgent,
    tasks: tuple[ProposedTask, ...],
) -> tuple[str, str]:
    """Use assigned tasks and scope, rather than parallel prose, for writer work."""

    assigned = tuple(task for task in tasks if task.owner_agent_id == agent.id)
    if not assigned:
        raise PlanningError(f"writable Agent {agent.id} has no assigned task")
    descriptions = tuple(task.description for task in assigned)
    summary = " ".join(descriptions)
    responsibility = (
        summary
        if len(summary) <= 500
        else (
            f"Complete {len(assigned)} approved assigned tasks; "
            "see the task list for their full scope."
        )
    )
    rationale = (
        f"Owns {len(assigned)} approved task(s) within {agent.workspace_scope}; "
        "assigned tasks define executable work."
    )
    return responsibility, rationale


def preview_adaptive_proposal(
    request: PlanningRequest,
    proposal: PlanningProposal,
    policy: PlanningPolicy,
    *,
    created_at: datetime,
    additional_user_inputs: Collection[str] = (),
) -> PlanningPreview:
    """Compile approval authority using caller-verified user revision inputs."""

    if proposal.run_id != request.run_id:
        raise PlanningError("proposal belongs to a different Planning request")
    body = proposal.body
    profile_criterion_ids = tuple(
        criterion.id for criterion in policy.profile_acceptance_criteria
    )
    if proposal.schema_version >= 5:
        validate_planning_clarity(
            body,
            source_request=request.source_request,
            additional_user_inputs=additional_user_inputs,
            allowed_criterion_ids=profile_criterion_ids,
            require_current_decision_provenance=proposal.schema_version >= 8,
            allow_legacy_product_decision_links=proposal.schema_version < 8,
            allow_legacy_workflow_exemption=proposal.schema_version < 9,
            enforce_specialized_review_authority=proposal.schema_version >= 19,
            enforce_test_suite_writer_ownership=proposal.schema_version >= 23,
        )
    if policy.max_agents is not None and len(body.agents) > policy.max_agents:
        raise PlanningError(
            f"proposal has {len(body.agents)} Agents; policy permits "
            f"{policy.max_agents}"
        )
    if body.max_concurrency > policy.max_concurrency:
        raise PlanningError(
            f"proposal concurrency {body.max_concurrency} exceeds the policy "
            f"ceiling of {policy.max_concurrency}"
        )
    if (
        policy.max_iterations is not None
        and body.iteration_limit > policy.max_iterations
    ):
        raise PlanningError(
            f"proposal has {body.iteration_limit} iterations; policy permits "
            f"{policy.max_iterations}"
        )
    if (
        policy.budget.max_calls is not None
        and len(body.agents) > policy.budget.max_calls
    ):
        raise PlanningError("proposal Agent count exceeds the approved call budget")
    planned_calls = len(body.agents) * body.iteration_limit
    if policy.budget.max_calls is not None and planned_calls > policy.budget.max_calls:
        raise PlanningError(
            f"proposal requires up to {planned_calls} planned Agent calls, but the "
            f"approved budget permits {policy.budget.max_calls}"
        )
    profile_criterion_id_set = set(profile_criterion_ids)
    proposed_criterion_ids = {criterion.id for criterion in body.acceptance_criteria}
    collisions = profile_criterion_id_set & proposed_criterion_ids
    if collisions:
        raise PlanningError(
            "proposal repeats controller-owned profile criteria: "
            + ", ".join(sorted(collisions))
        )
    try:
        validate_task_criterion_references(
            body.tasks,
            proposed_criterion_ids | profile_criterion_id_set,
        )
    except _PlanningModelInvariantError as error:
        raise _PlanningContextInvariantError(error.invariant) from error
    except ValueError as error:
        raise PlanningError(str(error)) from error
    if policy.require_review_agent and not any(
        agent.capability is AgentCapability.REVIEW for agent in body.agents
    ):
        raise PlanningError(
            "this execution profile requires an independent review Agent"
        )
    review_count = sum(
        agent.capability is AgentCapability.REVIEW for agent in body.agents
    )
    if policy.max_review_agents is not None and review_count > policy.max_review_agents:
        raise PlanningError(
            f"proposal has {review_count} review Agents; this profile permits "
            f"{policy.max_review_agents}"
        )
    review_scope_by_agent: dict[str, tuple[str, ...]] = {}
    if proposal.schema_version >= 19:
        review_scope_by_agent, review_scope_invariants = (
            _resolve_review_scope_assignments(
                criteria=body.acceptance_criteria,
                definition=body.product_definition,
                agents=body.agents,
                profile_criterion_ids=profile_criterion_ids,
            )
        )
        if review_scope_invariants:
            raise _PlanningContextInvariantsError(review_scope_invariants)

    if proposal.schema_version >= 19:
        product_definition, decisions = _compile_team_topology_projection(body)
    else:
        product_definition, decisions = body.product_definition, body.decisions

    constraints = tuple(dict.fromkeys((*request.base_constraints, *body.constraints)))
    task_brief = TaskBrief(
        run_id=request.run_id,
        title=body.title,
        source_request=request.source_request,
        requirements=list(body.requirements),
        product_definition=product_definition,
        acceptance_criteria=[
            AcceptanceCriterion(
                id=item.id,
                description=item.description,
                verification=item.verification,
                review_boundaries=item.review_boundaries,
            )
            for item in body.acceptance_criteria
        ]
        + list(policy.profile_acceptance_criteria),
        constraints=list(constraints),
        assumptions=list(body.assumptions),
        open_questions=[],
        confirmed=True,
    )
    implementation_plan = AdaptiveImplementationPlan(
        schema_version=proposal.schema_version,
        run_id=request.run_id,
        team_id="adaptive_team",
        revision=proposal.revision,
        created_at=created_at,
        objective=body.objective,
        product_definition=product_definition,
        requirement_ids=body.requirement_ids,
        requirements=body.requirements,
        acceptance_criteria=body.acceptance_criteria,
        non_goals=body.non_goals,
        approach=body.approach,
        tasks=body.tasks,
        risks=body.risks,
        assumptions=body.assumptions,
        assumption_decision_ids=body.assumption_decision_ids,
        decisions=decisions,
    )

    routing_policy = policy.model_routing or ModelRoutingPolicy(
        mode=ModelRoutingMode.STRICT,
        profiles=(
            ModelProfile(
                id="default",
                model=request.model,
                capabilities=tuple(AgentCapability),
            ),
        ),
        default_profile_id="default",
    )
    if routing_policy.get_profile(routing_policy.default_profile_id).model != (
        request.model
    ):
        raise PlanningError(
            "Planning request model differs from the routing policy bootstrap model"
        )
    try:
        model_routes = resolve_model_route_plan(
            routing_policy,
            body.agents,
            agent_profile_overrides=proposal.model_profile_overrides,
        )
    except ModelRoutingError as error:
        raise PlanningError(str(error)) from error
    if proposal.schema_version >= 19:
        implementation_plan = implementation_plan.model_copy(
            update={
                "decisions": _compile_model_route_projection(
                    implementation_plan.decisions,
                    model_routes,
                )
            }
        )
    assignments = {
        assignment.agent_id: assignment for assignment in model_routes.assignments
    }

    agents = []
    timeout_resolutions = []
    for proposed in body.agents:
        if proposed.capability in {
            AgentCapability.IMPLEMENTATION,
            AgentCapability.INTEGRATION,
        }:
            responsibility, rationale = _compiled_writer_role(proposed, body.tasks)
        else:
            responsibility, rationale = proposed.responsibility, proposed.rationale
        timeout_policy = policy.capability_timeouts[proposed.capability]
        override = proposal.timeout_overrides_seconds.get(proposed.id)
        if timeout_policy.default_seconds == 0:
            if override is not None:
                raise PlanningError(
                    "product plans cannot override provider-activity liveness "
                    f"with a wall-clock timeout ({proposed.id})"
                )
            timeout_resolutions.append(
                AgentTimeoutResolution(
                    agent_id=proposed.id,
                    workload=proposed.workload,
                    default_seconds=0,
                    ceiling_seconds=0,
                    resolved_seconds=0,
                    source="provider_activity",
                )
            )
            agents.append(
                AgentSpec(
                    id=proposed.id,
                    label=proposed.label,
                    responsibility=responsibility,
                    rationale=rationale,
                    capability=proposed.capability,
                    specialization=proposed.specialization,
                    permission_profile=permission_for_capability(proposed.capability),
                    stage_id=proposed.stage_id,
                    dependencies=proposed.dependencies,
                    expected_output=expected_output_for_specialization(
                        proposed.specialization
                    ),
                    model_route_id=assignments[proposed.id].primary_route_id,
                    timeout_seconds=0,
                    workspace_scope=proposed.workspace_scope,
                )
            )
            continue

        review_scope = (
            tuple(task_brief.acceptance_criteria)
            if proposed.capability is AgentCapability.REVIEW
            and proposal.schema_version < 19
            else tuple(
                criterion
                for criterion in task_brief.acceptance_criteria
                if criterion.id in review_scope_by_agent.get(proposed.id, ())
            )
            if proposed.capability is AgentCapability.REVIEW
            else ()
        )
        scope_criterion_count = (
            len(review_scope) if proposed.capability is AgentCapability.REVIEW else None
        )
        scope_boundary_obligation_count = (
            sum(len(criterion.review_boundaries) for criterion in review_scope)
            if proposed.capability is AgentCapability.REVIEW
            else None
        )
        minimum_timeout = timeout_policy.default_seconds
        if scope_criterion_count is not None:
            minimum_timeout = timeout_policy.resolve(
                policy.review_scope_workload(
                    scope_criterion_count,
                    scope_boundary_obligation_count or 0,
                )
            )
        if override is not None and not (
            minimum_timeout <= override <= timeout_policy.ceiling_seconds
        ):
            raise PlanningError(
                f"Agent {proposed.id} timeout override {override}s is outside the "
                f"{proposed.capability.value} policy envelope of "
                f"{minimum_timeout}.."
                f"{timeout_policy.ceiling_seconds}s"
            )
        workload_timeout = timeout_policy.resolve(proposed.workload)
        policy_timeout = max(workload_timeout, minimum_timeout)
        resolved_timeout = policy_timeout if override is None else override
        resolution_source = (
            "user_override"
            if override is not None
            else "policy_scope_floor"
            if minimum_timeout > workload_timeout
            else "policy_workload"
        )
        timeout_resolutions.append(
            AgentTimeoutResolution(
                agent_id=proposed.id,
                workload=proposed.workload,
                default_seconds=timeout_policy.default_seconds,
                ceiling_seconds=timeout_policy.ceiling_seconds,
                minimum_seconds=minimum_timeout,
                scope_criterion_count=scope_criterion_count,
                scope_boundary_obligation_count=scope_boundary_obligation_count,
                resolved_seconds=resolved_timeout,
                source=resolution_source,
            )
        )
        agents.append(
            AgentSpec(
                id=proposed.id,
                label=proposed.label,
                responsibility=responsibility,
                rationale=rationale,
                capability=proposed.capability,
                specialization=proposed.specialization,
                permission_profile=permission_for_capability(proposed.capability),
                stage_id=proposed.stage_id,
                dependencies=proposed.dependencies,
                expected_output=expected_output_for_specialization(
                    proposed.specialization
                ),
                model_route_id=assignments[proposed.id].primary_route_id,
                timeout_seconds=resolved_timeout,
                workspace_scope=proposed.workspace_scope,
            )
        )
    team_plan = TeamPlan(
        plan_id=f"{request.run_id}-team-r{proposal.revision}",
        revision=proposal.revision,
        run_id=request.run_id,
        task_brief_sha256=canonical_model_sha256(task_brief),
        implementation_plan_sha256=canonical_model_sha256(implementation_plan),
        team_id="adaptive_team",
        origin=TeamPlanOrigin.ADAPTIVE_PLANNING,
        approval_source=PlanApprovalSource.USER,
        created_at=created_at,
        agents=tuple(agents),
        model_routes=model_routes,
        budget=policy.budget,
        run_deadline_seconds=policy.run_deadline_seconds,
        iteration_limit=body.iteration_limit,
        max_concurrency=body.max_concurrency,
        independent_review=True,
        revision_enabled=body.revision_enabled,
    )
    return PlanningPreview(
        destination=request.destination,
        execution_profile=request.execution_profile,
        execution_profile_constraints=request.base_constraints,
        planner_constraints=tuple(
            constraint
            for constraint in body.constraints
            if constraint not in request.base_constraints
        ),
        task_brief=task_brief,
        implementation_plan=implementation_plan,
        team_plan=team_plan,
        timeout_resolutions=tuple(timeout_resolutions),
        review_scope_by_agent=review_scope_by_agent,
    )


def apply_structured_edit(
    proposal: PlanningProposal,
    edit: StructuredPlanEdit,
    *,
    created_at: datetime,
) -> PlanningProposal:
    """Create one new proposal revision through a bounded safe edit."""

    body = proposal.body
    model_overrides = dict(proposal.model_profile_overrides)
    if edit.kind is StructuredEditKind.MAX_CONCURRENCY:
        assert isinstance(edit.value, int)
        body = body.model_copy(update={"max_concurrency": edit.value})
        description = f"Set maximum concurrency to {edit.value}."
    elif edit.kind is StructuredEditKind.ITERATION_LIMIT:
        assert isinstance(edit.value, int)
        body = body.model_copy(
            update={
                "iteration_limit": edit.value,
                "revision_enabled": edit.value > 1,
            }
        )
        description = f"Set iteration limit to {edit.value}."
    else:
        if edit.agent_id not in {agent.id for agent in body.agents}:
            raise PlanningError(f"unknown Agent for model edit: {edit.agent_id}")
        assert edit.agent_id is not None
        assert isinstance(edit.value, str)
        model_overrides[edit.agent_id] = edit.value
        description = f"Set {edit.agent_id} model profile to {edit.value}."
    body = PlanningProposalBody.model_validate(body.model_dump(mode="json"))
    return PlanningProposal(
        schema_version=proposal.schema_version,
        run_id=proposal.run_id,
        revision=proposal.revision + 1,
        created_at=created_at,
        source=PlanningProposalSource.STRUCTURED_EDIT,
        change_request=description,
        body=body,
        timeout_overrides_seconds=proposal.timeout_overrides_seconds,
        model_profile_overrides=model_overrides,
    )


def _render_model_pricing(route: ModelRoute) -> str:
    """Render one secret-free route price without inventing a zero estimate."""

    if route.input_cost_per_million_usd is None:
        return "not configured"
    return (
        f"${route.input_cost_per_million_usd} input / "
        f"${route.output_cost_per_million_usd} output per million tokens"
        + (
            "; cache pricing unknown"
            if route.cache_pricing is None
            else f"; cache ${route.cache_pricing.read_cost_per_million_usd} read / "
            f"${route.cache_pricing.write_cost_per_million_usd} write per million "
            f"({route.cache_pricing.source.value})"
        )
    )


def _style_planning_overview(lines: list[str], *, color: bool) -> str:
    """Apply a small semantic palette after content has been safely wrapped."""

    if not color:
        return "\n".join(lines)
    rendered: list[str] = []
    for line in lines:
        stripped = line.strip()
        code: str | None = None
        if line == "Planning overview":
            code = "1;36"
        elif stripped.endswith(":") and not stripped.startswith("-"):
            code = "1"
        elif stripped.startswith(
            ("Budget:", "Execution:", "Proposed implementation iterations:")
        ):
            code = "36"
        elif stripped.startswith(("Risk:", "Risks:")):
            code = "33"
        if code is not None:
            rendered.append(f"\x1b[{code}m{line}\x1b[0m")
        else:
            rendered.append(line)
    return "\n".join(rendered)


def _render_concise_planning_overview(
    preview: PlanningPreview,
    *,
    budget_usage: AgentBudgetUsage | None,
    include_fixed_policy: bool,
    visibility: Literal["compact", "standard"],
    color: bool,
) -> str:
    """Render the decisions a person needs without controller graph internals."""

    brief = preview.task_brief
    implementation = preview.implementation_plan
    plan = preview.team_plan
    definition = implementation.product_definition
    lines = ["Planning overview"]
    lines.extend(_render_prefixed_text("  Product: ", brief.title))
    if definition is not None:
        lines.extend(
            _render_prefixed_text(
                "  For: ",
                definition.target_users.statement,
            )
        )
        lines.extend(
            _render_prefixed_text(
                "  Main workflow: ",
                definition.primary_workflow.statement,
            )
        )
        lines.append(
            "  Delivery level: "
            + definition.delivery_maturity.level.value.replace("_", " ")
        )
    lines.extend(_render_prefixed_text("  Destination: ", preview.destination))

    if visibility == "standard":
        lines.append("  What the team will build:")
        for requirement in implementation.requirements:
            lines.extend(_render_prefixed_text("    - ", requirement))
        lines.append("  Acceptance checks:")
        for criterion in brief.acceptance_criteria:
            lines.extend(_render_prefixed_text("    - ", criterion.description))
        if implementation.non_goals:
            lines.append("  Outside this build:")
            for item in implementation.non_goals:
                lines.extend(_render_prefixed_text("    - ", item))
        decisions = tuple(
            decision
            for decision in implementation.decisions
            if decision.authority
            in {
                PlanningDecisionAuthority.USER,
                PlanningDecisionAuthority.PLANNER_PROPOSAL,
            }
        )
        if decisions or implementation.assumptions:
            lines.append("  Decisions and assumptions to approve:")
            for decision in decisions:
                lines.extend(_render_prefixed_text("    - ", decision.summary))
            for assumption in implementation.assumptions:
                lines.extend(_render_prefixed_text("    - Assumption: ", assumption))
        lines.append("  Team:")
        for agent in plan.agents:
            route = plan.model_routes.get_route(agent.model_route_id)
            permission = (
                "can edit the project"
                if agent.permission_profile is PermissionProfile.WORKSPACE_WRITE
                else "read-only"
            )
            lines.extend(
                _render_prefixed_text(
                    f"    - {agent.label} "
                    f"[{agent.specialization.value.replace('_', ' ')}]: ",
                    f"{agent.responsibility} ({permission}; {route.model})",
                )
            )
    else:
        lines.append(
            "  Scope: "
            f"{len(implementation.requirements)} requirement(s), "
            f"{len(brief.acceptance_criteria)} acceptance check(s), "
            f"{len(plan.agents)} Agent(s)"
        )

    waves = " → ".join(" + ".join(wave) for wave in plan.execution_waves())
    lines.append(f"  Execution: {waves}")
    lines.append(f"  Limits: up to {plan.max_concurrency} Agent(s) at once")
    lines.append(
        "  Proposed implementation iterations: "
        f"{plan.iteration_limit} "
        "(approve this count before execution; choose e to edit safe limits)"
    )
    budget = f"${plan.budget.max_estimated_cost_usd} task ceiling"
    if budget_usage is not None:
        budget += (
            f"; ${budget_usage.known_estimated_cost_usd:.6f} used in Planning; "
            f"${budget_usage.remaining_estimated_cost_usd(plan.budget):.6f} remaining"
        )
    lines.append(f"  Budget: {budget}")
    if implementation.risks:
        lines.append("  Risks:")
        for item in implementation.risks:
            lines.extend(_render_prefixed_text("    - ", item))
    else:
        lines.append("  Risks: none identified")

    if include_fixed_policy:
        lines.extend(
            (
                "  Fixed controller policy:",
                "    - isolate secrets and use least-privilege permissions",
                "    - preserve immutable evidence and fail closed",
                "    - clean up only resources proven to be SAT-owned",
                "    - deliver only a verified, accepted workspace",
            )
        )
        for item in preview.execution_profile_constraints:
            lines.extend(_render_prefixed_text("    - ", item))
    else:
        lines.append(
            "  Technical details: hidden; choose d to inspect the full task graph, "
            "bindings, routes, and evidence contract."
        )
        lines.append("  Fixed policy: hidden; choose f to inspect it.")
    return _style_planning_overview(lines, color=color)


def render_planning_overview(
    preview: PlanningPreview,
    *,
    budget_usage: AgentBudgetUsage | None = None,
    include_fixed_policy: bool = False,
    visibility: Literal["compact", "standard", "detailed"] = "detailed",
    color: bool = False,
) -> str:
    """Render task authority, with lossless fixed-policy details on request."""

    if visibility in {"compact", "standard"}:
        return _render_concise_planning_overview(
            preview,
            budget_usage=budget_usage,
            include_fixed_policy=include_fixed_policy,
            visibility="standard",
            color=color,
        )

    brief = preview.task_brief
    implementation = preview.implementation_plan
    plan = preview.team_plan
    used_boundaries = tuple(
        dict.fromkeys(
            boundary
            for criterion in brief.acceptance_criteria
            for boundary in criterion.review_boundaries
        )
    )
    requirement_pairs = (
        tuple(
            zip(
                implementation.requirement_ids,
                implementation.requirements,
                strict=True,
            )
        )
        if implementation.requirement_ids
        else tuple(
            (f"REQ_LEGACY_{index}", text)
            for index, text in enumerate(brief.requirements, start=1)
        )
    )
    lines = [
        "Planning overview",
        "  Task-specific plan (requires approval):",
        (
            "  Proposed implementation iterations: "
            f"{plan.iteration_limit} "
            "(approve this count before execution; choose e to edit safe limits)"
        ),
        "  Product definition and scope:",
    ]
    lines.extend(_render_prefixed_text("  Product: ", brief.title))
    lines.extend(_render_prefixed_text("  Request: ", brief.source_request))
    definition = implementation.product_definition
    if definition is None:
        lines.append("  Product depth: unavailable in legacy Planning evidence")
    else:
        lines.append("  Audience and killer workflow:")
        lines.extend(
            _render_prefixed_text(
                f"    - target users [{definition.target_users.disposition.value}]: ",
                definition.target_users.statement,
            )
        )
        lines.extend(
            _render_prefixed_text(
                "    - primary workflow "
                f"[{definition.primary_workflow.disposition.value}]: ",
                definition.primary_workflow.statement,
            )
        )
        lines.append(
            "    - delivery maturity: "
            + definition.delivery_maturity.level.value
            + f" [{definition.delivery_maturity.disposition.value}]"
        )
        lines.append("  Quality and delivery expectations:")
        for label, item in (
            ("usability", definition.usability_expectations),
            ("operations", definition.operational_expectations),
            ("delivery", definition.delivery_expectations),
        ):
            lines.extend(
                _render_prefixed_text(
                    f"    - {label} [{item.disposition.value}]: ",
                    item.statement,
                )
            )
        lines.append("  Product-definition effects:")
        for label, value in (
            ("architecture", definition.impact.architecture),
            ("team", definition.impact.team),
            ("cost", definition.impact.cost),
            ("delivery", definition.impact.delivery),
        ):
            lines.extend(_render_prefixed_text(f"    - {label}: ", value))

    lines.append("  Non-goals:")
    if implementation.non_goals:
        for item in implementation.non_goals:
            lines.extend(_render_prefixed_text("    - ", item))
    else:
        lines.append("    - unavailable in legacy Planning evidence")
    lines.extend(_render_prefixed_text("  Destination: ", preview.destination))
    lines.append("  Selected execution profile (controller-owned):")
    for item in preview.execution_profile:
        lines.extend(_render_prefixed_text("    - ", item))
    lines.append("  Requirements:")
    for requirement_id, description in requirement_pairs:
        canonical_description = strip_redundant_stable_id_prefix(
            description,
            requirement_id,
        )
        lines.extend(
            _render_prefixed_text(
                f"    - {requirement_id}: ",
                canonical_description,
            )
        )
    if include_fixed_policy and preview.execution_profile_constraints:
        lines.append("  Execution-profile constraints (controller-owned):")
        for item in preview.execution_profile_constraints:
            lines.extend(_render_prefixed_text("    - ", item))
    elif not include_fixed_policy:
        lines.append(
            "  Fixed policy details: hidden "
            f"({len(preview.execution_profile_constraints)} execution-profile "
            "constraints, 4 lifecycle safeguards, "
            f"{len(used_boundaries)} Review boundary definitions)."
        )
        lines.append(
            "    - Use review choice f to show them without revising the plan."
        )
    if preview.planner_constraints:
        lines.append("  Additional task constraints proposed by Planning:")
        for item in preview.planner_constraints:
            lines.extend(_render_prefixed_text("    - ", item))
    lines.append("  Decisions and assumptions:")
    decision_groups = (
        (
            PlanningDecisionAuthority.USER,
            "Additional user decisions resolved during clarification",
        ),
        (
            PlanningDecisionAuthority.PLANNER_PROPOSAL,
            "Planning recommendations requiring approval",
        ),
        (
            PlanningDecisionAuthority.AGENT_AUTONOMY,
            "Agent or Controller autonomy within the approved boundary",
        ),
    )
    for authority, label in decision_groups:
        records = tuple(
            decision
            for decision in implementation.decisions
            if decision.authority is authority
        )
        lines.append(f"    {label}:")
        if not records:
            lines.append(
                "      - none beyond the user-owned source request shown above"
                if authority is PlanningDecisionAuthority.USER
                else "      - none"
            )
        for decision in records:
            question_id = decision.resolved_question_id
            question = "" if question_id is None else f"; question={question_id}"
            direct_source = (
                ""
                if decision.provenance is None
                or decision.provenance.kind
                is not PlanningDecisionProvenanceKind.EXPLICIT_INPUT
                else f"; source={decision.provenance.source!r}"
            )
            lines.extend(
                _render_prefixed_text(
                    f"      - {decision.id} "
                    f"[{decision.category.value}{question}{direct_source}]: ",
                    f"{decision.summary} (why: {decision.rationale})",
                )
            )
    lines.append("    Assumptions:")
    if not implementation.assumptions:
        lines.append("      - none")
    if implementation.assumption_decision_ids:
        for assumption, decision_id in zip(
            implementation.assumptions,
            implementation.assumption_decision_ids,
            strict=True,
        ):
            lines.extend(_render_prefixed_text(f"      - {decision_id}: ", assumption))
    else:
        for item in implementation.assumptions:
            lines.extend(_render_prefixed_text("      - legacy/unowned: ", item))
    if include_fixed_policy:
        lines.extend(
            (
                "    Non-negotiable Controller policy:",
                "      - secret isolation and least-privilege permissions",
                "      - immutable evidence and fail-closed lifecycle transitions",
                "      - cleanup limited to resources proven to be SAT-owned",
                "      - only a verified accepted workspace may be delivered",
            )
        )
    lines.append("  Acceptance criteria:")
    for item in brief.acceptance_criteria:
        review_boundaries = (
            ", ".join(boundary.value for boundary in item.review_boundaries) or "none"
        )
        lines.extend(
            _render_prefixed_text(
                f"    - {item.id}: ",
                f"{item.description} (verify: {item.verification}; "
                f"Review boundaries: {review_boundaries})",
            )
        )
    if include_fixed_policy and used_boundaries:
        definitions = review_boundary_definition_map()
        lines.extend(
            (
                "  Review boundary definitions:",
                *(
                    f"    - {boundary.value}: {definitions[boundary.value]}"
                    for boundary in used_boundaries
                ),
            )
        )
    lines.append("  Requirement-to-evidence traceability:")
    if not implementation.acceptance_criteria:
        lines.append("    - unavailable in legacy Planning evidence")
    proposal_criteria = {item.id: item for item in implementation.acceptance_criteria}
    rendered_criterion_ids: set[str] = set()
    for requirement_id, _ in requirement_pairs:
        criteria = tuple(
            item
            for item in implementation.acceptance_criteria
            if requirement_id in item.requirement_ids
        )
        rendered_criterion_ids.update(item.id for item in criteria)
        lines.append(f"    - {requirement_id}")
        for criterion in criteria:
            writers = tuple(
                task
                for task in implementation.tasks
                if criterion.id in task.acceptance_criteria
                and plan.get_agent(task.owner_agent_id).capability
                in {AgentCapability.IMPLEMENTATION, AgentCapability.INTEGRATION}
            )
            writer_text = ", ".join(
                f"{task.id}->{task.owner_agent_id}" for task in writers
            )
            verifier_text = ", ".join(criterion.verification_agent_ids)
            lines.append(
                f"      - {criterion.id}: writers={writer_text}; "
                f"independent verification={verifier_text}"
            )
    if set(proposal_criteria) != rendered_criterion_ids:
        raise PlanningError("rendered traceability omitted a proposal criterion")
    lines.append("  Review acceptance strategy:")
    if not preview.review_scope_by_agent:
        lines.append("    - unavailable in legacy Planning evidence")
    else:
        for agent in plan.agents:
            if agent.id not in preview.review_scope_by_agent:
                continue
            contract = specialization_contract(agent.specialization)
            scope = ", ".join(preview.review_scope_by_agent[agent.id])
            lines.append(
                f"    - {agent.id} [{agent.specialization.value}; "
                f"authority={contract.acceptance_authority.value}]: {scope}"
            )
    lines.append("  Implementation approach:")
    for item in implementation.approach:
        lines.extend(_render_prefixed_text("    - ", item))
    lines.append("  Tasks:")
    for task in implementation.tasks:
        task_dependencies = ", ".join(task.dependencies) or "none"
        task_criteria = ", ".join(task.acceptance_criteria)
        task_owner = plan.get_agent(task.owner_agent_id)
        task_authority = (
            "workspace changes permitted within approved scope"
            if task_owner.permission_profile is PermissionProfile.WORKSPACE_WRITE
            else "read-only verification focus; no project changes permitted"
        )
        lines.extend(
            _render_prefixed_text(
                f"    - {task.id} -> {task.owner_agent_id}: ",
                task.description,
            )
        )
        lines.extend(
            (
                f"      authority: {task_authority}",
                f"      acceptance: {task_criteria}",
                f"      dependencies: {task_dependencies}",
            )
        )
    lines.append("  Runtime Agents:")
    resolutions = {
        resolution.agent_id: resolution for resolution in preview.timeout_resolutions
    }
    for agent in plan.agents:
        dependencies = ", ".join(agent.dependencies) or "none"
        route = plan.model_routes.get_route(agent.model_route_id)
        assignment = plan.model_routes.get_assignment(agent.id)
        fallback_routes = tuple(
            plan.model_routes.get_route(route_id)
            for route_id in assignment.fallback_route_ids
        )
        timeout = resolutions[agent.id]
        if timeout.source == "policy_workload":
            timeout_source = f"controller policy from {timeout.workload.value} workload"
        elif timeout.source == "policy_scope_floor":
            boundary_obligations = timeout.scope_boundary_obligation_count or 0
            work_units = (timeout.scope_criterion_count or 0) + boundary_obligations
            timeout_source = (
                "controller review-scope floor for "
                f"{timeout.scope_criterion_count} criteria + "
                f"{boundary_obligations} boundary obligations "
                f"({work_units} work units)"
            )
        elif timeout.source == "user_override":
            timeout_source = "user override"
        else:
            timeout_source = "provider activity"
        minimum_timeout = timeout.minimum_seconds or timeout.default_seconds
        time_boundary = (
            "      time boundary: provider activity liveness; "
            "no per-Agent wall-clock limit"
            if timeout.source == "provider_activity"
            else (
                f"      timeout: {agent.timeout_seconds} seconds ({timeout_source}; "
                f"allowed {minimum_timeout}..{timeout.ceiling_seconds})"
            )
        )
        inputs = (
            "approved TaskBrief and implementation plan"
            if not agent.dependencies
            else "durable outputs from " + ", ".join(agent.dependencies)
        )
        dependents = tuple(
            candidate.id
            for candidate in plan.agents
            if agent.id in candidate.dependencies
        )
        handoff = (
            "Controller terminal decision"
            if not dependents
            else "durable artifact to " + ", ".join(dependents)
        )
        lines.extend(
            _render_prefixed_text(
                f"    - {agent.id} (",
                agent.label + ")",
            )
        )
        lines.extend(
            _render_prefixed_text("      responsibility: ", agent.responsibility)
        )
        lines.extend(_render_prefixed_text("      why: ", agent.rationale))
        lines.extend(
            (
                f"      capability: {agent.capability.value}",
                f"      specialization: {agent.specialization.value}",
                "      acceptance authority: "
                f"{specialization_contract(agent.specialization).acceptance_authority.value}",
                f"      dependencies: {dependencies}",
                f"      permission: {agent.permission_profile.value}",
                f"      workspace: {agent.workspace_scope}",
                f"      inputs: {inputs}",
                f"      output: {agent.expected_output.value}",
                f"      handoff: {handoff}",
                f"      model: {route.model} (profile {route.id}; "
                f"{assignment.selection_source.value})",
            )
        )
        lines.extend(_render_prefixed_text("      model reason: ", assignment.reason))
        lines.extend(
            (
                "      authorized fallback profiles: "
                + (
                    ", ".join(
                        f"{fallback.id}: {fallback.model} "
                        f"(pricing: {_render_model_pricing(fallback)})"
                        for fallback in fallback_routes
                    )
                    if fallback_routes
                    else "none"
                ),
                f"      model pricing: {_render_model_pricing(route)}",
                "      cost authority: metered against shared task ceiling "
                f"${plan.budget.max_estimated_cost_usd}; no per-Agent cost cap",
                f"      workload: {timeout.workload.value}",
                time_boundary,
            )
        )
    waves = " -> ".join(" + ".join(wave) for wave in plan.execution_waves())
    lines.extend(
        (
            "  Controller limits:",
            f"    - execution order: {waves}",
            f"    - maximum parallel Agents: {plan.max_concurrency}",
            (
                "    - proposed implementation iterations: "
                f"{plan.iteration_limit} "
                "(user-approved before execution)"
            ),
            f"    - model routing: {plan.model_routes.mode.value}",
            "    - authorized model switches: "
            + (
                ", ".join(
                    condition.value
                    for condition in plan.model_routes.authorized_switch_conditions
                )
                if plan.model_routes.authorized_switch_conditions
                else "none"
            ),
            (
                f"    - model calls: {plan.budget.max_calls}"
                if plan.budget.max_calls is not None
                else "    - model calls: measured, not capped for this product task"
            ),
            (
                f"    - input tokens: {plan.budget.max_input_tokens}"
                if plan.budget.max_input_tokens is not None
                else "    - input tokens: measured for cost, not independently capped"
            ),
            (
                f"    - output tokens: {plan.budget.max_output_tokens}"
                if plan.budget.max_output_tokens is not None
                else "    - output tokens: measured for cost, not independently capped"
            ),
            (
                "    - cumulative Agent time: "
                f"{plan.budget.max_agent_duration_seconds} seconds"
                if plan.budget.max_agent_duration_seconds is not None
                else "    - cumulative Agent time: observed, not independently capped"
            ),
            f"    - estimated cost ceiling: ${plan.budget.max_estimated_cost_usd}",
            *(
                (
                    "    - recorded Planning spend: "
                    f"${budget_usage.known_estimated_cost_usd:.6f} estimated",
                    "    - recorded budget remaining before execution: "
                    f"${budget_usage.remaining_estimated_cost_usd(plan.budget):.6f}",
                )
                if budget_usage is not None
                else ()
            ),
            (
                "    - absolute billing cap: requires a provider-side spending "
                "or quota limit"
            ),
            (
                f"    - whole-run deadline: {plan.run_deadline_seconds} seconds"
                if plan.run_deadline_seconds is not None
                else "    - whole-run deadline: none"
            ),
            "    - independent downstream quality judgment: required",
        )
    )
    if implementation.risks:
        lines.append("  Risks:")
        for item in implementation.risks:
            lines.extend(_render_prefixed_text("    - ", item))
    else:
        lines.extend(("  Risks:", "    - none identified"))
    lines.extend(
        (
            "  Failure and delivery boundary:",
            "    - failed or cancelled work remains inspectable evidence and is "
            "not delivered",
            "    - only the Controller may accept evidence and publish the "
            "verified workspace",
            "    - destination mutation begins only after the approved-plan "
            "readiness checkpoint",
        )
    )
    return _style_planning_overview(lines, color=color)


def _fsync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def summarize_planning_failure_evidence(evidence_directory: Path) -> str | None:
    """Return a concise last correction diagnostic from saved Planning turns."""

    session_path = evidence_directory / "session.json"
    if (
        evidence_directory.is_symlink()
        or not evidence_directory.is_dir()
        or session_path.is_symlink()
        or not session_path.is_file()
    ):
        return None
    try:
        session = PlanningSession.model_validate_json(
            session_path.read_text(encoding="utf-8")
        )
    except (OSError, ValidationError, ValueError):
        return None
    if session.turn_count < 1:
        return None
    turn_path = evidence_directory / "turns" / f"{session.turn_count:03d}.json"
    if turn_path.is_symlink() or not turn_path.is_file():
        return None
    try:
        turn = PlanningTurn.model_validate_json(turn_path.read_text(encoding="utf-8"))
    except (OSError, ValidationError, ValueError):
        return None
    parts: list[str] = []
    if turn.semantic_correction_outcome is not None:
        parts.append(turn.semantic_correction_outcome.value)
    if turn.response_validation is not None:
        seen: set[str] = set()
        messages: list[str] = []
        for issue in turn.response_validation.issues:
            label = (
                issue.message
                if issue.invariant_id is None
                else f"{issue.invariant_id}: {issue.message}"
            )
            if label in seen:
                continue
            seen.add(label)
            messages.append(label)
            if len(messages) == 3:
                break
        if messages:
            parts.append("; ".join(messages))
    elif turn.validation_error is not None:
        parts.append(turn.validation_error)
    if not parts:
        return None
    summary = " | ".join(parts)
    return summary[:500]


class PlanningStore:
    """Write-once turns/proposals with an atomic, integrity-checked session index."""

    def __init__(self, root: Path) -> None:
        if not root.is_absolute():
            raise PlanningError("Planning store root must be absolute")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if root.is_symlink() or not root.is_dir():
            raise PlanningError("Planning store root must be a real directory")
        root.chmod(0o700)
        self.root = root

    def _directory(self, run_id: str) -> Path:
        if re.fullmatch(r"[a-z0-9][a-z0-9_-]*", run_id) is None:
            raise PlanningError("Planning run ID is invalid")
        return self.root / run_id

    @staticmethod
    def _indexed_files(directory: Path) -> set[int]:
        if not directory.exists():
            return set()
        if directory.is_symlink() or not directory.is_dir():
            raise PlanningIntegrityError(
                f"Planning evidence path is not a real directory: {directory}"
            )
        indexes: set[int] = set()
        for path in directory.iterdir():
            if path.is_symlink() or not path.is_file():
                raise PlanningIntegrityError(
                    f"Planning evidence entry is not a regular file: {path}"
                )
            match = re.fullmatch(r"([0-9]{3,})\.json", path.name)
            if match is None:
                raise PlanningIntegrityError(
                    f"unexpected Planning evidence file: {path.name}"
                )
            indexes.add(int(match.group(1)))
        return indexes

    def _write_once(self, destination: Path, model: BaseModel) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if destination.exists() or destination.is_symlink():
            raise PlanningIntegrityError(
                f"Planning evidence already exists: {destination}"
            )
        content = (json.dumps(model.model_dump(mode="json"), indent=2) + "\n").encode()
        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        _fsync_directory(destination.parent)

    def _write_session(self, session: PlanningSession) -> None:
        directory = self._directory(session.run_id)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        destination = directory / "session.json"
        if destination.is_symlink():
            raise PlanningIntegrityError("Planning session index cannot be a symlink")
        content = (
            json.dumps(session.model_dump(mode="json"), indent=2) + "\n"
        ).encode()
        temporary = directory / f".session.{uuid4().hex}.tmp"
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, destination)
            _fsync_directory(directory)
        finally:
            if temporary.exists():
                temporary.unlink()

    def create(self, request: PlanningRequest) -> PlanningSession:
        directory = self._directory(request.run_id)
        if directory.exists() or directory.is_symlink():
            raise PlanningIntegrityError(
                f"Planning session already exists: {request.run_id}"
            )
        directory.mkdir(parents=True, mode=0o700)
        self._write_once(directory / "request.json", request)
        session = PlanningSession(
            run_id=request.run_id,
            request_sha256=canonical_model_sha256(request),
            status=PlanningSessionStatus.AUTHORIZED,
            created_at=request.authorized_at,
            updated_at=request.authorized_at,
        )
        self._write_session(session)
        return session

    def load_request(self, run_id: str) -> PlanningRequest:
        path = self._directory(run_id) / "request.json"
        if path.is_symlink() or not path.is_file():
            raise PlanningIntegrityError("Planning request evidence is missing")
        request = PlanningRequest.model_validate_json(path.read_text(encoding="utf-8"))
        if request.run_id != run_id:
            raise PlanningIntegrityError("Planning request belongs to a different run")
        return request

    def load_session(self, run_id: str, *, verify: bool = True) -> PlanningSession:
        path = self._directory(run_id) / "session.json"
        if path.is_symlink() or not path.is_file():
            raise PlanningIntegrityError("Planning session index is missing")
        session = PlanningSession.model_validate_json(path.read_text(encoding="utf-8"))
        if session.run_id != run_id:
            raise PlanningIntegrityError("Planning session belongs to a different run")
        if canonical_model_sha256(self.load_request(run_id)) != session.request_sha256:
            raise PlanningIntegrityError("Planning request digest changed")
        if verify:
            turn_indexes = self._indexed_files(self._directory(run_id) / "turns")
            if turn_indexes != set(range(1, session.turn_count + 1)):
                raise PlanningIntegrityError(
                    "Planning turn files differ from the session anchor"
                )
            previous: str | None = None
            for sequence in range(1, session.turn_count + 1):
                turn = self.load_turn(run_id, sequence)
                if turn.previous_sha256 != previous:
                    raise PlanningIntegrityError("Planning turn hash chain is broken")
                previous = canonical_model_sha256(turn)
            if previous != session.turn_head_sha256:
                raise PlanningIntegrityError("Planning turn head digest changed")
            proposal_count = session.latest_proposal_revision or 0
            proposal_indexes = self._indexed_files(
                self._directory(run_id) / "proposals"
            )
            if proposal_indexes != set(range(1, proposal_count + 1)):
                raise PlanningIntegrityError(
                    "Planning proposal files differ from the session anchor"
                )
            for revision in range(1, proposal_count + 1):
                self.load_proposal(run_id, revision)
            approval_indexes = self._indexed_files(
                self._directory(run_id) / "approvals"
            )
            if session.approved_revision is not None:
                if approval_indexes != {session.approved_revision}:
                    raise PlanningIntegrityError(
                        "Planning approval files differ from the session anchor"
                    )
                self.load_approval(run_id, session.approved_revision)
            elif approval_indexes:
                raise PlanningIntegrityError(
                    "unapproved Planning session contains approval evidence"
                )
        return session

    def load_turn(self, run_id: str, sequence: int) -> PlanningTurn:
        path = self._directory(run_id) / "turns" / f"{sequence:03d}.json"
        if path.is_symlink() or not path.is_file():
            raise PlanningIntegrityError(f"Planning turn {sequence} is missing")
        turn = PlanningTurn.model_validate_json(path.read_text(encoding="utf-8"))
        if turn.run_id != run_id or turn.sequence != sequence:
            raise PlanningIntegrityError(
                "Planning turn context does not match its path"
            )
        return turn

    def load_user_revision_inputs(
        self, request: PlanningRequest, *, through_revision: int | None = None
    ) -> tuple[str, ...]:
        """Recover accepted user revisions from the verified, run-local history."""

        session = self.load_session(request.run_id)
        if canonical_model_sha256(request) != session.request_sha256:
            raise PlanningIntegrityError("Planning request differs from its session")
        inputs: list[str] = []
        previous_source_turn = 0
        latest = session.latest_proposal_revision or 0
        if through_revision is not None:
            latest = min(latest, through_revision)
        for revision in range(1, latest + 1):
            proposal = self.load_proposal(request.run_id, revision)
            if proposal.source is not PlanningProposalSource.MODEL:
                continue
            assert proposal.source_turn_sequence is not None
            source_sequence = proposal.source_turn_sequence
            if not previous_source_turn < source_sequence <= session.turn_count:
                raise PlanningIntegrityError("Planning proposal source order changed")
            self._validate_proposal_source(proposal)
            change_request = proposal.change_request
            if change_request is not None:
                if not any(
                    self.load_turn(request.run_id, sequence).user_message
                    == change_request
                    for sequence in range(previous_source_turn + 1, source_sequence + 1)
                ):
                    raise PlanningIntegrityError(
                        "Planning revision source does not match persisted user input"
                    )
                inputs.append(change_request)
            previous_source_turn = source_sequence
        return tuple(inputs)

    def append_turn(
        self,
        *,
        run_id: str,
        user_message: str,
        prompt: str,
        result: AgentExecutionResult,
        parsed_response: PlanningModelResponse | None,
        question_admission: PlanningQuestionAdmission | None,
        response_normalizations: tuple[str, ...],
        validation_error: str | None,
        now: datetime,
        response_validation: ResponseValidationDiagnostic | None = None,
        semantic_correction_request: SemanticCorrectionRequestEvidence | None = None,
        semantic_correction_outcome: SemanticCorrectionOutcome | None = None,
        estimated_cost_usd: Decimal | None = None,
        pricing_source: ModelMetadataSource | None = None,
        budget_usage: AgentBudgetUsage | None = None,
        budget_error: str | None = None,
        cost_record: ModelCallCostRecord | None = None,
        recovery_action: PlanningRecoveryAction | None = None,
    ) -> PlanningTurn:
        session = self.load_session(run_id)
        if session.status in {
            PlanningSessionStatus.APPROVED,
            PlanningSessionStatus.CANCELLED,
            PlanningSessionStatus.FAILED,
        }:
            raise PlanningError("terminal Planning session cannot accept another turn")
        sequence = session.turn_count + 1
        response_text = result.response_text
        usage = result.telemetry.usage
        turn = PlanningTurn(
            run_id=run_id,
            sequence=sequence,
            previous_sha256=session.turn_head_sha256,
            user_message=user_message,
            prompt=prompt,
            prompt_sha256=_digest_text(prompt),
            response_text=response_text,
            response_sha256=(
                None if response_text is None else _digest_text(response_text)
            ),
            submission_payload=(
                None
                if result.semantic_submission is None
                else result.semantic_submission.payload
            ),
            submission_evidence=result.submission_evidence,
            parsed_response=parsed_response,
            question_admission=question_admission,
            response_normalizations=response_normalizations,
            validation_error=validation_error,
            response_validation=response_validation,
            semantic_correction_request=semantic_correction_request,
            semantic_correction_outcome=semantic_correction_outcome,
            recovery_action=recovery_action,
            execution=PlanningExecutionEvidence(
                status=result.status,
                session_key=result.telemetry.session_key,
                started_at=result.telemetry.started_at,
                finished_at=result.telemetry.finished_at,
                duration_ms=result.telemetry.duration_ms,
                provider=result.telemetry.provider,
                model=result.telemetry.model,
                input_tokens=None if usage is None else usage.input_tokens,
                output_tokens=None if usage is None else usage.output_tokens,
                estimated_cost_usd=estimated_cost_usd,
                pricing_source=pricing_source,
                budget_usage=budget_usage,
                budget_error=budget_error,
                cost_record=cost_record,
                provider_liveness=result.telemetry.provider_liveness,
                tool_evidence_status=result.telemetry.tool_evidence_status,
                session_transcript_sha256=(result.telemetry.session_transcript_sha256),
                session_record_count=result.telemetry.session_record_count,
                tool_evidence_error=result.telemetry.tool_evidence_error,
                invocation_lifecycle=result.telemetry.invocation_lifecycle,
                runtime_rejection_evidence=(
                    RuntimeRejectionEvidence(
                        transcript_sha256=result.telemetry.session_transcript_sha256,
                        record_count=result.telemetry.session_record_count,
                        rejections=result.telemetry.runtime_rejections,
                    )
                    if result.telemetry.runtime_rejections
                    else None
                ),
                error=result.error,
            ),
        )
        self._write_once(
            self._directory(run_id) / "turns" / f"{sequence:03d}.json",
            turn,
        )
        self._write_session(
            session.model_copy(
                update={
                    "schema_version": PLANNING_SCHEMA_VERSION,
                    "status": (
                        PlanningSessionStatus.CANCELLED
                        if result.status is AgentExecutionStatus.INTERRUPTED
                        else PlanningSessionStatus.CLARIFYING
                        if result.status is AgentExecutionStatus.COMPLETED
                        # A failed turn stays open only when the Controller has
                        # already selected one bounded, persisted recovery action.
                        or recovery_action is not None
                        else PlanningSessionStatus.FAILED
                    ),
                    "updated_at": _utc(now),
                    "turn_count": sequence,
                    "turn_head_sha256": canonical_model_sha256(turn),
                }
            )
        )
        return turn

    def _validate_proposal_source(self, proposal: PlanningProposal) -> None:
        if proposal.source_turn_sequence is not None:
            turn = self.load_turn(proposal.run_id, proposal.source_turn_sequence)
            if (
                turn.parsed_response is None
                or turn.parsed_response.kind is not PlanningResponseKind.PROPOSAL
                or turn.parsed_response.proposal != proposal.body
            ):
                raise PlanningIntegrityError("proposal does not match its model turn")

    def append_proposal(self, proposal: PlanningProposal, *, now: datetime) -> None:
        session = self.load_session(proposal.run_id)
        expected = (session.latest_proposal_revision or 0) + 1
        if proposal.revision != expected:
            raise PlanningIntegrityError(
                f"proposal revision must be {expected}, got {proposal.revision}"
            )
        self._validate_proposal_source(proposal)
        self._write_once(
            self._directory(proposal.run_id)
            / "proposals"
            / f"{proposal.revision:03d}.json",
            proposal,
        )
        self._write_session(
            session.model_copy(
                update={
                    "status": PlanningSessionStatus.PROPOSED,
                    "updated_at": _utc(now),
                    "latest_proposal_revision": proposal.revision,
                }
            )
        )

    def load_proposal(self, run_id: str, revision: int) -> PlanningProposal:
        path = self._directory(run_id) / "proposals" / f"{revision:03d}.json"
        if path.is_symlink() or not path.is_file():
            raise PlanningIntegrityError(f"Planning proposal {revision} is missing")
        proposal = PlanningProposal.model_validate_json(
            path.read_text(encoding="utf-8")
        )
        if proposal.run_id != run_id or proposal.revision != revision:
            raise PlanningIntegrityError(
                "Planning proposal context does not match its path"
            )
        return proposal

    def approve(self, approval: PlanningApproval, *, now: datetime) -> None:
        session = self.load_session(approval.run_id)
        if session.status is not PlanningSessionStatus.PROPOSED:
            raise PlanningError("only a proposed Planning session can be approved")
        if approval.revision != session.latest_proposal_revision:
            raise PlanningIntegrityError("approval must bind the latest proposal")
        proposal = self.load_proposal(approval.run_id, approval.revision)
        if canonical_model_sha256(proposal) != approval.proposal_sha256:
            raise PlanningIntegrityError("approval proposal digest does not match")
        self._write_once(
            self._directory(approval.run_id)
            / "approvals"
            / f"{approval.revision:03d}.json",
            approval,
        )
        self._write_session(
            session.model_copy(
                update={
                    "status": PlanningSessionStatus.APPROVED,
                    "updated_at": _utc(now),
                    "approved_revision": approval.revision,
                }
            )
        )

    def load_approval(self, run_id: str, revision: int) -> PlanningApproval:
        path = self._directory(run_id) / "approvals" / f"{revision:03d}.json"
        if path.is_symlink() or not path.is_file():
            raise PlanningIntegrityError(f"Planning approval {revision} is missing")
        approval = PlanningApproval.model_validate_json(
            path.read_text(encoding="utf-8")
        )
        if approval.run_id != run_id or approval.revision != revision:
            raise PlanningIntegrityError(
                "Planning approval context does not match its path"
            )
        return approval

    def cancel(self, run_id: str, *, now: datetime) -> None:
        session = self.load_session(run_id)
        if session.status is PlanningSessionStatus.APPROVED:
            raise PlanningError("approved Planning session cannot be cancelled")
        self._write_session(
            session.model_copy(
                update={
                    "status": PlanningSessionStatus.CANCELLED,
                    "updated_at": _utc(now),
                }
            )
        )

    def fail(self, run_id: str, *, now: datetime) -> None:
        """Persist a terminal coordinator failure without rewriting its turns."""

        session = self.load_session(run_id)
        if session.status is PlanningSessionStatus.FAILED:
            return
        if session.status in {
            PlanningSessionStatus.APPROVED,
            PlanningSessionStatus.CANCELLED,
        }:
            raise PlanningError("terminal Planning session cannot be failed")
        self._write_session(
            session.model_copy(
                update={
                    "schema_version": PLANNING_SCHEMA_VERSION,
                    "status": PlanningSessionStatus.FAILED,
                    "updated_at": _utc(now),
                }
            )
        )

    def restore_proposed_revision(
        self,
        run_id: str,
        revision: int,
        *,
        now: datetime,
    ) -> None:
        """Restore the last valid proposal after a completed invalid revision."""

        session = self.load_session(run_id)
        if (
            session.status is PlanningSessionStatus.PROPOSED
            and session.latest_proposal_revision == revision
        ):
            return
        if session.status is not PlanningSessionStatus.CLARIFYING:
            raise PlanningError(
                "only a clarifying Planning session can restore a proposal"
            )
        if session.latest_proposal_revision != revision:
            raise PlanningIntegrityError(
                "Planning revision recovery does not match the latest proposal"
            )
        self.load_proposal(run_id, revision)
        self._write_session(
            session.model_copy(
                update={
                    "schema_version": PLANNING_SCHEMA_VERSION,
                    "status": PlanningSessionStatus.PROPOSED,
                    "updated_at": _utc(now),
                }
            )
        )


@dataclass(frozen=True)
class _Invocation:
    response: PlanningModelResponse
    turn: PlanningTurn

    def presented_question(self) -> PresentedPlanningQuestion:
        """Bind a model question to the Controller admission stored with its turn."""

        question = self.response.question
        admission = self.turn.question_admission
        if question is None or admission is None:
            raise PlanningIntegrityError(
                "Planning question is missing Controller admission evidence"
            )
        return PresentedPlanningQuestion.model_validate(
            {
                **question.model_dump(mode="json"),
                "admission": admission.model_dump(mode="json"),
            }
        )


@dataclass(frozen=True)
class PlanningRouteRuntime:
    """One authorized bootstrap route and its isolated execution boundary."""

    route_id: str
    model: str
    executor: AgentExecutor
    pricing: ModelPricing
    runtime_profile: ModelRuntimeProfile

    def __post_init__(self) -> None:
        if re.fullmatch(r"[a-z][a-z0-9_]*", self.route_id) is None:
            raise ValueError("Planning route ID is invalid")
        if self.pricing.model != self.model:
            raise ValueError("Planning route pricing belongs to another model")
        provider, separator, leaf = self.model.partition("/")
        if (
            not separator
            or not provider
            or not leaf
            or self.runtime_profile.provider_id != provider
        ):
            raise ValueError("Planning route runtime profile differs from its model")


class AdaptivePlanningCoordinator:
    """Run bounded dialogue while retaining approval and lifecycle authority."""

    def __init__(
        self,
        *,
        executor: AgentExecutor,
        store: PlanningStore,
        policy: PlanningPolicy,
        budget_ledger: AgentBudgetLedger | None = None,
        pricing: ModelPricing | None = None,
        route_id: str | None = None,
        runtime_profile: ModelRuntimeProfile | None = None,
        fallback_routes: tuple[PlanningRouteRuntime, ...] = (),
        provider_failure_fallback: bool = False,
        clock: Clock = _system_clock,
    ) -> None:
        if (budget_ledger is None) != (pricing is None):
            raise ValueError("Planning budget ledger and pricing belong together")
        if budget_ledger is not None and budget_ledger.budget != policy.budget:
            raise ValueError("Planning budget ledger does not match the policy")
        if (
            budget_ledger is not None
            and budget_ledger.budget.authority is BudgetAuthority.USER_TASK
            and route_id is None
        ):
            raise ValueError("User-task Planning requires an attributable model route")
        if fallback_routes and not provider_failure_fallback:
            raise ValueError(
                "Planning fallback routes require provider-failure authority"
            )
        if fallback_routes and (
            budget_ledger is None
            or pricing is None
            or route_id is None
            or runtime_profile is None
        ):
            raise ValueError(
                "Planning fallback routes require an attributable primary route"
            )
        route_ids = (() if route_id is None else (route_id,)) + tuple(
            route.route_id for route in fallback_routes
        )
        if len(route_ids) != len(set(route_ids)):
            raise ValueError("Planning route IDs must be unique")
        fallback_models = tuple(route.model for route in fallback_routes)
        if len(fallback_models) != len(set(fallback_models)):
            raise ValueError("Planning fallback models must be unique")
        self.executor = executor
        self.store = store
        self.policy = policy
        self.budget_ledger = budget_ledger
        self.pricing = pricing
        self.route_id = route_id
        self.runtime_profile = runtime_profile
        self.fallback_routes = fallback_routes
        self.provider_failure_fallback = provider_failure_fallback
        self._active_route_index = 0
        self.clock = clock

    def start(
        self,
        request: PlanningRequest,
        *,
        answer_question: QuestionAnswerer,
        activity_handler: PlanningActivityHandler | None = None,
    ) -> PlanningProposal | None:
        """Ask only high-value questions, then persist one validated proposal."""

        self.store.create(request)
        try:
            return self._start_dialogue(
                request,
                answer_question=answer_question,
                activity_handler=activity_handler,
            )
        except PlanningError:
            self.store.fail(request.run_id, now=self.clock())
            raise

    def _start_dialogue(
        self,
        request: PlanningRequest,
        *,
        answer_question: QuestionAnswerer,
        activity_handler: PlanningActivityHandler | None,
    ) -> PlanningProposal | None:
        transcript: list[dict[str, object]] = []
        user_message = request.source_request
        clarification_rounds = 0
        while True:
            invocation = self._invoke(
                request,
                user_message=user_message,
                transcript=transcript,
                current_proposal=None,
                activity_handler=activity_handler,
            )
            response = invocation.response
            if response.kind is PlanningResponseKind.PROPOSAL:
                assert response.proposal is not None
                proposal = PlanningProposal(
                    run_id=request.run_id,
                    revision=1,
                    created_at=_utc(self.clock()),
                    source=PlanningProposalSource.MODEL,
                    source_turn_sequence=invocation.turn.sequence,
                    body=response.proposal,
                )
                self._validate_preview(request, proposal)
                self.store.append_proposal(proposal, now=self.clock())
                return proposal
            assert response.question is not None
            if (
                self.policy.max_clarification_rounds is not None
                and clarification_rounds >= self.policy.max_clarification_rounds
            ):
                raise PlanningError("Planning exceeded its clarification-round limit")
            presented_question = invocation.presented_question()
            answer_value = answer_question(presented_question)
            if answer_value is None:
                self.store.cancel(request.run_id, now=self.clock())
                return None
            answer = _normalize_question_answer(
                presented_question,
                answer_value,
            )
            transcript.append(
                {
                    "question": response.question.model_dump(mode="json"),
                    "question_admission": presented_question.admission.model_dump(
                        mode="json"
                    ),
                    "answer": answer.text,
                    "selected_option_id": answer.selected_option_id,
                    "product_definition_values": [
                        item.model_dump(mode="json")
                        for item in answer.product_definition_values
                    ],
                }
            )
            user_message = answer.text
            clarification_rounds += 1

    def revise(
        self,
        request: PlanningRequest,
        proposal: PlanningProposal,
        change_request: str,
        *,
        answer_question: QuestionAnswerer,
        activity_handler: PlanningActivityHandler | None = None,
    ) -> PlanningProposal | None:
        """Use natural language to produce a complete replacement revision."""

        try:
            return self._revise_dialogue(
                request,
                proposal,
                change_request,
                answer_question=answer_question,
                activity_handler=activity_handler,
            )
        except PlanningError:
            session = self.store.load_session(request.run_id)
            if session.status is PlanningSessionStatus.CLARIFYING:
                self.store.restore_proposed_revision(
                    request.run_id,
                    proposal.revision,
                    now=self.clock(),
                )
            raise

    def _revise_dialogue(
        self,
        request: PlanningRequest,
        proposal: PlanningProposal,
        change_request: str,
        *,
        answer_question: QuestionAnswerer,
        activity_handler: PlanningActivityHandler | None,
    ) -> PlanningProposal | None:
        self._require_persisted_proposal(request, proposal)
        if (
            self.policy.max_proposal_revisions is not None
            and proposal.revision >= self.policy.max_proposal_revisions
        ):
            raise PlanningError("Planning reached its proposal-revision limit")
        change_request = _clean_text(change_request, label="proposal change request")
        transcript: list[dict[str, object]] = []
        user_message = change_request
        clarification_rounds = 0
        while True:
            invocation = self._invoke(
                request,
                user_message=user_message,
                transcript=transcript,
                current_proposal=proposal,
                change_request=change_request,
                activity_handler=activity_handler,
            )
            response = invocation.response
            if response.kind is PlanningResponseKind.PROPOSAL:
                assert response.proposal is not None
                revision = PlanningProposal(
                    run_id=request.run_id,
                    revision=proposal.revision + 1,
                    created_at=_utc(self.clock()),
                    source=PlanningProposalSource.MODEL,
                    source_turn_sequence=invocation.turn.sequence,
                    change_request=change_request,
                    body=response.proposal,
                )
                self._validate_preview(
                    request, revision, additional_user_inputs=(change_request,)
                )
                self.store.append_proposal(revision, now=self.clock())
                return revision
            assert response.question is not None
            if (
                self.policy.max_clarification_rounds is not None
                and clarification_rounds >= self.policy.max_clarification_rounds
            ):
                raise PlanningError("Planning revision exceeded its question limit")
            presented_question = invocation.presented_question()
            answer_value = answer_question(presented_question)
            if answer_value is None:
                self.store.cancel(request.run_id, now=self.clock())
                return None
            answer = _normalize_question_answer(
                presented_question,
                answer_value,
            )
            transcript.append(
                {
                    "question": response.question.model_dump(mode="json"),
                    "question_admission": presented_question.admission.model_dump(
                        mode="json"
                    ),
                    "answer": answer.text,
                    "selected_option_id": answer.selected_option_id,
                    "product_definition_values": [
                        item.model_dump(mode="json")
                        for item in answer.product_definition_values
                    ],
                }
            )
            user_message = answer.text
            clarification_rounds += 1

    def structured_edit(
        self,
        request: PlanningRequest,
        proposal: PlanningProposal,
        edit: StructuredPlanEdit,
    ) -> PlanningProposal:
        """Validate and persist one safe non-model proposal revision."""

        self._require_persisted_proposal(request, proposal)
        if (
            self.policy.max_proposal_revisions is not None
            and proposal.revision >= self.policy.max_proposal_revisions
        ):
            raise PlanningError("Planning reached its proposal-revision limit")
        revision = apply_structured_edit(proposal, edit, created_at=self.clock())
        self._validate_preview(request, revision)
        self.store.append_proposal(revision, now=self.clock())
        return revision

    def _require_persisted_proposal(
        self, request: PlanningRequest, proposal: PlanningProposal
    ) -> None:
        if proposal.run_id != request.run_id:
            raise PlanningIntegrityError(
                "proposal belongs to a different Planning request"
            )
        persisted = self.store.load_proposal(request.run_id, proposal.revision)
        if persisted != proposal:
            raise PlanningIntegrityError(
                "Planning proposal differs from its stored revision"
            )

    def preview(
        self,
        request: PlanningRequest,
        proposal: PlanningProposal,
        *,
        created_at: datetime | None = None,
    ) -> PlanningPreview:
        """Validate a stored revision against its complete user-input history."""

        self._require_persisted_proposal(request, proposal)
        return self._validate_preview(request, proposal, created_at=created_at)

    def approve(
        self,
        request: PlanningRequest,
        proposal: PlanningProposal,
    ) -> ApprovedPlanningResult:
        """Freeze the exact validated TeamPlan only after explicit user approval."""

        approved_at = _utc(self.clock())
        preview = self.preview(
            request,
            proposal,
            created_at=approved_at,
        )
        approval = PlanningApproval(
            run_id=request.run_id,
            revision=proposal.revision,
            approved_at=approved_at,
            confirmation="user_approved",
            proposal_sha256=canonical_model_sha256(proposal),
            task_brief_sha256=canonical_model_sha256(preview.task_brief),
            implementation_plan_sha256=canonical_model_sha256(
                preview.implementation_plan
            ),
            team_plan_sha256=canonical_model_sha256(preview.team_plan),
            timeout_resolutions=preview.timeout_resolutions,
        )
        self.store.approve(approval, now=approved_at)
        return ApprovedPlanningResult(
            task_brief=preview.task_brief,
            implementation_plan=preview.implementation_plan,
            team_plan=preview.team_plan,
            approval=approval,
        )

    def _validate_preview(
        self,
        request: PlanningRequest,
        proposal: PlanningProposal,
        *,
        additional_user_inputs: Collection[str] = (),
        created_at: datetime | None = None,
    ) -> PlanningPreview:
        try:
            return preview_adaptive_proposal(
                request,
                proposal,
                self.policy,
                created_at=proposal.created_at if created_at is None else created_at,
                additional_user_inputs=(
                    *self.store.load_user_revision_inputs(
                        request, through_revision=proposal.revision
                    ),
                    *additional_user_inputs,
                ),
            )
        except (_PlanningContextInvariantError, _PlanningContextInvariantsError):
            raise
        except _PlanningModelInvariantError as error:
            raise _PlanningContextInvariantError(error.invariant) from error
        except (ValueError, PlanningError) as error:
            raise PlanningError(f"proposed TeamPlan is invalid: {error}") from error

    @staticmethod
    def _question_contracts(
        transcript: list[dict[str, object]],
        current_proposal: PlanningProposal | None,
    ) -> dict[str, _PlanningQuestionContract]:
        """Recover every answered question contract without trusting prose."""

        contracts: dict[str, _PlanningQuestionContract] = {}
        if current_proposal is not None:
            dimensions_by_question: dict[str, list[ProductDefinitionDimension]] = {}
            values_by_question: dict[
                str,
                list[tuple[ProductDefinitionDimension, str]],
            ] = {}
            if current_proposal.body.product_definition is not None:
                for (
                    dimension,
                    item,
                ) in current_proposal.body.product_definition.dimensions():
                    if (
                        item.disposition
                        is ProductDefinitionDisposition.RESOLVED_QUESTION
                    ):
                        dimensions_by_question.setdefault(item.source, []).append(
                            dimension
                        )
                        value = (
                            current_proposal.body.product_definition.delivery_maturity.level.value.replace(
                                "_", " "
                            )
                            if dimension is ProductDefinitionDimension.DELIVERY_MATURITY
                            else item.statement
                        )
                        values_by_question.setdefault(item.source, []).append(
                            (dimension, value)
                        )
            for decision in current_proposal.body.decisions:
                question_id = decision.resolved_question_id
                if question_id is None:
                    continue
                contracts[question_id] = _PlanningQuestionContract(
                    category=decision.category,
                    owner=decision.authority,
                    product_definition_dimensions=tuple(
                        dimensions_by_question.get(question_id, ())
                    ),
                    approved_dimension_values=tuple(
                        values_by_question.get(question_id, ())
                    ),
                    required_decision_id=decision.id,
                )
        for entry in transcript:
            question = PlanningQuestion.model_validate(entry["question"])
            admission_payload = entry.get("question_admission")
            admission = (
                None
                if admission_payload is None
                else PlanningQuestionAdmission.model_validate(admission_payload)
            )
            answer = entry.get("answer")
            if not isinstance(answer, str) or not answer.strip():
                raise PlanningError(
                    "persisted Planning transcript has an invalid user answer"
                )
            answer_values_payload = entry.get("product_definition_values", ())
            if not isinstance(answer_values_payload, (list, tuple)):
                raise PlanningError(
                    "persisted Planning transcript has invalid product values"
                )
            answer_values = tuple(
                PlanningOptionValue.model_validate(item)
                for item in answer_values_payload
            )
            if any(
                item.dimension not in question.product_definition_dimensions
                for item in answer_values
            ):
                raise PlanningError(
                    "persisted Planning answer exceeds its question dimension scope"
                )
            if question.decision_category is None or question.decision_owner is None:
                raise PlanningError(
                    "persisted Planning transcript has an incomplete question contract"
                )
            if question.id in contracts:
                raise PlanningError(
                    f"Planning question ID was already used: {question.id}"
                )
            contracts[question.id] = _PlanningQuestionContract(
                category=question.decision_category,
                owner=question.decision_owner,
                product_definition_dimensions=(question.product_definition_dimensions),
                answer=answer,
                answer_dimension_values=tuple(
                    (item.dimension, item.value) for item in answer_values
                ),
                required_decision_id=(
                    None if admission is None else admission.controller_decision_id
                ),
            )
        return contracts

    def _invoke(
        self,
        request: PlanningRequest,
        *,
        user_message: str,
        transcript: list[dict[str, object]],
        current_proposal: PlanningProposal | None,
        change_request: str | None = None,
        activity_handler: PlanningActivityHandler | None = None,
    ) -> _Invocation:
        question_contracts = self._question_contracts(transcript, current_proposal)
        previous_user_revisions = self.store.load_user_revision_inputs(request)
        additional_user_inputs = (
            *previous_user_revisions,
            *(() if change_request is None else (change_request,)),
        )
        correction_plan: SemanticCorrectionPlan | None = None
        proposal_regeneration_diagnostic: ResponseValidationDiagnostic | None = None
        proposal_regenerations = 0
        clarification_recovery: _PlanningClarificationRecovery | None = None
        seen_correction_fingerprints: set[str] = set()
        semantic_corrections = 0
        maximum_attempts = (
            None
            if self.policy.response_repair_limit is None
            else self.policy.response_repair_limit + 1
        )
        attempt = 1
        evidence_recoveries = 0
        route_index = self._active_route_index
        if any(route.model == request.model for route in self.fallback_routes):
            raise PlanningError("Planning fallback route duplicates the primary model")
        while True:
            if route_index == 0:
                active_executor = self.executor
                active_model = request.model
                active_pricing = self.pricing
                active_route_id = self.route_id
                active_runtime_profile = self.runtime_profile
            else:
                active_route = self.fallback_routes[route_index - 1]
                active_executor = active_route.executor
                active_model = active_route.model
                active_pricing = active_route.pricing
                active_route_id = active_route.route_id
                active_runtime_profile = active_route.runtime_profile
            if active_pricing is not None and active_pricing.model != active_model:
                raise PlanningError("Planning route pricing differs from its model")
            base_response_schema = (
                _planning_response_schema()
                if clarification_recovery is None
                else _planning_question_response_schema(clarification_recovery)
            )
            response_schema = (
                base_response_schema
                if correction_plan is None
                else _planning_response_schema_for_correction(
                    correction_plan,
                    base_schema=base_response_schema,
                    profile_criterion_ids=tuple(
                        criterion.id
                        for criterion in self.policy.profile_acceptance_criteria
                    ),
                )
            )
            prompt = self._prompt(
                request,
                transcript=transcript,
                current_proposal=current_proposal,
                change_request=change_request,
                previous_user_revisions=previous_user_revisions,
                correction_plan=correction_plan,
                proposal_regeneration_diagnostic=proposal_regeneration_diagnostic,
                clarification_recovery=clarification_recovery,
                response_schema=response_schema,
            )
            regenerating_proposal = proposal_regeneration_diagnostic is not None
            proposal_regeneration_diagnostic = None
            submission_contract = AgentSubmissionContract.from_schema(
                (
                    response_schema
                    if correction_plan is None
                    else semantic_correction_schema(
                        correction_plan,
                        response_schema=response_schema,
                    )
                ),
                purpose=(
                    AgentSubmissionPurpose.PLANNING_RESPONSE
                    if correction_plan is None
                    else AgentSubmissionPurpose.SEMANTIC_CORRECTION
                ),
                transport_schema=(
                    _planning_regeneration_transport_schema(response_schema)
                    if regenerating_proposal
                    else None
                ),
            )
            # ``attempt`` restarts for each dialogue or revision. Persisted turn
            # order keeps every invocation isolated across correction, bounded
            # evidence recovery, and revision boundaries.
            session_generation = self.store.load_session(request.run_id).turn_count + 1
            execution_request = AgentExecutionRequest(
                run_id=request.run_id,
                team_id="adaptive_planning",
                iteration=1,
                role=AgentRole.CLARIFIER,
                expected_kind=ArtifactKind.CLARIFICATION_RECORD,
                prompt=prompt,
                timeout_seconds=self.policy.planning_timeout_seconds,
                model=active_model,
                thinking_level=openclaw_invocation_thinking_level(
                    active_runtime_profile or runtime_profile_for_model(active_model)
                ),
                submission_contract=submission_contract,
                session_generation=session_generation,
            )
            self._emit_activity(
                activity_handler,
                PlanningActivity(
                    kind=PlanningActivityKind.WAITING_MODEL,
                    attempt=attempt,
                    maximum_attempts=maximum_attempts,
                    model=active_model,
                ),
            )
            reservation = (
                None
                if self.budget_ledger is None
                else self.budget_ledger.reserve_call(
                    "clarifier",
                    run_id=request.run_id,
                    stage="planning",
                    attempt=attempt,
                    route_id=active_route_id,
                    pricing=active_pricing,
                )
            )

            def observe_execution_activity(
                execution_activity: AgentExecutionActivity,
                *,
                current_attempt: int = attempt,
                current_model: str = active_model,
            ) -> None:
                self._emit_execution_activity(
                    activity_handler,
                    execution_activity,
                    attempt=current_attempt,
                    maximum_attempts=maximum_attempts,
                    model=current_model,
                )

            execution_started_at = _utc(self.clock())
            execution_exception: BaseException | None = None
            try:
                result = active_executor.execute(
                    execution_request,
                    activity_handler=observe_execution_activity,
                )
            except BaseException as error:
                execution_exception = error
                result = execution_exception_result(
                    execution_request,
                    error,
                    started_at=execution_started_at,
                    finished_at=_utc(self.clock()),
                )
            self._emit_activity(
                activity_handler,
                PlanningActivity(
                    kind=PlanningActivityKind.RESPONSE_RECEIVED,
                    attempt=attempt,
                    maximum_attempts=maximum_attempts,
                    model=active_model,
                    duration_ms=result.telemetry.duration_ms,
                    execution_status=result.status,
                ),
            )
            parsed: PlanningModelResponse | None = None
            question_admission: PlanningQuestionAdmission | None = None
            response_normalizations: tuple[str, ...] = ()
            correction_binding_normalizations: tuple[str, ...] = ()
            validation_error: str | None = None
            response_validation: ResponseValidationDiagnostic | None = None
            correction_request = (
                None if correction_plan is None else correction_plan.evidence
            )
            current_correction_outcome = (
                None
                if correction_plan is None
                else SemanticCorrectionOutcome.NOT_EVALUATED
            )
            correction_applied = correction_plan is None
            next_correction_plan: SemanticCorrectionPlan | None = None
            next_clarification_recovery: _PlanningClarificationRecovery | None = None
            estimated_cost: Decimal | None = None
            budget_usage: AgentBudgetUsage | None = None
            budget_error: str | None = None
            cost_record: ModelCallCostRecord | None = None
            if self.budget_ledger is not None and reservation is not None:
                assert active_pricing is not None
                usage = result.telemetry.usage
                if (
                    usage is not None
                    and usage.input_tokens is not None
                    and usage.output_tokens is not None
                ):
                    estimated_cost = reservation.estimate_cost(
                        input_tokens=usage.input_tokens,
                        output_tokens=usage.output_tokens,
                        cache_usage=usage.cache_usage,
                    )
                try:
                    budget_usage = self.budget_ledger.complete_call(
                        reservation,
                        input_tokens=None if usage is None else usage.input_tokens,
                        output_tokens=None if usage is None else usage.output_tokens,
                        duration_ms=result.telemetry.duration_ms,
                        cache_usage=CacheTokenUsage()
                        if usage is None
                        else usage.cache_usage,
                    )
                except AgentBudgetExceeded as error:
                    budget_usage = error.usage
                    budget_error = str(error)
                cost_record = next(
                    record
                    for record in self.budget_ledger.call_records()
                    if record.sequence == reservation.sequence
                )
                estimated_cost = cost_record.cost_usd
                self._emit_activity(
                    activity_handler,
                    PlanningActivity(
                        kind=PlanningActivityKind.BUDGET_UPDATED,
                        attempt=attempt,
                        maximum_attempts=maximum_attempts,
                        model=active_model,
                        budget_usage=budget_usage,
                        budget_ceiling_usd=(
                            self.budget_ledger.budget.max_estimated_cost_usd
                        ),
                        pricing_source=active_pricing.pricing_source,
                    ),
                )
            if result.status is not AgentExecutionStatus.COMPLETED:
                validation_error = _safe_validation_detail(
                    result.error or f"Planning execution ended as {result.status.value}"
                )
            else:
                payload: dict[str, object] | None = None
                try:
                    semantic_submission = result.semantic_submission
                    if semantic_submission is None:
                        raise PlanningError(
                            "Planning execution omitted its required typed submission"
                        )
                    if (
                        semantic_submission.evidence.purpose
                        is not submission_contract.purpose
                        or semantic_submission.evidence.schema_sha256
                        != submission_contract.schema_sha256
                    ):
                        raise PlanningError(
                            "Planning typed submission differs from its invocation "
                            "contract"
                        )
                    payload = dict(semantic_submission.payload)
                    if correction_plan is not None:
                        application = apply_semantic_correction_with_evidence(
                            payload,
                            correction_plan,
                            response_schema=response_schema,
                        )
                        (
                            task_preserved_payload,
                            task_preservation_normalizations,
                        ) = _preserve_tasks_during_writer_coverage_correction(
                            application.payload,
                            correction_plan,
                        )
                        (
                            payload,
                            specialist_preservation_normalizations,
                        ) = _preserve_agents_during_missing_specialist_correction(
                            task_preserved_payload,
                            correction_plan,
                            profile_criterion_ids=(
                                criterion.id
                                for criterion in self.policy.profile_acceptance_criteria
                            ),
                        )
                        correction_binding_normalizations = (
                            *application.normalizations,
                            *task_preservation_normalizations,
                            *specialist_preservation_normalizations,
                        )
                        correction_applied = True
                    payload, initial_normalizations = (
                        _normalize_planning_response_payload(
                            payload,
                            profile_criterion_ids=(
                                criterion.id
                                for criterion in self.policy.profile_acceptance_criteria
                            ),
                            user_inputs=(
                                request.source_request,
                                *additional_user_inputs,
                            ),
                            question_answers={
                                question_id: contract.answer
                                for question_id, contract in question_contracts.items()
                                if contract.answer is not None
                            },
                            question_dimension_values={
                                question_id: dict(contract.answer_dimension_values)
                                for question_id, contract in question_contracts.items()
                                if contract.answer_dimension_values
                            },
                        )
                    )
                    normalization_list = [
                        *correction_binding_normalizations,
                        *initial_normalizations,
                    ]
                    response_normalizations = tuple(normalization_list)
                    _validate_current_planning_response_wire(
                        payload,
                        response_schema=response_schema,
                    )
                    while True:
                        try:
                            parsed = PlanningModelResponse.model_validate(payload)
                            break
                        except ValidationError as error:
                            if any(
                                issue["loc"] and issue["loc"][0] == "question"
                                for issue in error.errors(
                                    include_url=False,
                                    include_context=False,
                                    include_input=False,
                                )
                            ):
                                raise
                            normalized, removed = (
                                deterministically_remove_forbidden_fields(
                                    payload,
                                    error,
                                )
                            )
                            if not removed:
                                raise
                            payload = normalized
                            normalization_list.extend(
                                f"removed schema-forbidden field {path}"
                                for path in removed
                            )
                            response_normalizations = tuple(normalization_list)
                    response_normalizations = tuple(normalization_list)
                    if (
                        clarification_recovery is not None
                        and parsed.kind is not PlanningResponseKind.QUESTION
                    ):
                        clarification_scope = (
                            clarification_recovery.dimension.value
                            if clarification_recovery.dimension is not None
                            else clarification_recovery.question_id
                            or clarification_recovery.decision_category.value
                        )
                        raise _planning_context_invariant(
                            "planning_required_clarification_response",
                            (
                                "Planning must ask the requested user-owned "
                                f"{clarification_scope} question "
                                "before returning a proposal"
                            ),
                            paths=("/",),
                            authority=ResponseIssueAuthority.CONTROLLER,
                        )
                    if parsed.kind is PlanningResponseKind.QUESTION:
                        assert parsed.question is not None
                        validate_question_admission(
                            parsed.question,
                            previous_question_ids=question_contracts,
                        )
                        question_admission = PlanningQuestionAdmission(
                            origin=(
                                PlanningQuestionOrigin.PLANNER_SUGGESTION
                                if clarification_recovery is None
                                else PlanningQuestionOrigin.CONTROLLER_REQUIREMENT
                            ),
                            product_definition_dimensions=(
                                parsed.question.product_definition_dimensions
                            ),
                            controller_invariant_ids=(
                                ()
                                if clarification_recovery is None
                                else clarification_recovery.invariant_ids
                            ),
                            controller_decision_id=(
                                None
                                if clarification_recovery is None
                                else clarification_recovery.decision_id
                            ),
                        )
                    else:
                        assert parsed.proposal is not None
                        validate_planning_clarity(
                            parsed.proposal,
                            source_request=request.source_request,
                            additional_user_inputs=additional_user_inputs,
                            question_contracts=question_contracts,
                            allowed_criterion_ids=(
                                criterion.id
                                for criterion in self.policy.profile_acceptance_criteria
                            ),
                            enforce_specialized_review_authority=True,
                            enforce_test_suite_writer_ownership=True,
                        )
                        candidate = PlanningProposal(
                            run_id=request.run_id,
                            revision=(
                                1
                                if current_proposal is None
                                else current_proposal.revision + 1
                            ),
                            created_at=_utc(self.clock()),
                            source=PlanningProposalSource.MODEL,
                            source_turn_sequence=1,
                            change_request=change_request,
                            body=parsed.proposal,
                        )
                        self._validate_preview(
                            request,
                            candidate,
                            additional_user_inputs=(
                                () if change_request is None else (change_request,)
                            ),
                        )
                except AgentArtifactResponseError as error:
                    validation_error = _safe_validation_detail(error)
                    response_validation = error.diagnostic
                    if correction_plan is not None:
                        current_correction_outcome = (
                            SemanticCorrectionOutcome.INVALID_SUBMISSION
                        )
                    parsed = None
                except ValidationError as error:
                    validation_error = _safe_validation_detail(error)
                    assert payload is not None
                    response_validation = _planning_validation_diagnostic(
                        error,
                        payload,
                    )
                    if correction_plan is not None and not correction_applied:
                        current_correction_outcome = (
                            SemanticCorrectionOutcome.INVALID_SUBMISSION
                        )
                    parsed = None
                except _PlanningContextInvariantsError as error:
                    validation_error = _safe_validation_detail(error)
                    if payload is not None:
                        response_validation = _planning_invariants_diagnostic(
                            payload,
                            error.invariants,
                        )
                    if correction_plan is not None and not correction_applied:
                        current_correction_outcome = (
                            SemanticCorrectionOutcome.INVALID_SUBMISSION
                        )
                    parsed = None
                except _PlanningContextInvariantError as error:
                    validation_error = _safe_validation_detail(error)
                    if payload is not None:
                        response_validation = _planning_invariant_diagnostic(
                            payload,
                            error.invariant,
                            authority=error.authority,
                            failure_class=error.failure_class,
                        )
                    if correction_plan is not None and not correction_applied:
                        current_correction_outcome = (
                            SemanticCorrectionOutcome.INVALID_SUBMISSION
                        )
                    parsed = None
                except _PlanningModelInvariantError as error:
                    validation_error = _safe_validation_detail(error)
                    if payload is not None:
                        response_validation = _planning_invariant_diagnostic(
                            payload,
                            error.invariant,
                        )
                    if correction_plan is not None and not correction_applied:
                        current_correction_outcome = (
                            SemanticCorrectionOutcome.INVALID_SUBMISSION
                        )
                    parsed = None
                except SemanticCorrectionSubmissionError as error:
                    validation_error = _safe_validation_detail(error)
                    response_validation = error.diagnostic
                    response_normalizations = error.normalizations
                    next_correction_plan = error.recovery_plan
                    current_correction_outcome = (
                        SemanticCorrectionOutcome.IMPROVED
                        if next_correction_plan is not None
                        else SemanticCorrectionOutcome.INVALID_SUBMISSION
                    )
                    parsed = None
                except (PlanningError, ValueError) as error:
                    validation_error = _safe_validation_detail(error)
                    if payload is not None:
                        response_validation = diagnostic_from_invariant(
                            payload,
                            failure_class=ResponseFailureClass.SEMANTIC_CONTEXT,
                            authority=ResponseIssueAuthority.CONTROLLER,
                            code="planning_context_unclassified",
                            invariant_id="planning_context_unclassified",
                            subjects=(),
                            message=validation_error,
                            paths=("/",),
                        )
                    else:
                        response_validation = diagnostic_from_transport(
                            result.response_text or "",
                            code="planning_typed_submission_missing",
                            message=validation_error,
                        )
                    if correction_plan is not None and not correction_applied:
                        current_correction_outcome = (
                            SemanticCorrectionOutcome.INVALID_SUBMISSION
                        )
                    parsed = None

                if parsed is None and response_validation is not None:
                    next_clarification_recovery = (
                        _clarification_recovery_from_diagnostic(
                            response_validation,
                            payload=payload,
                        )
                    )
                    if correction_plan is None:
                        if next_clarification_recovery is None and payload is not None:
                            next_correction_plan = _bind_planning_correction_candidates(
                                build_semantic_correction_plan(
                                    payload,
                                    response_validation,
                                )
                            )
                        seen_correction_fingerprints.add(
                            response_validation.fingerprint
                        )
                    elif correction_applied:
                        current_correction_outcome = correction_outcome(
                            correction_plan,
                            response_validation,
                            seen_fingerprints=frozenset(seen_correction_fingerprints),
                        )
                        if (
                            current_correction_outcome
                            is SemanticCorrectionOutcome.IMPROVED
                            and next_clarification_recovery is None
                            and payload is not None
                        ):
                            next_correction_plan = _bind_planning_correction_candidates(
                                build_semantic_correction_plan(
                                    payload,
                                    response_validation,
                                )
                            )
                            seen_correction_fingerprints.add(
                                response_validation.fingerprint
                            )
                elif parsed is not None and correction_plan is not None:
                    current_correction_outcome = SemanticCorrectionOutcome.ACCEPTED
            safe_unaccepted_submission = (
                result.semantic_submission is None
                and result.submission_evidence is not None
                and result.submission_evidence.diagnostic_code
                in RECOVERABLE_SUBMISSION_EVIDENCE_CODES
                and (
                    result.telemetry.invocation_lifecycle is None
                    or result.telemetry.invocation_lifecycle.shutdown.cleanup_completed
                )
            )
            fallback_scheduled = (
                execution_exception is None
                and result.status is AgentExecutionStatus.PROVIDER_FAILED
                and budget_error is None
                and safe_unaccepted_submission
                and self.provider_failure_fallback
                and route_index < len(self.fallback_routes)
            )
            evidence_recovery_scheduled = (
                execution_exception is None
                and result.status in RECOVERABLE_PLANNING_EXECUTION_STATUSES
                and budget_error is None
                and safe_unaccepted_submission
                and evidence_recoveries < SUBMISSION_EVIDENCE_RECOVERY_LIMIT
            )
            recovery_action = (
                PlanningRecoveryAction.FALLBACK_ROUTE
                if fallback_scheduled
                else PlanningRecoveryAction.SAME_ROUTE_RETRY
                if evidence_recovery_scheduled
                else None
            )
            turn = self.store.append_turn(
                run_id=request.run_id,
                user_message=user_message,
                prompt=prompt,
                result=result,
                parsed_response=parsed,
                question_admission=question_admission,
                response_normalizations=response_normalizations,
                validation_error=validation_error,
                response_validation=response_validation,
                semantic_correction_request=correction_request,
                semantic_correction_outcome=current_correction_outcome,
                now=self.clock(),
                estimated_cost_usd=estimated_cost,
                pricing_source=(
                    None if active_pricing is None else active_pricing.pricing_source
                ),
                budget_usage=budget_usage,
                budget_error=budget_error,
                cost_record=cost_record,
                recovery_action=recovery_action,
            )
            if execution_exception is not None:
                raise execution_exception
            if result.status is AgentExecutionStatus.INTERRUPTED:
                raise KeyboardInterrupt
            if result.status is not AgentExecutionStatus.COMPLETED:
                if fallback_scheduled:
                    next_route = self.fallback_routes[route_index]
                    route_index += 1
                    self._active_route_index = route_index
                    self._emit_activity(
                        activity_handler,
                        PlanningActivity(
                            kind=PlanningActivityKind.MODEL_ROUTE_SWITCHED,
                            attempt=attempt,
                            maximum_attempts=maximum_attempts,
                            model=next_route.model,
                        ),
                    )
                    attempt += 1
                    continue
                if evidence_recovery_scheduled:
                    # Nothing was accepted, so the identical request is reissued
                    # without consuming the semantic-correction budget. The failed
                    # invocation, its usage and its cost are already settled in the
                    # persisted turn above.
                    evidence_recoveries += 1
                    self._emit_activity(
                        activity_handler,
                        PlanningActivity(
                            kind=PlanningActivityKind.SUBMISSION_EVIDENCE_RECOVERY,
                            attempt=attempt,
                            maximum_attempts=maximum_attempts,
                            model=active_model,
                        ),
                    )
                    attempt += 1
                    continue
                raise PlanningError(result.error or "Planning invocation failed")
            if budget_error is not None:
                raise PlanningError(budget_error)
            if parsed is not None:
                self._emit_activity(
                    activity_handler,
                    PlanningActivity(
                        kind=PlanningActivityKind.RESPONSE_VALIDATED,
                        attempt=attempt,
                        maximum_attempts=maximum_attempts,
                        model=active_model,
                    ),
                )
                return _Invocation(response=parsed, turn=turn)
            if next_clarification_recovery is not None:
                correction_plan = None
                clarification_recovery = next_clarification_recovery
                self._emit_activity(
                    activity_handler,
                    PlanningActivity(
                        kind=PlanningActivityKind.CLARIFICATION_SCHEDULED,
                        attempt=attempt,
                        maximum_attempts=maximum_attempts,
                        model=active_model,
                        clarification_dimension=(next_clarification_recovery.dimension),
                        clarification_category=(
                            next_clarification_recovery.decision_category
                        ),
                    ),
                )
                attempt += 1
                continue
            correction_allowed = next_correction_plan is not None and (
                self.policy.response_repair_limit is None
                or semantic_corrections < self.policy.response_repair_limit
            )
            if not correction_allowed:
                if (
                    next_correction_plan is not None
                    and proposal_regenerations
                    and _requires_full_proposal_regeneration(next_correction_plan)
                ):
                    raise PlanningError(
                        "Planning proposal remains structurally invalid after one "
                        "complete regeneration; select a stronger Planning model "
                        "or simplify the request"
                    )
                raise PlanningError(
                    f"Planning response remained invalid: {validation_error}"
                )
            if _requires_full_proposal_regeneration(next_correction_plan):
                if proposal_regenerations:
                    raise PlanningError(
                        "Planning proposal remains structurally invalid after one "
                        "complete regeneration; select a stronger Planning model "
                        "or simplify the request"
                    )
                proposal_regenerations += 1
                semantic_corrections += 1
                proposal_regeneration_diagnostic = next_correction_plan.diagnostic
                correction_plan = None
                self._emit_activity(
                    activity_handler,
                    PlanningActivity(
                        kind=PlanningActivityKind.PROPOSAL_REGENERATION_SCHEDULED,
                        attempt=attempt,
                        maximum_attempts=maximum_attempts,
                        model=active_model,
                    ),
                )
                attempt += 1
                continue
            semantic_corrections += 1
            correction_plan = (
                require_all_semantic_correction_targets(next_correction_plan)
                if (
                    self.policy.response_repair_limit is not None
                    and semantic_corrections == self.policy.response_repair_limit
                )
                else next_correction_plan
            )
            self._emit_activity(
                activity_handler,
                PlanningActivity(
                    kind=PlanningActivityKind.CORRECTION_SCHEDULED,
                    attempt=attempt,
                    maximum_attempts=maximum_attempts,
                    model=active_model,
                    correction_reasons=_planning_correction_reasons(
                        correction_plan.diagnostic
                    ),
                ),
            )
            attempt += 1

    @staticmethod
    def _emit_activity(
        handler: PlanningActivityHandler | None,
        activity: PlanningActivity,
    ) -> None:
        if handler is None:
            return
        try:
            handler(activity)
        except Exception:
            # Ephemeral terminal rendering cannot change persisted Planning.
            return

    @classmethod
    def _emit_execution_activity(
        cls,
        handler: PlanningActivityHandler | None,
        activity: AgentExecutionActivity,
        *,
        attempt: int,
        maximum_attempts: int | None,
        model: str,
    ) -> None:
        kind = {
            AgentExecutionActivityKind.INVOCATION_LAUNCHED: (
                PlanningActivityKind.INVOCATION_LAUNCHED
            ),
            AgentExecutionActivityKind.INVOCATION_INITIALIZING: (
                PlanningActivityKind.INITIALIZING
            ),
            AgentExecutionActivityKind.INITIALIZATION_PROGRESS: (
                PlanningActivityKind.INITIALIZATION_PROGRESS
            ),
            AgentExecutionActivityKind.INITIALIZATION_LIVENESS_DEGRADED: (
                PlanningActivityKind.INITIALIZATION_LIVENESS_DEGRADED
            ),
            AgentExecutionActivityKind.INITIALIZATION_STALL_SUSPECTED: (
                PlanningActivityKind.INITIALIZATION_STALL_SUSPECTED
            ),
            AgentExecutionActivityKind.INITIALIZATION_STALL_RECOVERED: (
                PlanningActivityKind.INITIALIZATION_STALL_RECOVERED
            ),
            AgentExecutionActivityKind.INITIALIZATION_STALLED: (
                PlanningActivityKind.INITIALIZATION_STALLED
            ),
            AgentExecutionActivityKind.INVOCATION_PROVIDER_WAIT: (
                PlanningActivityKind.PROVIDER_WAIT
            ),
            AgentExecutionActivityKind.INVOCATION_TOOL_ACTIVE: (
                PlanningActivityKind.TOOL_ACTIVE
            ),
            AgentExecutionActivityKind.INVOCATION_FINALIZING_RESPONSE: (
                PlanningActivityKind.FINALIZING_RESPONSE
            ),
            AgentExecutionActivityKind.INVOCATION_STOPPING: (
                PlanningActivityKind.STOPPING
            ),
            AgentExecutionActivityKind.INVOCATION_COLLECTING_EVIDENCE: (
                PlanningActivityKind.COLLECTING_EVIDENCE
            ),
            AgentExecutionActivityKind.INVOCATION_STOPPED: (
                PlanningActivityKind.STOPPED
            ),
            AgentExecutionActivityKind.PROVIDER_STREAM: (
                PlanningActivityKind.PROVIDER_ACTIVITY
            ),
            AgentExecutionActivityKind.TOOL_STARTED: PlanningActivityKind.TOOL_STARTED,
            AgentExecutionActivityKind.TOOL_COMPLETED: (
                PlanningActivityKind.TOOL_COMPLETED
            ),
            AgentExecutionActivityKind.LIVENESS_DEGRADED: (
                PlanningActivityKind.LIVENESS_DEGRADED
            ),
            AgentExecutionActivityKind.STALL_SUSPECTED: (
                PlanningActivityKind.STALL_SUSPECTED
            ),
            AgentExecutionActivityKind.STALL_RECOVERED: (
                PlanningActivityKind.STALL_RECOVERED
            ),
            AgentExecutionActivityKind.PROVIDER_STALLED: (
                PlanningActivityKind.PROVIDER_STALLED
            ),
            AgentExecutionActivityKind.FINALIZATION_PROGRESS: (
                PlanningActivityKind.FINALIZATION_PROGRESS
            ),
            AgentExecutionActivityKind.FINALIZATION_STALL_SUSPECTED: (
                PlanningActivityKind.FINALIZATION_STALL_SUSPECTED
            ),
            AgentExecutionActivityKind.FINALIZATION_STALL_RECOVERED: (
                PlanningActivityKind.FINALIZATION_STALL_RECOVERED
            ),
            AgentExecutionActivityKind.RESPONSE_FINALIZATION_STALLED: (
                PlanningActivityKind.RESPONSE_FINALIZATION_STALLED
            ),
        }[activity.kind]
        cls._emit_activity(
            handler,
            PlanningActivity(
                kind=kind,
                attempt=attempt,
                maximum_attempts=maximum_attempts,
                model=model,
                duration_ms=activity.elapsed_ms,
                inactivity_ms=activity.inactivity_ms,
                silence_seconds=activity.silence_seconds,
                stall_grace_seconds=activity.stall_grace_seconds,
                policy_source=activity.policy_source,
                degradation_reason=activity.degradation_reason,
                invocation_phase=activity.invocation_phase,
                stop_reason=activity.stop_reason,
                initialization_checkpoint=activity.initialization_checkpoint,
                shutdown_grace_seconds=activity.shutdown_grace_seconds,
                action=activity.action,
                tool_action_class=activity.tool_action_class,
                tool_target_class=activity.tool_target_class,
                tool_detail=activity.tool_detail,
                presentation=activity.presentation,
            ),
        )

    def _prompt(
        self,
        request: PlanningRequest,
        *,
        transcript: list[dict[str, object]],
        current_proposal: PlanningProposal | None,
        change_request: str | None,
        previous_user_revisions: tuple[str, ...],
        correction_plan: SemanticCorrectionPlan | None,
        proposal_regeneration_diagnostic: ResponseValidationDiagnostic | None,
        clarification_recovery: _PlanningClarificationRecovery | None,
        response_schema: dict[str, object],
    ) -> str:
        context = {
            "request": _planning_request_prompt_context(request),
            "dialogue": transcript,
            "current_proposal": (
                None
                if current_proposal is None
                else _planning_proposal_body_for_model(current_proposal.body)
            ),
            "change_request": change_request,
            "previous_user_revisions": previous_user_revisions,
            "required_clarification": (
                None
                if clarification_recovery is None
                else {
                    "question_id": clarification_recovery.question_id,
                    "decision_id": clarification_recovery.decision_id,
                    "decision_category": (
                        clarification_recovery.decision_category.value
                    ),
                    "invalid_model_decision_summary": (
                        clarification_recovery.decision_summary
                    ),
                    "invalid_model_decision_rationale": (
                        clarification_recovery.decision_rationale
                    ),
                    "product_definition_dimension": (
                        None
                        if clarification_recovery.dimension is None
                        else clarification_recovery.dimension.value
                    ),
                    "invariant_ids": list(clarification_recovery.invariant_ids),
                    "validation_messages": list(clarification_recovery.messages),
                    "instruction": (
                        (
                            "Return one question for exactly this user-owned product "
                            "dimension."
                            if clarification_recovery.dimension is not None
                            else (
                                "Return one question using the exact required question "
                                "ID and decision category. Because this is a product-"
                                "requirement decision, you may also declare at most "
                                "one "
                                "product_definition_dimension only when this same "
                                "question resolves it; if declared, every option must "
                                "carry that dimension's exact typed value. Otherwise "
                                "keep product_definition_dimensions and option values "
                                "empty."
                                if clarification_recovery.decision_id is not None
                                and clarification_recovery.decision_category
                                is PlanningDecisionCategory.PRODUCT_REQUIREMENT
                                else (
                                    "Return one question using the exact required "
                                    "question ID and decision category; keep "
                                    "product_definition_dimensions empty."
                                )
                            )
                        )
                        + " Do not return or repair a proposal in this invocation."
                    ),
                }
            ),
            "controller_policy": {
                "maximum_agents": self.policy.max_agents,
                "maximum_concurrency": self.policy.max_concurrency,
                "maximum_iterations": self.policy.max_iterations,
                "maximum_agent_calls": self.policy.budget.max_calls,
                "maximum_estimated_cost_usd": str(
                    self.policy.budget.max_estimated_cost_usd
                ),
                "run_deadline_seconds": self.policy.run_deadline_seconds,
                "maximum_review_agents": self.policy.max_review_agents,
                "profile_acceptance_criteria": [
                    criterion.model_dump(mode="json")
                    for criterion in self.policy.profile_acceptance_criteria
                ],
                "review_boundary_definitions": review_boundary_definition_map(),
                "requires_independent_review_agent": (self.policy.require_review_agent),
                "capability_timeout_profiles": {
                    capability.value: {
                        "routine_seconds": timeout.default_seconds,
                        "substantial_seconds": timeout.resolve(
                            AgentWorkload.SUBSTANTIAL
                        ),
                        "complex_seconds": timeout.ceiling_seconds,
                    }
                    for capability, timeout in self.policy.capability_timeouts.items()
                },
                "review_scope_timeout_floor": {
                    "work_unit_definition": (
                        "one unit per criterion plus one unit per explicit "
                        "Review boundary obligation"
                    ),
                    "routine_below_work_units": (
                        self.policy.review_substantial_work_unit_threshold
                    ),
                    "substantial_from_work_units": (
                        self.policy.review_substantial_work_unit_threshold
                    ),
                    "complex_from_work_units": (
                        self.policy.review_complex_work_unit_threshold
                    ),
                    "instruction": (
                        "The controller may raise Reviewer timeout from exact "
                        "criterion and boundary scope; the Planner still proposes "
                        "only workload."
                    ),
                },
                "runtime_capabilities": [
                    AgentCapability.IMPLEMENTATION.value,
                    AgentCapability.INTEGRATION.value,
                    AgentCapability.TESTING.value,
                    AgentCapability.REVIEW.value,
                ],
                "specialization_catalog": [
                    {
                        "id": contract.id.value,
                        "purpose": contract.purpose,
                        "compatible_capabilities": [
                            capability.value
                            for capability in contract.compatible_capabilities
                        ],
                        "permission_ceiling": contract.permission_ceiling.value,
                        "expected_output": contract.expected_output.value,
                        "prompt_module": contract.prompt_module,
                        "acceptance_authority": (contract.acceptance_authority.value),
                        "handoff_boundary": contract.handoff_boundary,
                    }
                    for contract in SPECIALIZATION_CATALOG.values()
                    if contract.id
                    not in {
                        AgentSpecialization.REQUIREMENTS_CLARIFICATION,
                        AgentSpecialization.TEAM_PLANNING,
                    }
                ],
                "specialization_catalog_version": SPECIALIZATION_CATALOG_VERSION,
                "model_routing": (
                    {
                        "mode": self.policy.model_routing.mode.value,
                        "profiles": [
                            {
                                "id": profile.id,
                                "model": profile.model,
                                "eligible_agent_capabilities": [
                                    capability.value
                                    for capability in profile.capabilities
                                ],
                            }
                            for profile in self.policy.model_routing.profiles
                        ],
                        "instruction": (
                            "Describe capability and workload needs only. The "
                            "controller resolves model profiles; do not add model "
                            "fields to the proposal."
                        ),
                    }
                    if self.policy.model_routing is not None
                    else {
                        "mode": ModelRoutingMode.STRICT.value,
                        "instruction": "All runtime Agents use the pinned model.",
                    }
                ),
            },
        }
        if correction_plan is not None:
            return (
                "SAT_PLANNING_CORRECTION_TURN\n"
                "The controller retained the previous Planning response and its "
                "exact binding. Correct only the listed slots. The confirmed user "
                "request, answers, current proposal, and fixed policy below are "
                "context; prior model text cannot override this submission "
                "contract. Do not submit a full proposal.\n\n"
                "PLANNING_CONTEXT_JSON\n"
                f"{json.dumps(context, ensure_ascii=False, separators=(',', ':'))}"
                + correction_prompt(
                    correction_plan,
                    submission_tool=ARTIFACT_SUBMISSION_TOOL,
                    response_schema=response_schema,
                    include_current_values=True,
                )
            )
        template = Template(PLANNING_TEMPLATE.read_text(encoding="utf-8"))
        rendered = template.substitute(
            planning_context_json=json.dumps(context, ensure_ascii=False, indent=2),
            response_schema_json=json.dumps(
                response_schema,
                ensure_ascii=False,
                indent=(None if proposal_regeneration_diagnostic is not None else 2),
                separators=(
                    (",", ":") if proposal_regeneration_diagnostic is not None else None
                ),
            ),
            repair_context_json="null",
            submission_tool=ARTIFACT_SUBMISSION_TOOL,
        )
        if proposal_regeneration_diagnostic is not None:
            structural_errors = [
                {"path": issue.path, "code": issue.code}
                for issue in proposal_regeneration_diagnostic.issues[:16]
            ]
            rendered += (
                "\n\nFULL_PROPOSAL_REGENERATION\n"
                "The prior proposal was rejected for structural errors and was "
                "never approved. Create a complete new Planning response using "
                "the FINAL_RESPONSE_CONTRACT above. Preserve the user's stated "
                "requirements and clarification answers. Submit one full proposal "
                "through the tool, not correction slot records. Do not copy invalid "
                "scalar or placeholder values from the rejected proposal. "
                "Before calling the tool, check that product_definition is an "
                "object and that requirements, acceptance_criteria, decisions, "
                "assumptions, agents, and tasks are arrays of objects. Integers, "
                "booleans, strings, and nulls are not proposal records. "
                "Representative rejected fields (path and validator code only):\n"
                f"{json.dumps(structural_errors, ensure_ascii=False)}\n"
            )
        return rendered


def _interactive_question_answerer(
    *,
    read: InputReader,
    write: OutputWriter,
    read_text: InputReader | None = None,
    color: bool = False,
    visibility: RunEventVisibility | str = RunEventVisibility.DETAILED,
) -> QuestionAnswerer:
    detailed = RunEventVisibility(visibility) is RunEventVisibility.DETAILED
    natural_text_reader = read if read_text is None else read_text
    dimension_prompts = {
        ProductDefinitionDimension.TARGET_USERS: (
            "Who will use or receive the result? Say when the audience is not "
            "material to this task."
        ),
        ProductDefinitionDimension.PRIMARY_WORKFLOW: (
            "What end-to-end activity should the result support?"
        ),
        ProductDefinitionDimension.DELIVERY_MATURITY: (
            "Should SAT target a throwaway prototype, usable local product, or "
            "releasable small product?"
        ),
        ProductDefinitionDimension.USABILITY_EXPECTATIONS: (
            "What usability outcome is material for this result?"
        ),
        ProductDefinitionDimension.OPERATIONAL_EXPECTATIONS: (
            "What operational behavior is material for this result?"
        ),
        ProductDefinitionDimension.DELIVERY_EXPECTATIONS: (
            "What must be included in the delivered result?"
        ),
    }

    def answer(
        question: PresentedPlanningQuestion,
    ) -> PlanningQuestionAnswer | None:
        admission = (
            question.admission
            if isinstance(question, PresentedPlanningQuestion)
            else PlanningQuestionAdmission(
                origin=PlanningQuestionOrigin.PLANNER_SUGGESTION,
                product_definition_dimensions=(question.product_definition_dimensions),
            )
        )
        write("")
        write(
            "\x1b[1;36mPlanning clarification\x1b[0m"
            if color
            else "Planning clarification"
        )
        write("  " + "─" * 58 if color else "  " + "-" * 58)
        assert question.decision_category is not None
        assert question.decision_owner is not None
        write(
            "Decision boundary: "
            + (
                f"{question.decision_category.value} / {question.decision_owner.value}"
                if detailed
                else question.decision_category.value.replace("_", " ")
                + " / your choice"
            )
        )
        if question.product_definition_dimensions:
            decision_scope = (
                ""
                if admission.controller_decision_id is None or not detailed
                else (
                    f"{question.decision_category.value} / "
                    f"{admission.controller_decision_id}; product definition: "
                )
            )
            write(
                "Decision scope: "
                + decision_scope
                + ", ".join(
                    dimension.value if detailed else dimension.value.replace("_", " ")
                    for dimension in question.product_definition_dimensions
                )
            )
        elif admission.controller_decision_id is not None and detailed:
            write(
                "Decision scope: "
                f"{question.decision_category.value} / "
                f"{admission.controller_decision_id}"
            )
        if admission.origin is PlanningQuestionOrigin.CONTROLLER_REQUIREMENT:
            write(
                "Question source: Controller validation requires this user-owned "
                "decision before the plan can be approved."
            )
            if detailed:
                write(
                    "Controller invariants: "
                    + ", ".join(admission.controller_invariant_ids)
                )
        else:
            write(
                "Question source: Planner-selected clarification for this task; "
                "it is not a universal SAT prerequisite."
            )
        if question.product_definition_dimensions:
            if len(question.product_definition_dimensions) == 1:
                write(
                    "Decision prompt: "
                    + dimension_prompts[question.product_definition_dimensions[0]]
                )
            else:
                write(
                    "Decision prompt: Choose one complete set of values for only "
                    "the product fields listed in Decision scope."
                )
        else:
            write("")
            write(f"Planning question: {question.text}")
            write(f"Planner reason: {question.why}")
            write("Missing evidence:")
            for item in question.missing_evidence:
                write(f"  - {item}")
            write("What this can change:")
            for item in question.material_consequences:
                write(f"  - {item}")
        write("")
        for index, option in enumerate(question.options, start=1):

            def option_write(value: str) -> None:
                for line in _render_prefixed_text("", value):
                    write(f"\x1b[36m{line}\x1b[0m" if color else line)

            if question.product_definition_dimensions:
                values = "; ".join(
                    f"{item.dimension.value}: {item.value}"
                    for item in option.product_definition_values
                )
                option_write(f"  {index}. {values}")
            else:
                option_write(f"  {index}. {option.label} — {option.description}")
            write("")
        if question.product_definition_dimensions:
            write("  d. Show Planner wording and suggestion notes (advisory only)")
        write("  c. Custom answer")
        write("  x. Cancel")
        while True:
            choice = read("Choose an option or enter a custom answer: ").strip()
            if choice.casefold() in {"x", "cancel"}:
                return None
            if question.product_definition_dimensions and choice.casefold() in {
                "d",
                "details",
            }:
                write("Planner-authored advisory details (cannot expand scope):")
                write(f"  wording: {question.text}")
                write(f"  reason: {question.why}")
                write("  missing evidence claimed by Planner:")
                for item in question.missing_evidence:
                    write(f"    - {item}")
                write("  possible consequences claimed by Planner:")
                for item in question.material_consequences:
                    write(f"    - {item}")
                write("  suggestion notes:")
                for option in question.options:
                    write(f"    - {option.label}: {option.description}")
                continue
            if choice.casefold() in {"c", "custom"}:
                custom = natural_text_reader("Your answer: ").strip()
                if custom:
                    return PlanningQuestionAnswer(text=custom)
                write("Please enter a non-empty answer.")
                continue
            if choice.isdigit() and 1 <= int(choice) <= len(question.options):
                selected = question.options[int(choice) - 1]
                selected_text = (
                    "; ".join(
                        f"{item.dimension.value}: {item.value}"
                        for item in selected.product_definition_values
                    )
                    if selected.product_definition_values
                    else f"{selected.label}: {selected.description}"
                )
                return PlanningQuestionAnswer(
                    text=selected_text,
                    selected_option_id=selected.id,
                    product_definition_values=selected.product_definition_values,
                )
            if choice:
                return PlanningQuestionAnswer(text=choice)
            write("Please choose a suggestion, enter a custom answer, or cancel.")

    return answer


def _read_positive_integer(
    prompt: str,
    *,
    read: InputReader,
    write: OutputWriter,
) -> int | None:
    while True:
        value = read(prompt).strip()
        if value.casefold() in {"x", "cancel"}:
            return None
        if value.isdigit() and int(value) > 0:
            return int(value)
        write("Enter a positive integer, or x to return to the overview.")


def _read_structured_edit(
    proposal: PlanningProposal,
    *,
    model_routing: ModelRoutingPolicy | None,
    read: InputReader,
    write: OutputWriter,
) -> StructuredPlanEdit | None:
    allow_model_edit = model_routing is not None and len(model_routing.profiles) > 1
    write("")
    write("Safe plan edits")
    write("  1. Maximum parallel Agents")
    write("  2. Implementation iteration limit")
    if allow_model_edit:
        write("  3. One Agent model profile")
    write("  x. Return to overview")
    while True:
        choice = read("Edit: ").strip().casefold()
        if choice in {"x", "cancel"}:
            return None
        if choice == "1":
            value = _read_positive_integer(
                "Maximum parallel Agents: ", read=read, write=write
            )
            return (
                None
                if value is None
                else StructuredPlanEdit(
                    kind=StructuredEditKind.MAX_CONCURRENCY,
                    value=value,
                )
            )
        if choice == "2":
            value = _read_positive_integer(
                "Implementation iterations: ", read=read, write=write
            )
            return (
                None
                if value is None
                else StructuredPlanEdit(
                    kind=StructuredEditKind.ITERATION_LIMIT,
                    value=value,
                )
            )
        if choice == "3" and allow_model_edit:
            assert model_routing is not None
            write("Runtime Agents:")
            for agent in proposal.body.agents:
                write(f"  - {agent.id}: {agent.capability.value}")
            agent_id = read("Agent ID: ").strip()
            if not agent_id:
                write("Agent ID must not be blank.")
                continue
            write("Configured model profiles:")
            for profile in model_routing.profiles:
                capabilities = ", ".join(
                    capability.value for capability in profile.capabilities
                )
                write(f"  - {profile.id}: {profile.model} ({capabilities})")
            profile_id = read("Model profile ID: ").strip()
            if not profile_id:
                write("Model profile ID must not be blank.")
                continue
            return StructuredPlanEdit(
                kind=StructuredEditKind.AGENT_MODEL,
                agent_id=agent_id,
                value=profile_id,
            )
        choices = "1, 2, 3, or x" if allow_model_edit else "1, 2, or x"
        write(f"Choose {choices}.")


def run_interactive_planning(
    coordinator: AdaptivePlanningCoordinator,
    request: PlanningRequest,
    *,
    read: InputReader = input,
    read_text: InputReader | None = None,
    write: OutputWriter = print,
    output: TextIO | None = None,
    progress_visibility: RunEventVisibility | str = RunEventVisibility.STANDARD,
    progress_display: TerminalProgressDisplay | str = TerminalProgressDisplay.AUTO,
    progress_color: TerminalColorMode | str = TerminalColorMode.AUTO,
    environment: Mapping[str, str] | None = None,
    is_terminal: bool | None = None,
    metrics: TerminalRunMetrics | None = None,
    visibility_handler: Callable[[str], None] | None = None,
) -> ApprovedPlanningResult | None:
    """Run Planning with one terminal owner and phase-appropriate commands."""

    from software_agent_team.planning_terminal import run_interactive_planning as run

    return run(
        coordinator,
        request,
        read=read,
        read_text=read_text,
        write=write,
        output=output,
        progress_visibility=progress_visibility,
        progress_display=progress_display,
        progress_color=progress_color,
        environment=environment,
        is_terminal=is_terminal,
        metrics=metrics,
        visibility_handler=visibility_handler,
    )


def _run_interactive_planning(
    coordinator: AdaptivePlanningCoordinator,
    request: PlanningRequest,
    *,
    read: InputReader = input,
    read_text: InputReader | None = None,
    write: OutputWriter = print,
    output: TextIO | None = None,
    progress_visibility: RunEventVisibility | str = RunEventVisibility.STANDARD,
    progress_display: TerminalProgressDisplay | str = TerminalProgressDisplay.AUTO,
    progress_color: TerminalColorMode | str = TerminalColorMode.AUTO,
    environment: Mapping[str, str] | None = None,
    is_terminal: bool | None = None,
    progress: TerminalPlanningProgress | None = None,
    activity_handler: PlanningActivityHandler | None = None,
    cancellation_requested: Callable[[], bool] | None = None,
    approval_guard: AbstractContextManager | None = None,
) -> ApprovedPlanningResult | None:
    """Run the user-facing clarification, overview, revision, and approval loop."""

    natural_text_reader = read if read_text is None else read_text
    progress = progress or TerminalPlanningProgress(
        write=write,
        output=output,
        visibility=progress_visibility,
        display=progress_display,
        color=progress_color,
        environment=environment,
        is_terminal=is_terminal,
    )
    answer_question = _interactive_question_answerer(
        read=read,
        read_text=natural_text_reader,
        write=write,
        color=progress.color_enabled,
        visibility=progress.visibility,
    )
    write("")
    write("Planning started. No runtime Agent has been created yet.")
    try:
        proposal = coordinator.start(
            request,
            answer_question=answer_question,
            activity_handler=activity_handler or progress,
        )
    finally:
        progress.close()
    if proposal is None:
        write("Planning cancelled; no runtime Agent was created.")
        return None

    show_fixed_policy = False
    show_technical_details = progress.visibility is RunEventVisibility.DETAILED
    while True:
        preview = coordinator.preview(request, proposal)
        write("")
        write(
            render_planning_overview(
                preview,
                budget_usage=(
                    None
                    if coordinator.budget_ledger is None
                    else coordinator.budget_ledger.snapshot()
                ),
                include_fixed_policy=show_fixed_policy,
                visibility=(
                    "detailed" if show_technical_details else progress.visibility.value
                ),
                color=progress.color_enabled,
            )
        )
        write("")
        write("  a. Approve and allow the controller to create this team")
        write("  r. Request changes in your own words")
        write("  e. Edit safe limits")
        write(
            "  d. "
            + ("Hide" if show_technical_details else "Show")
            + " technical plan details"
        )
        write(
            "  f. "
            + ("Hide" if show_fixed_policy else "Show")
            + " fixed policy details (no plan revision)"
        )
        write("  c. Cancel")
        choice = read("Review choice: ").strip().casefold()
        if choice in {"a", "approve"}:
            with approval_guard if approval_guard is not None else nullcontext():
                if cancellation_requested is not None and cancellation_requested():
                    raise KeyboardInterrupt
                approved = coordinator.approve(request, proposal)
            write(
                f"Plan revision {approved.approval.revision} approved. "
                "The controller may now create only the Agents shown above."
            )
            return approved
        if choice in {"d", "details"}:
            show_technical_details = not show_technical_details
            write(
                "Technical plan details are now "
                + ("shown." if show_technical_details else "hidden.")
            )
            continue
        if choice in {"c", "cancel"}:
            coordinator.store.cancel(request.run_id, now=coordinator.clock())
            write("Planning cancelled; no runtime Agent was created.")
            return None
        if choice in {"f", "fixed"}:
            show_fixed_policy = not show_fixed_policy
            write(
                "Fixed policy details are now "
                + ("shown." if show_fixed_policy else "hidden.")
                + " The proposal and model-call count are unchanged."
            )
            continue
        if choice in {"r", "revise"}:
            change = natural_text_reader("Describe the changes you want: ").strip()
            if not change:
                write("Change request must not be blank.")
                continue
            try:
                revised = coordinator.revise(
                    request,
                    proposal,
                    change,
                    answer_question=answer_question,
                    activity_handler=activity_handler or progress,
                )
            except PlanningError as error:
                session = coordinator.store.load_session(request.run_id)
                if session.status is PlanningSessionStatus.FAILED:
                    raise
                write(f"Plan was not changed: {error}")
                continue
            finally:
                progress.close()
            if revised is None:
                write("Planning cancelled; no runtime Agent was created.")
                return None
            proposal = revised
            continue
        if choice in {"e", "edit"}:
            try:
                edit = _read_structured_edit(
                    proposal,
                    model_routing=coordinator.policy.model_routing,
                    read=read,
                    write=write,
                )
                if edit is not None:
                    proposal = coordinator.structured_edit(request, proposal, edit)
            except (PlanningError, ValidationError, ValueError) as error:
                write(f"Plan was not changed: {_safe_validation_detail(error)}")
            continue
        write("Choose a, r, e, d, f, or c.")
