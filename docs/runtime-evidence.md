# Runtime, Evidence, and Safety Reference

This engineering reference describes how the implemented harness realizes the
decisions in [`VISION.md`](../VISION.md). `VISION.md` remains authoritative for
product and architecture decisions; the checked-in schemas, policies, and
controller code remain authoritative for executable contracts. This reference
owns the engineering explanation of runtime authority, response processing,
persisted evidence, integrity checks, and operator safety boundaries.

## Runtime Authority

The deterministic controller is the only workflow authority. It owns phase
ordering, iteration and resource budgets, artifact validation, Git evidence,
quality-gate evidence, decisions, and terminal reports. No Agent may advance
the lifecycle or declare its own work accepted.

OpenClaw owns model/provider integration, Agent sessions, tool exposure, and
the Agent sandbox. Agents own semantic work: planning, coding, evidence
analysis, and review. Persisted artifacts, rather than hidden chat history, are
the authoritative handoff boundary.

Every execution request and telemetry record now carries a run-scoped Agent ID
and controller-known capability. A fixed evaluation role is optional
compatibility metadata and must match that identity when present. Dynamic
requests bind the exact approved AgentSpec output contract, model route,
time authority, deterministic session key, and assigned task IDs;
mismatched response or telemetry context is rejected before it can become
evidence. Shared controller-owned assembly binds dynamic implementation, test,
and review semantics to verified facts, and the normal product launcher now
executes those requests through the general DAG scheduler.

The controller assembles every persisted phase artifact from two distinct
sources:

1. The Agent's validated semantic response body;
2. Controller-owned facts derived from the frozen run state and verified
   execution evidence.

Artifact identity and envelope fields, run/team/role context, Git snapshots
and changed files, fixed commands and their results, acceptance coverage, and
manual-review scope never depend on a model echoing known values.

The controller accepts an iteration only when all of the following agree:

1. Every approved implementation or integration Agent returns a semantic work
   summary. The controller verifies a clean descendant Git commit and exact
   changed-file set for each ordinary writer result. A downstream Integration
   Agent may instead produce an unchanged `WorkResult` only at an exact upstream
   writer commit, with a clean workspace, no unresolved issue or runtime
   rejection, an accepted typed submission, and complete tool evidence that
   includes a successful substantive operation. Historical asynchronous starts
   are permitted only when lifecycle counters prove that every started tool
   operation completed before the terminal response. The iteration requires all
   results, including that explicit zero-length segment, to form one commit chain.
2. Every approved Testing Agent analyzes the same supplied evidence, while the
   controller binds the actual commands, exit-derived status,
   command-to-criterion coverage, and blocker state into each `TestReport`. If
   a valid team intentionally has no Testing Agent, the controller persists
   that deterministic evidence under its own identity.
3. Every deterministic criterion passes. Criteria assigned to independent
   review remain explicitly `pending_review` in the Tester's criterion results,
   while the overall Tester status is `passed` when no deterministic failure
   or blocker exists.
4. Approved Review Agents evaluate their controller-supplied manual-review
   scopes on the same immutable commit. A Dynamic Reviewer must return exactly
   one `criterion_assessments` entry for every assigned criterion, including a
   concrete adversarial check, observable evidence, and `satisfied` or
   `blocked` status. Every semantic assessment also supplies at least one
   bounded fragment from an eligible Reviewer result or deterministic command
   output. The controller prefers exact text and permits only RFC JSON
   whitespace differences outside quoted strings for keyed JSON fragments. It
   enriches the persisted assessment with every protocol-eligible actual
   tool-call or command ID. For a satisfied direct probe, only framed child
   stdout and the terminal result are positive evidence; child stderr remains
   available for blocked counterexamples. Blocked assessments and blocking
   findings must cover the same
   criteria. A sole unscoped blocker is bound to otherwise-uncovered blocked
   criteria; multiple unscoped blockers remain invalid. The controller binds
   each Agent, commit, scope, and grounded
   references into an attributable
   `ReviewReport`; their combined scope must exactly cover the manual criteria
   and finding IDs must remain unique across the iteration.
5. The controller, not either Agent, resolves pending criteria to `passed` in
   the final report.

Generic deterministic gates do not prove arbitrary task semantics. For an
unqualified trust-boundary prohibition or safety guarantee, the Planning
prompt requires acceptance intent across all relevant input boundaries, the implementation
prompt requires focused boundary tests, and the Review prompt requires an
adversarial counterexample search. A Dynamic Reviewer may run bounded
foreground inspection or probe commands in its no-network sandbox against the
read-only source and temporary fixtures. Its assessment remains attributable
model evidence rather than a controller fact: a later concrete counterexample
still invalidates acceptance and must be preserved as a product defect. The
controller must never reinterpret a model's broad claim or self-authored test
as deterministic proof.
The exact project-command gate runs in a fresh executable committed-file copy.
The Review source is read-only and can contain ignored setup files from another
mount; its temporary mounts can prohibit executable files. Review treats a
failure caused only by those restrictions as an environment observation when
the clean-copy command gate passes. A failed gate or a product failure
reproduced independently of the Review mount remains blocking.

Reviewer severity and controller termination are separate concepts. Any
correctable implementation defect, including a failed acceptance gate or a
critical-impact product bug, produces `revise` while the iteration budget
allows it. Reviewer `fail` requires an explicit terminal reason proving that a
run safety or evidence-integrity boundary makes another Developer revision
unsafe.

Iteration limits belong to approved controller policy, not to an execution
Agent. The frozen Phase 1 evaluation uses two implementation iterations for
comparability. Adaptive Planning may propose one through three iterations; the
user sees and approves the exact limit before the controller creates the team.
The controller still stops on acceptance, repeated blockers without measurable
progress, no relevant Git change, safety or evidence failure, resource limits,
or iteration exhaustion.

## Artifact Boundary

The artifact layer is the reproducible interface between Agents and the
controller. The current implementation defines:

- `TaskBrief`;
- `PlanningRequest`, `PlanningTurn`, `PlanningProposal`, and `PlanningApproval`;
- `AdaptiveImplementationPlan`;
- `HandoffEnvelope`;
- `ArtifactReference`;
- `AgentExecutionRecord`;
- `TeamPlan`, `AgentSpec`, and `ModelRoutePlan` run authority;
- `RunEvent` append-only progress evidence;
- `ControlCommand` request and resolution history;
- Versioned Agent roles and fixed evaluation team definitions;
- `ImplementationPlan`;
- `WorkResult`;
- `TestReport`;
- `ReviewReport`;
- `SecurityAssessment` and `ExperienceAssessment` specialized Review artifacts;
- `IterationRecord`;
- `FinalReport`.

`src/software_agent_team/teams.py` owns run-scoped team authority and fixed
fixture compilation. `src/software_agent_team/artifacts.py` owns phase and
handoff artifacts. `src/software_agent_team/planning.py` owns pre-run Adaptive
Planning dialogue, proposal compilation, and approval evidence.
`src/software_agent_team/responses.py` owns the smaller semantic response
bodies and the explicit mapping of controller-owned fields for each artifact
kind. These are different boundaries, not duplicate persisted schemas.
`src/software_agent_team/response_corrections.py` owns typed validation
diagnostics, deterministic extra-field removal, the Controller-bound correction
slot plan, and the value-only correction submission. It does not own artifact
meaning or runtime authority.
`src/software_agent_team/assembly.py` is the shared binding layer that combines
those semantic bodies with controller-owned Git, command, identity, commit,
and review-scope facts for both fixed and task-defined teams.

Phase artifacts use canonical run-relative paths, write-once persistence, and
SHA-256 references. Structural schema validation is followed by contextual
validation against the frozen task brief and selected team before persistence.
The schemas exist independently of live Agent execution; an artifact is not
evidence of a real run until the controller assembles it from a validated
semantic response and verified controller inputs.

Agents do not author the persisted envelope. Artifact kind and schema version,
run/team/Agent/specialization/iteration context, timestamps, Git commits and changed files,
fixed commands and their exit-derived results, criterion coverage, blockers,
and review scope come from controller state. A model may redundantly return
these fields for compatibility, but the parser strips them, records which ones
were ignored, and never lets them override authoritative values. Missing or
incorrect controller-owned fields are therefore neither model-quality failures
nor reasons to spend a correction call. A controller/evidence-owned name placed
inside model-owned content is rejected rather than normalized away, so a model
cannot smuggle an authority-bearing ID through an extra field.

A blocking Review finding remains unresolved until a later independent Review
accepts the changed commit. If execution stops after a writer produced a new
commit but before that re-verification completes, `FinalReport` identifies the
iteration and commit where the finding was proved, identifies the newer commit,
and labels the state pending re-verification. It does not rewrite the old
finding as resolved or present its old observation as a fresh claim about the
new commit.

A non-blocking Review finding is an accepted residual issue, not revision
feedback. Review artifacts do not currently expose an explicit resolution
signal for that class of finding. The controller therefore carries every
observed non-blocking finding into every terminal `FinalReport`, across all
completed iterations, and collapses only exact repeated descriptions. A later
Review omitting the finding is not evidence that the underlying issue changed.

Reviewer evidence claims cross a separate grounding boundary. The response
schema requires each criterion assessment to supply only small bounded
observable result fragments. It forbids the model from supplying or predicting
a controller tool or command ID and does not ask it to echo a tool name,
outcome, exit code, arguments, or digest. Exact text is preferred. A fallback
comparison removes only RFC JSON whitespace outside quoted strings, and only
for a keyed JSON fragment; values, punctuation, ordering, and string content
remain exact. The fixed-fixture compatibility path searches the current
sanitized execution record. The adaptive path also searches controller-owned
deterministic command stdout/stderr from the same immutable iteration; during
a targeted correction, it may additionally search
integrity-checked attempts from the same Reviewer, role stage, immutable commit,
and invocation chain. The controller requires every fragment to occur in at
least one eligible output and binds every protocol-eligible
`(execution_attempt, tool-00N)` identity and/or `CHECK_*` command ID. A
satisfied direct probe uses only its completely framed child stdout and terminal
result; unframed or partial output and traceback source text in child stderr
cannot establish success. When a complete successful direct probe emits the same
fragment as an earlier failed probe, script write, or source display, the
successful child-stdout emission is bound while every failed call remains in
the execution record. Failed deterministic command evidence still cannot prove
`satisfied`. Repeated or overlapping
selectors are deterministically deduplicated. A report that is already
`revise`, contains an independently blocked assessment and blocking finding,
and has one additional positive assessment backed only by a failed or
protocol-ineligible result may be recovered without another model call. The
controller changes only that assessment to `blocked`, binds the same evidence
under blocked semantics, and adds a criterion-scoped evidence-gap finding. It
never applies this monotonic downgrade to `accept`, `fail`, a no-match selector,
or an otherwise-invalid blocker relationship. Evidence never crosses an
Agent, stage, iteration, commit, or correction chain. A no-match selector is a
typed evidence-grounding failure; multiple real matches are retained and do
not require the model to reword the claim.

The Review family has one Controller-owned kind registry. General Review,
security assessment, and experience assessment therefore share lifecycle,
handoff, iteration, and grounding rules without duplicating kind tests across
consumers. Their semantic outputs remain distinct: security entries record
threat surfaces, controls, and residual risks; experience entries record actor
workflows, outcomes, friction, recovery, and usability risks. The Controller
selects the response schema from the approved `AgentSpec.specialization`, binds
the resulting artifact to that same specialization in execution evidence, and
requires the union of specialist criterion references to equal the assigned
scope. A model cannot choose its own kind or convert a general Reviewer label
into specialist acceptance authority. If that union is invalid, the typed
diagnostic grants correction authority only to the specialist collection:
`surfaces` for a security assessment or `workflows` for an experience
assessment. Shared criterion assessments, findings, verdict, and summary stay
immutable. A specialist-scope defect exposed after an evidence-selector repair
is therefore a distinct targetable failure rather than an uncorrectable broad
Review error.

Before an adaptive Review invocation, the Controller also binds every model-owned
criterion reference in that response schema to the Reviewer's exact assigned
set. This applies to criterion assessments, findings, security surfaces, and
experience workflows. Each finding must name at least one assigned criterion.
The prompt and submission tool share this frozen schema, and a targeted
correction projects its replacement schema from the same contract. A Reviewer
therefore cannot turn an out-of-scope finding into an apparently valid repair by
retaining a foreign criterion ID or replacing the list with an empty one. The
post-application semantic validator remains the final fail-closed boundary for
scope coverage and blocker relationships.

The fixed evaluation Reviewer uses the legacy semantic response boundary.
Its prompt schema binds criterion assessments to the configured manual-review
scope, including an empty array when every acceptance criterion is covered by
deterministic checks. Evidence-backed findings may still identify defects in
any confirmed criterion. The Controller validates the final artifact against
the same manual scope; a generic response schema must not invite extra manual
assessments that the fixed run can never accept.

For current Planning evidence, the Controller compiles Review scopes from the
approved criterion graph. A criterion carrying all four Review boundaries must
name exactly one security-authority Reviewer. A criterion referenced by both
the primary workflow and usability expectations must name exactly one
experience-authority Reviewer; mixed security-and-experience claims are split
before approval. Remaining manual criteria resolve to an explicit Reviewer, the
unique general Reviewer, or the sole Reviewer. The overview records the resulting
non-overlapping mapping, and dynamic execution re-derives it from the approved
TaskBrief, implementation plan, TeamPlan, and actual manual-review set. A caller
cannot replace it with a different runtime mapping.

Current approval artifacts do not trust an independent prose copy of the team
topology. Raw Planning turns retain the model-authored ProductDefinition team and
cost impacts plus team-decision text as evidence, while the Controller compiles
their approved topology and execution-cost counterparts from the typed Agent
graph. Exact task-wide budget and settled-call accounting remain separate
Controller-owned evidence. It also rejects any
Review-owned task whose criterion IDs are not a subset of that Agent's compiled
Review scope, both before approval and when execution re-derives the contract.
These are model-owned consistency repairs; they never require a user revision
unless the user actually changes the underlying product requirement.

Execution records label this grounded Reviewer shape `semantic_body_v4`; other
current semantic bodies remain `semantic_body_v1`. `semantic_body_v2` and
`semantic_body_v3` remain valid historical evidence for the attempt-qualified
tool-only and deterministic-command grounding contracts, respectively.
`response_contract` continues to identify this semantic schema independently
of transport. Current dynamic execution records name `typed_submission_v2` as
`response_transport` and retain a content-free submission status,
invocation/schema binding digests, normalized tool-call ID, canonical outer
tool-arguments digest, and distinct inner semantic-object digest. Historical
`typed_submission_v1` records remain readable; in v1 the semantic object was
also the direct tool arguments. An accepted submission must bind the final
successful captured `sat_submit_artifact` call and both v2 digests.
Existing schema-v2 Review artifacts that predate attempt qualification or
command references serialize without invented fields, preserving their
canonical content and digests. Newly grounded references record actual
attempt-qualified tool IDs and command IDs explicitly. Version four also
persists controller-approved entry-boundary checks and their distinct grounded
evidence. Before the generic response model validates those nested checks, the
controller filters each criterion against the exact boundary scope frozen in
the TaskBrief. It records and removes model-authored checks outside that scope;
an empty approved scope therefore cannot fail because an extra check reused or
malformed evidence. Checks inside the approved scope are not repaired or
weakened: duplicate boundaries, repeated fragments, missing coverage, and
ineligible evidence remain typed model-owned failures.

## Semantic Response Boundary

Adaptive Planning and dynamic execution Agents deliver semantic values through
an invocation-bound `sat_submit_artifact` tool, not through assistant-message
framing. Before each call, the controller freezes the exact semantic response JSON
Schema, creates a fresh invocation binding, and starts the isolated OpenClaw process
with only owner-private paths and digests. The tool exposes one exact outer argument,
`artifact`, whose value is the semantic object. Dynamic work artifacts expose their exact
semantic schema inside that argument. Planning and targeted semantic corrections
initially expose an object-only inner transport schema. A complete proposal
regeneration instead exposes a type-only projection of the same semantic schema,
so scalar placeholders for proposal records can be rejected before submission
while Controller-owned semantic validation remains authoritative. Both retain
the exact semantic-schema digest in the private binding. On reviewed compatibility routes whose API otherwise permits a
plain assistant response, bootstrap Planning selects this exact named function at
the provider boundary. Its materialized OpenClaw agent policy exposes only that
submission tool, so unrelated session-history and workspace-reading tools cannot
substitute for correction context. SAT explicitly disables OpenClaw Tool Search and
Code Mode for these bound invocations: the submission tool must remain directly
declared in the provider request whenever a route selects it by name. Dynamic
Agents preserve the normal provider completion choice, allowing optional
work/evidence tools to converge before the bound terminal
submission. A missing submission never grants assistant text semantic authority.
For reasoning-capable Gemini routes, bootstrap Planning uses the reviewed
provider's declared output ceiling so reasoning does not consume the smaller
execution-Agent turn allowance before a full proposal and terminal tool call.
Execution Agents retain their configured 16,384-token invocation limit; all
calls still consume the same task-wide cost and time authorities. A provider
length stop without a bound submission remains an invalid response.
A write-capable tool-bearing turn may enter the bounded `upstream_incomplete`
continuation path; a zero-tool response and every unverifiable case remain terminal
protocol failures.
If pinned OpenClaw ends a route with the paired `LLM request timed out` /
`rawError=terminated` terminal and exhausted-route diagnostics after a nonzero
exit, SAT records `openclaw_model_stream_terminated` and a content-free provider
failure rather than a generic exit code. This identifies the observed stream
termination; it does not infer which network component closed the stream. With
no attributable submission attempt, completed process cleanup, and budget for
another call, the controller retries that same approved route at most once.
A writer's partial workspace must first pass identity, ancestry, and scope
inspection; changed work resumes in the same session under the controlled
continuation prompt. Every attempt keeps separate usage and lifecycle evidence.
The override is absent from non-generation model inspection, provider smoke, and
legacy text-compatibility configurations, where no invocation-bound submission tool
exists. This
separation ensures that valid JSON arguments reach Controller validation even when a
proposal contains a harmless extra field or a targetable semantic defect; OpenClaw
cannot discard the only payload before SAT records normalization or correction
evidence. The SAT-owned OpenClaw plugin verifies the transport-schema file under a
separate integrity digest, rejects any shape other than one object-valued `artifact`
argument, and unwraps exactly once. A successful call exclusively writes one private
envelope containing the inner semantic object, returns a structured receipt, and
terminates the Agent turn. After the process exits, the controller requires exactly
one successful final submission-tool call in the attributable session transcript.
It cross-checks the private envelope's invocation binding, semantic-schema digest,
exact external call, outer arguments digest, and inner semantic-object digest.
OpenClaw may normalize validated arguments between the model-authored session record
and plugin execution, so these are retained as two separate canonical digests. They
must be equal when no structured plugin receipt exists. A difference is accepted
only when the successful tool result contains the current protocol, schema,
invocation binding, and exact external call identity returned by the plugin that
wrote the envelope. A partial, malformed, stale, contradictory, or cross-call
receipt fails closed, as does a missing, duplicate, failed, non-final, unsafe,
direct-object, double-envelope, or unattributable submission. Diagnostic evidence
distinguishes protocol, binding, schema, call, receipt, and receipt-less argument
mismatches. The plugin neither writes the project workspace nor changes the Agent's
permission profile.

Visible assistant text is retained as raw execution evidence but has no
semantic authority for a typed Planning or runtime call. It may be empty,
explanatory, truncated, or malformed without replacing the tool arguments. The controller
still validates those submitted arguments against the semantic Pydantic model,
controller-owned identity, approved tasks and criteria, Git state, and evidence
rules before assembling an artifact. Thus typed transport removes presentation
framing as a source of semantic failure without weakening content validation.

The Planning prompt receives an explicit model-facing request projection: project
name, source request, execution profile, and base constraints. Run/session identity,
destination, selected route, authorization state, and authorization timestamp remain
Controller-owned and are not copied into model context. Besides reducing irrelevant
context, this prevents secret-key redaction rules in an execution adapter from
rewriting an authorization-shaped field and breaking exact prompt-to-session
attribution.

Only the legacy fixed-role compatibility path still uses a deterministic text
transport. On that compatibility boundary, the controller
accepts one unambiguous semantic JSON object in any of these forms:

- Raw JSON;
- One `json` code fence;
- JSON surrounded by presentation-only prose;
- One complete object followed by at most four redundant unmatched closing
  delimiters.

Text outside a single explicit JSON fence is discarded only when it contains no
other decodable JSON object and no other fence. The response contract requires
a top-level object, so a JSON argv array such as `["uv", "run", "pytest"]`
cannot compete with that object and is presentation data. An array containing
another decodable object is still rejected because the nested object is a real
candidate. Ordinary documentation notation such as `[project.scripts]`,
Python-style argv examples, or braces around non-JSON text likewise does not
create a competing object. The raw-object form rejects object delimiters or a
fence in surrounding prose while permitting contract-ineligible arrays. A
closing-delimiter suffix is discarded only after the decoder has already
recovered exactly one complete top-level object; raw transport output remains
immutable evidence. The parser never guesses between multiple objects.
Duplicate keys, multiple objects, multiple fences, non-standard constants, and
invalid semantic content remain invalid. A field that the authoritative schema
forbids may be removed deterministically only when its removal cannot grant or
hide controller/evidence authority; the execution record names every removal.

Compatibility transport may contain more than one visible payload when a
semantic answer is followed by an ancillary tool diagnostic. SAT retains the raw JSON
envelope and payload boundaries in telemetry, concatenates visible text in
order, and applies the object rules above to the combined presentation. It
therefore accepts one semantic object plus non-object diagnostic text but still
rejects two competing objects. Payload count alone is not a semantic verdict.

The pinned OpenClaw `agent` command does not expose a response-schema CLI flag
for a tool-using Agent. SAT therefore supplies the dynamic schema through its
isolated plugin tool and still performs authoritative semantic validation in
the controller. The optional `llm-task` tool validates a separate no-tools
nested model call and is never substituted for the final response of an Agent
that inspected or changed a workspace.

A targetable model-owned failure becomes a versioned, content-free diagnostic
with a validator-owned invariant ID, structured affected-entity subjects, and
exact model-owned JSON-pointer paths. Human-readable error text explains the
failure but never defines its identity. The controller retains the invalid
semantic object,
binds its canonical SHA-256 into persisted correction-request evidence, assigns
each exact path a short ordinal ID local to the current correction request, and
asks the model to submit only
order-independent `{slot_handle, replacement_value}` records—never the digest,
private path authority, or the complete object. Each model-visible slot includes
a self-contained projection of the target value's exact response schema plus the
validator-owned error constraints. Fresh Planning correction sessions also receive
each authorized slot's exact current value, with an absent-versus-null marker.
These prior model values are read-only, untrusted data; they add no tool, field,
or path authority. Retained fields remain Controller-owned, and replacements pass
the same binding, schema, atomic-relation, and complete-proposal validation.
The correction submission schema discriminates each record by its constant handle
and exact value schema; it is not an untyped `JsonValue` list with stricter prose
beside it. The private invocation binding and retained digest—not a model-copied
high-entropy identifier—bind the submission to the current response.
ProductDefinition validation reports
independent invalid dimensions together, and each complete dimension is the atomic
repair value so coupled disposition, source, statement, and downstream references
cannot be repaired as a misleading sequence of isolated scalar edits. The exact
provenance diagnostic distinguishes an invalid user quote from a valid source
whose `statement` still omits words or paraphrases. One final sentence period
is accepted when the quoted source has none; it does not alter attribution. A
remaining statement defect keeps the exact source and requires the same wording
under case and whitespace normalization; the targeted slot remains the complete
dimension so linked fields stay coherent. The exact
value schema also binds requirement, criterion, decision, Agent, and task references
to the canonical IDs retained in the base proposal whenever their defining
collection is immutable for that correction. Active profile-owned criterion IDs are
part of the criterion vocabulary. When the Controller authorizes an identity-owning
collection in the same correction, it deliberately does not freeze that vocabulary;
otherwise a valid new definition and its relations could not be submitted atomically.
Replacing the complete Planning acceptance-criterion collection therefore expands
one semantic-context correction to include every existing ProductDefinition
criterion reference and every task's criterion coverage. The correction requires
all of those value slots in one atomic submission. Per-slot schemas still constrain
their individual shapes, while the complete Planning validator checks that every
submitted reference resolves against the replacement criterion set. A correction
to one criterion field keeps the collection identity and unrelated relations
immutable.
For mandatory specialist Review ownership, that open vocabulary does not force
the model to synchronize a newly chosen Agent ID across independent slots. After
the corrected Agent graph is applied, the Controller projects a criterion to the
matching Reviewer only when exactly one Reviewer has the already-required
security or user-experience acceptance authority. It preserves known non-Review
verifiers and records the projection as a normalization; zero matches, multiple
matches, unknown IDs, and conflicting authorities remain invalid.
The exact
semantic correction schema requires a nonempty set of unique authorized handles
and bounds it by the current slot count. Controller validation may atomically apply
that subset to a copy while preserving omitted slots exactly; it then validates the
complete semantic object before any result can advance or publish.
If a Planning schema failure targets an entire requirement, criterion, decision,
task, or Agent record that has no valid record ID, sibling slots cannot safely
reconstruct its graph references. The Controller therefore collapses the diagnostic
to the proposal boundary. It requests one fresh full Planning response through the
ordinary response contract instead of asking for a whole proposal nested inside a
correction slot. This regeneration consumes the configured repair allowance and
cannot repeat; a second widespread schema failure ends with a clear terminal
diagnostic. The original rejected turn remains immutable, each invocation and
cost is settled, and no proposal advances without complete validation.
Both Planning and dynamic corrections use object-only capture inside the canonical
`artifact` argument before Controller validation. The shared submission-contract
factory owns this distinction. Value errors therefore return to the Controller's
typed diagnostic and improvement gate instead of entering an upstream tool-schema
retry loop. Capture acceptance proves provenance, not semantic acceptance.
The model cannot repeat or widen field authority.
The model calls the same submission tool once,
and assistant prose is again non-authoritative. The
Controller applies each value to its pre-authorized path on a copy, preserves
every unrelated field, and revalidates the compiled result. A writer's verified commit and snapshot
are frozen before correction and must remain unchanged. A missing user-owned
decision returns through the typed Planning-question path and never enters this
protocol. A sibling schema failure cannot mask a model-declared
`planner_recommendation` for user-owned target users, primary workflow, or delivery
maturity: the Controller preserves that authority boundary and requests the focused
user decision before repairing remaining model-owned fields. Transport failures,
unlocated errors, empty correction submissions,
invalid slot identity, repeated
invariant/subject fingerprints, and corrections that leave the same typed defect in place
stop rather than consuming a random full-response retry. JSON-pointer ancestry
alone does not identify the same defect: a newly exposed container relation may
be a different root cause. Correction convergence also follows a constraint
partial order: exposing a more specific declarative or semantic invariant after a
coarse schema defect can be improvement, but regressing a schema-valid or
semantically constrained slot to a coarser type or shape failure cannot be
improvement merely because its fingerprint changed. Planning relational validators emit their stable
identity and authority field directly rather than recovering either from error
prose; an unclassified relation fails closed instead of authorizing a broad
proposal replacement. Ordinary product flow may
continue after a correction only when the previous typed defects disappeared,
a distinct targetable defect remains, and the task USD/deadline authority
permits the next call. Every deterministic normalization is retained even when
later validation still fails. Controlled evaluations may intentionally freeze a
zero-or-one correction cap; each permitted invocation receives the frozen
per-invocation timeout.
Diagnostic schema v2 adds invariant and subject identity while retaining
readability, canonical serialization, and fingerprint semantics of schema-v1
evidence. The 64-field
protocol ceiling rejects an over-wide diagnostic as one invalid
submission instead of partially patching it; it is a schema-safety bound, not a
task, Agent, call, token, or cost budget.

Review evidence grounding follows the same rule at selector granularity. The
validator evaluates every independently locatable claim in the submitted report
before authorizing correction. An unmatched, failed-result, or ineligible
positive selector records its criterion as the stable subject and its exact
`criterion_assessments/.../tool_evidence/.../observable` leaf as model authority.
All such leaves within the protocol ceiling are offered together in one bounded
correction; unaffected assessments, boundary descriptions, findings, verdict,
and summary remain immutable. SAT derives up to a bounded number of exact candidate
fragments per leaf from eligible same-chain tool results and deterministic command
evidence, excluding failed positive proof and submission-tool output. Review
evidence catalogs contain at most 16 ranked choices per leaf and use compact JSON
presentation so multi-field correction stays within a usable prompt size. The correction
schema accepts only short request-local handles for those candidates. The model chooses the
semantic evidence; the Controller replaces the handle with exact bytes and records
the binding as a normalization. No eligible candidate means no evidence-selector
correction call. SAT does not ask the model to regenerate the assessment array and
does not infer a replacement fragment from explanatory prose.
Each approved boundary check carries exactly one fragment. A direct probe may
assert several properties before emitting that boundary's post-assertion marker;
the model cannot overfill boundary evidence with redundant selectors that make
an otherwise grounded report impractical to correct. The one-fragment limit
does not waive positive-output matching or cross-boundary distinctness.

An invalid candidate choice is a typed model-submission failure, not a
Controller exception. If an entirely catalog-backed submission has valid slot
identity/coverage and some valid candidate choices, the Controller stages those
exact bindings on a private copy and requests only the remaining invalid slots.
The pending slot set must strictly shrink; all-invalid selections, invalid
identity/coverage, or unvalidated free-form siblings cannot authorize another
call. Already bound slots are no longer model-editable. Staging does not publish
an artifact: the completed object must still pass full semantic and evidence
grounding checks before acceptance. Each invocation retains its submitted payload,
diagnostic, exact binding normalizations, cost, and next request's base digest.
Each targeted correction uses a new deterministic session generation. The
Controller carries the prior response digest, issue fingerprint, immutable
fields, candidate bindings, Agent identity, workspace, and route in the request
and persisted chain; the correction therefore never depends on an earlier
OpenClaw transcript remaining continuable after tool submission or context
compaction. Session reuse is reserved for a separately verified upstream tool
loop that ended before terminal submission.
Run-scoped sandbox cleanup accepts the base session and its canonical `-gN`
correction generations, but removal still requires an OpenClaw sandbox label and
a bind mount inside the exact SAT-owned state or run workspace. It does not infer
ownership from a session-like name alone.
The same correction authority serves Planning and runtime Agents; user stops,
USD/deadline authorization, and controlled-evaluation limits still take precedence.
Dynamic invocation admission checks the same durable user-stop authority before
every initial call, semantic correction, provider fallback, or upstream
continuation, before reserving another call. Stopping only the subprocesses that
happen to be alive cannot replace that admission check. Already admitted calls
remain best-effort interruptible and may be billable.
An unreachable Controller-owned pointer remains an internal fault rather than
being relabeled as model input.

If a model returns controller-owned fields, they are ignored and recorded in
the execution record. Missing or incorrect echoes such as `kind`, commit
hashes, test status, command lists, criterion identifiers, or review scope do
not trigger correction.

For an isolated OpenClaw invocation, SAT reads the pinned runtime's per-Agent
SQLite session store read-only. It verifies the direct file and directory
boundary, exact `session_nodes` key, `session_windows` ID and key, ordered
`transcript_events` sequence, and session header. The latest user record must
exactly match the current prompt, and attribution stops at the next user turn.
The transcript digest covers the bounded decompressed event sequence. The
pinned runtime may store an event as zstd instead of JSON text; SAT decodes
exactly one representation with bounded compressed size, output size, window,
and UTF-8/JSON validation. Invalid compressed frames, dual representations,
or discontinuous events fail closed; they cannot authorize a submission.
The old JSONL reader remains only for existing replay fixtures and historical
evidence. Remove it after those fixtures are migrated to the pinned SQLite
shape; new runtime invocations select SQLite whenever its Agent store exists.
Tool calls and results in the attributed segment must pair one-to-one by the
external call ID and tool name. SAT then assigns stable invocation-local IDs in
execution order and normalizes each result as terminal success, terminal failure,
or nonterminal deferred async work.
A deferred `exec` or `process` result must carry the pinned
runtime's complete, well-formed process-handle shape without terminal fields;
SAT validates that handle but leaves its raw identity in the private transcript.
Deferred evidence cannot prove a satisfied Review claim or act as a terminal
submission. A later paired `process` result and typed submission remain
independent evidence records. SAT hashes the external ID, canonical arguments,
complete result, and transcript, and retains only a bounded output excerpt. For
`exec`, it also records the direct executable token
while discarding the full command and any leading environment-assignment
values. Executable attribution skips complete leading shell-comment lines,
then lazily consumes only leading assignments and the first executable token;
hashes inside words or quoted tokens are not comment delimiters. It does not
require an unpersisted shell suffix to satisfy a second parser's complete-command
grammar. The complete canonical
argument object is still hashed and the actual result remains authoritative. An
unavailable, empty, NUL-containing, overlong, or unparseable executable prefix
is invalid. Size and record-count limits apply before parsing.

A complete session with zero tool calls is valid captured evidence, but it
cannot satisfy a citation by itself. A missing, substituted, incomplete,
malformed, or unpaired session is invalid runtime evidence and stops Review at
the safety boundary rather than spending a semantic correction. On the adaptive
path, a correction may reuse an earlier eligible attempt without repeating an
unchanged probe; every reference records the originating execution attempt.
Live progress uses a stricter projection than persisted Review evidence: the
session observer immediately reduces tool identity to an allow-listed tool class
and optional executable basename. Full commands, arguments, outputs, paths, and
unknown names never enter the activity object or terminal renderer.
Raw OpenClaw session rows are never copied into run artifacts; the sanitized
records, transcript SHA-256, and current-turn record count make the accepted
claim auditable without making raw session history a later replay dependency.

## Persisted Run Evidence

Local generated state is ignored by Git. Product runs use
`${XDG_STATE_HOME:-$HOME/.local/state}/software-agent-team/` as the parent;
controlled evaluations may select explicit roots. Beneath the selected roots,
the evidence follows this layout:

```text
planning/<run_id>/
├── request.json
├── session.json
├── turns/
│   └── <sequence>.json
├── proposals/
│   └── <revision>.json
└── approvals/
    └── <revision>.json

If product Planning fails before approval, the CLI prints this run directory
and a concise summary of the last correction or validation diagnostic. The
complete turn evidence remains in the private files above.

self-checks/<run_id>/
├── 0001-task_admission.json
└── 0002-plan_execution.json

runs/<run_id>/
├── task-brief.json
├── team-plan.json
├── run.json
├── events/
│   └── <sequence>.json
├── controls/
│   └── <command_id>/
│       ├── 000001.json
│       └── 000002.json
├── openclaw.runtime.json
├── runtime-preflight.json
├── implementation-plan.json
├── iterations/
│   └── <nn>/
│       ├── iteration-record.json
│       ├── agents/<agent_id>/
│       │   └── <typed-agent-artifact>.json
│       ├── commands/
│       │   ├── check_<name>.stdout.txt
│       │   └── check_<name>.stderr.txt
│       ├── executions/<stage>/
│       │   ├── <agent_id>-attempt-<nn>.json
│       │   ├── <agent_id>-attempt-<nn>.stdout.txt
│       │   └── <agent_id>-attempt-<nn>.stderr.txt
│       └── handoffs/<stage>/
│           └── <sequence>-<source>-to-<target>.json
├── final-report.json
└── final-report.md

workspaces/<run_id>/
└── detached self-contained Git clone and generated result
```

Artifact schema v12 carries lifecycle v5 initialization evidence. During
pre-readiness waiting, a bounded sampler compares only exact PID/group/start-time/UID
identities and monotonic CPU, fault, I/O, or complete process-topology changes.
Those observations renew the initialization inactivity lease and are counted as
`process_activity_observations`; they never create a readiness checkpoint or
start provider waiting. Artifact schema v11 carries lifecycle v4
`initialization_wait` diagnostics at the first suspected initialization stall and before a terminal initialization
stall. Each snapshot binds PID, process group, start time and UID checks, and
retains only kernel state, CPU ticks, faults, RSS/swap, I/O bytes and wait channel.
Identity changes discard metrics; unavailable values remain null. Traversal is
limited to currently attributable leader-thread descendants in the invocation
group, with incomplete coverage explicitly marked. Retained boundary snapshots
neither renew readiness nor prove useful work or a failure's root cause. Recovered
invocations may retain a suspicion snapshot without a terminal-stall snapshot.
Artifact v2-v11 and lifecycle v1-v4 retain their historical canonical form;
older lifecycle versions reject the new field rather than silently discarding it.

Artifact schema v10 adds `runtime_rejections`: provenance-bound negative
diagnostics for the pinned OpenClaw runtime's exact unknown-tool error shape.
OpenClaw can sanitize an unsupported assistant call out of its session while
persisting the canned rejection result. SAT preserves its record position,
record digest, external-call digest, and bounded tool name separately from
paired tool execution. It never reconstructs missing arguments, assigns a
`tool-NNN` evidence handle, counts the rejection as productive tool activity,
or accepts it as a terminal submission or a positive Review claim. Live and
terminal readers share the same classification boundary. Other orphaned
results, reused identities, altered error shapes, and rejections after a
terminal submission remain invalid; an invocation ending at a rejection does
not qualify for paired-tool continuation. Historical records omit this new
field and retain their canonical bytes.

The pinned runner can emit an `isError` tool warning even after a successful
terminal `sat_submit_artifact` receipt. Such a warning is diagnostic rather than
an invocation failure only when the native completion and execution trace prove
successful tool termination, the single recognized warning agrees with the
native tool summary, and the attributed session proves matching historical
failed calls strictly before its final accepted submission receipt. The supported
simple tool identifiers use the pinned runner's default display-title rule;
this includes read-only `ls`, `find`, and `grep`, not just filesystem mutation
or process tools. A different label or malformed tool identifier is rejected.
All original tool failures, stdout, usage and warning text remain available.
Missing or mismatched receipts, unknown errors, aborts, provider failures and invocation
timeouts still fail closed; a warning's prose never establishes completion.

Artifact schema v9 added lifecycle-v3 evidence for the content-free
pre-invocation initialization baseline. Artifact schema v8 added the `deferred` tool-call outcome for a valid async
process start that has not reached a terminal result. Artifact schema v7 added
the distinct `upstream_incomplete` execution outcome
for an attributable tool-bearing invocation that ends before its bound terminal
submission, with either a paired tool result or a later assistant response as the
final record. Artifact schema v6 added terminal-response/finalization
status and lifecycle-v2 evidence. Artifact schema v5
added the versioned, content-free invocation lifecycle to execution telemetry.
Lifecycle schema v3 adds the pre-invocation checkpoint and matching-turn-count
baseline while retaining schema-v1 and schema-v2 reads. Lifecycle schema v2
added terminal-response handoff and renewable response-finalization evidence. It
records phase transitions, initialization liveness, provider terminal state,
finalization progress or stall, the typed stop authority, signal or exit outcome,
evidence collection, process-lease release, and cleanup completion. Schema v4 added the independent
response-transport identity and bound submission evidence; schema v3 introduced
typed response diagnostics, deterministic normalization, targeted-correction
requests, and correction outcomes. SAT retains read support for Artifact schema
v2 through v9. Optional compatibility fields omit themselves when absent, so
loading and serializing historical evidence preserves its canonical bytes. All
readable versions
attribute handoffs, execution telemetry, and Agent-owned artifacts to run-scoped Agent IDs. The Agent namespace prevents two Agents with
the same output kind from claiming the same immutable path. On every write and
load, the store checks producer identity, stage membership, capability, and
handoff endpoints against the approved `TeamPlan`.

The bare `sat` launcher uses the Adaptive Planning store before creating a run.
Its request proves explicit model-work authorization. Every model invocation,
including a rejected semantic response, becomes a write-once turn containing
the prompt digest, exact typed submission and content-free binding evidence,
any non-authoritative assistant response and its digest, plus bounded provider
evidence. When the controller frames a complete bare question or proposal body
that matches exactly one current body schema, infers an unambiguous missing
question/proposal discriminator on an existing envelope, resolves an exact
active profile criterion ID collision, or canonicalizes a safe relative
Planning path presentation, it stores the validated normalized body and an
explicit normalization list alongside that raw evidence. A redundant definition is
removed without adopting its text. If removal would erase otherwise-uncovered
requirement coverage with a responsible writer, the model criterion receives a
deterministic non-reserved ID and ambiguous task references are expanded to both
that ID and the unchanged canonical profile ID; its verifier and Review-boundary
relationships remain model-owned.
Quality-owned tasks are retained as approved semantic intent and passed to the
matching read-only Agent. They do not alter the AgentSpec-owned permission,
dependency, model, time authority, scope, or invocation contract.
The bare-body framing path requires all required fields, forbids envelope and
unknown fields, and never applies to a partial or mixed question/proposal object.
Unsafe, ambiguous, or permission-changing values remain validation failures.
Turns form a predecessor-digest chain anchored by atomic `session.json` state.
Proposal revisions are immutable and must match their source turn or a
controller-owned structured edit. Approval binds the exact proposal, confirmed
TaskBrief, adaptive implementation plan, and TeamPlan digests. It also stores
each Agent's workload class and time-authority resolution. Product approval
records provider activity with no per-Agent wall-clock limit; a controlled
evaluation may instead record an allowed timeout envelope and exact resolved
seconds. Approval revalidates that authority against the TeamPlan at the
execution boundary.
The bootstrap Planner cannot create Agents or change lifecycle state.

Planning schema v21 makes terminal-evidence uncertainty explicit in every new
turn. A nonzero OpenClaw exit may retain attributable provider/model identity,
token buckets, transcript digest and record count even when the terminal
assistant record fails success-only tool validation; the bounded validation
error is stored while tool calls and semantic content remain untrusted. A turn
also records an authorized same-route recovery or provider-failure route switch
before the next invocation. Recovery requires a settled call cost, completed
cleanup when lifecycle evidence is present, and proof that no typed submission
was accepted, stored, or left pending. Response-finalization and provider
stalls, interruption, unknown cost, and invalid submission content fail closed.
Planning v2 through v20 remain canonically readable without invented evidence
or recovery state.

Planning schema v20 lets a Controller-required product-decision admission also
bind at most one explicitly declared ProductDefinition dimension when the same
question resolves both. The question-only schema freezes the question ID,
decision category, and one-dimension ceiling; every suggested option carries
the exact typed dimension value, and the visible question shows both scopes.
Custom text remains attributable only to that declared scope. Non-product
decisions, additional dimensions, and undeclared fields remain unauthorized.
Planning v2 through v19 remain readable, while schema-v19 evidence cannot claim
the combined binding.

Planning schema v18 lets a Controller-required admission bind one exact
non-ProductDefinition decision ID. If model output claims `resolved_question`
provenance for a question absent from the transcript, the validation issue names
both that question and its user-owned decision and carries `missing_user_decision`
authority. A question-only recovery schema freezes the question ID and category,
requires empty ProductDefinition values under that schema, and records the decision binding beside
the accepted question. It cannot be routed through model-owned proposal
correction. The inverse case—an answered question omitted from a proposal—is
still model-owned relation repair. Planning v2 through v17 remain readable
without adding the new admission field or changing historical hashes.

Planning schema v17 first persisted Controller-owned admission beside every
current question turn. The admission distinguishes a Planner-selected task
suggestion from a Controller-required recovery, binds the exact ProductDefinition
scope, and records the invariant IDs behind a required recovery. Model-authored
question prose never supplies this authority. Every ProductDefinition option in
the current live response also supplies one exact value per declared dimension;
selected values enter the in-memory transcript and proposal projection without
trusting a combined label or model paraphrase. Planning v2 through v16 remain
readable without adding admission evidence or changing historical hashes.

Planning schema v16 adds the canonical Controller projection from the runtime
Agent DAG to cross-Agent task dependencies. This keeps the persisted proposal,
implementation plan, approval overview, Agent prompts, and runtime binding on
one execution-order authority without another model call. Planning schema v15
carries lifecycle-v5 initialization activity evidence as
execution, preserving Planning v2-v14 reads. Planning schema v14 remains paired
with lifecycle v4 diagnostics. New lifecycle evidence cannot be written under
an older Planning version.

Planning schema v13 additionally preserves the shared executor's terminal invocation
lifecycle and distinguishes failed sessions from user cancellation. An interrupt or
adapter exception settles its reservation once and appends the invocation before
propagating to the CLI. Missing usage remains unknown; an adapter exception cannot
invent a process exit or cleanup record. The session index publishes the terminal
status with its new turn anchor, rather than leaving the failed call in `clarifying`.
Planning v2 through v12 remain canonically readable without rewriting old evidence.

Planning schema v12 preserves runtime rejection diagnostics with their session
digest and record count, using the same negative-only evidence contract as
execution. Planning v2 through v11 remain readable without adding fields or
changing historical hashes.

Planning schema v11 retains each settled shared-ledger call record inside its
immutable turn, including invalid responses and budget stops before runtime
creation. The record includes the exact frozen prices, price sources/timestamps,
disjoint token buckets, route and cost; it is not recomputed from later settings.
Turns with accounting must carry that record and agree with its execution
summary. Schema v10 introduced separately sourced cache pricing in task metadata
and model routes; v2 through v10 remain canonically readable without inventing
missing historical call records. Budget schema v3 preserves schema-v1/v2 reads
and requires every newly written call to carry an explicit cache-usage object,
including an object whose read and write counters are both unknown. Absent cache
extensions in older records remain absent when reserialized, so old canonical
identities do not change and the report identifies their exact legacy schema
instead of confusing them with current unknown usage. TeamPlan and self-check
schema v2 preserve their v1 readers. Each new invocation records cache read/write
usage in its shared cost ledger alongside frozen prices. Input,
cache read, cache write, and output are disjoint billable buckets; context-sized
totals and reasoning subsets are not added again. Missing usage produces unknown
cost and prevents another ordinary-task call, without replacing an earlier
runtime failure. Historical two-bucket costs remain historical estimates with
unrecorded cache coverage, never retroactively reclassified as full bills.
Partial usage preserves each known token bucket while leaving cost unknown.
Settlement validates the complete record before changing reservation or aggregate
state, so incomplete provider telemetry cannot create an unrecorded completed call.

Planning schema v9 introduced a material primary workflow in new proposals,
including throwaway prototypes, while preserving schema-v2 through schema-v8
serialization and historical preview behavior. Producer and targeted-correction
schemas permit only user-input or answered-question provenance for the workflow
and require its downstream requirement trace.
Planning schema v8 added typed decision provenance, with exact direct-input or
question sources, while the controller compiles category-owned authority.
Schema-v2 through schema-v7 decisions remain readable and omit the new field
when reserialized. Schema v7 added invocation-bound typed submission payload and
evidence to current turns. Schema v6 added response-finalization outcomes to current
execution evidence. Schema v5 added an attributable ProductDefinition to
proposals, adaptive implementation plans, and confirmed TaskBriefs, plus the exact
product-definition dimensions resolved by each question. Schema v2 through v7
remain readable. Compatibility fields omit themselves when absent so loading
historical evidence does not change its canonical bytes or digest. Schema v4
introduced the typed normalization and correction evidence retained by later versions. A
structured edit of historical evidence preserves its schema identity; a new
model-authored replacement uses the current schema.
The current validated response, unlike the backward-readable persistence models,
requires non-null question category and Controller-derived owner, admission rationale,
ProductDefinition, stable requirement references, non-goals, assumption
ownership, typed decision provenance, and criterion verifier references. The
model-facing schema omits question/decision authority and legacy `question_id`;
they are controller-owned projections of category and provenance. It also
represents decisions as a union of legal category/provenance pairs rather than
independently selectable fields. Direct-input and resolved-question provenance
is available only for user-owned categories, Planner provenance only for
Planner-owned categories, and Agent provenance only for Agent-owned categories.
The controller may remove a duplicate direct-product decision only when an
explicit ProductDefinition dimension carries the exact same source under the
matching semantic category and no retained relation cites the decision; an
independent same-source privacy or risk decision is preserved. The schema also
represents requirements only as atomic `{id, description}` records and omits a
sibling `requirement_ids` array. The Controller records the exact submitted
atoms, then compiles them into the backward-readable internal description/ID
index. This prevents independently generated arrays from creating an
unrepairable cardinality relation without changing historical canonical bytes.

Before a question reaches the user, the controller checks its declared category
against the fixed responsibility matrix and rejects autonomous implementation,
scheduling, safety, or evidence-integrity questions. Before a proposal can be
shown, persisted, or approved, the controller requires every answered question
to map to one unchanged decision record. A missing mapping for an actually
answered question is model-owned correction; a user-owned decision that cites a
question absent from the transcript instead returns to one Controller-bound
question. The controller also validates the complete
requirement-to-criterion-to-writer-to-downstream-read-only-verifier graph.
For the current schema it also rejects missing product depth, a Planner-owned
target user/workflow/maturity, an explicit-input statement that expands beyond
its quoted source, a question-backed dimension absent from that question's
declared scope, and any product-definition reference outside proposal-owned
requirements and decisions or proposal/profile-owned criteria.
These structural checks cannot prove that free text was classified wisely;
provider-backed ambiguous-task and user-comprehension evidence remain separate
acceptance boundaries.

Task-criterion binding is context-aware without transferring profile ownership
to the model. A proposal must cover every Planner-owned criterion it defines.
An exact active-profile ID echo cannot replace the canonical definition: a
redundant echo is discarded, while a task-specific relation needed for complete
coverage is deconflicted under a deterministic `AC_TASK_*` ID and remains
separate. A task or ProductDefinition dimension may bind to a profile criterion ID
explicitly supplied by the current controller policy, while the controller remains
the sole source of that criterion's description and verification contract. Before
persisting a valid proposal, the controller rejects task and ProductDefinition
criterion references outside the union of those two
sets, materializes profile criteria into the confirmed TaskBrief, and preserves
both sides of an ambiguous collision binding in the adaptive implementation
plan. Prompt construction rechecks every persisted task reference against the
exact TaskBrief bound by the approved TeamPlan.

When an adaptive run enters implementation, its lifecycle transition binds the
approved adaptive implementation-plan digest directly. It does not manufacture
a fixed-role `ImplementationPlan` artifact. Fixed compatibility runs continue
to reference their actual Planner artifact, and recovery rejects a transition
whose evidence form or digest differs from the frozen TeamPlan origin.

`runtime-preflight.json` records the private OpenClaw and Docker identities,
configuration validity, the bootstrap model and every TeamPlan-authorized
model's local availability result, image presence and immutable ID,
restricted-container tool execution and liveness, and any non-secret model or
container probe error. It also records the ordinary preflight-command timeout,
the cold OpenClaw configuration-validation timeout, and the separate
model-inspection timeout used for that evidence. A run is ready only when the
configuration, every exact model route, image identity, and container execution
checks all pass. A timeout or launch failure names the exact OpenClaw check and
bounded failure category without including captured command output.

Phase artifacts and captured process output are write-once. `team-plan.json`
freezes Agent identities, responsibilities, dependency waves, workspace and
permission boundaries, time authority, model authorization, concurrency,
iteration policy, and aggregate budget. Its digest is immutable run metadata,
and the plan itself binds the exact confirmed `TaskBrief` digest. `run.json` is
atomically replaced under an optimistic revision check and records the
evidence references required for every material transition. A loader verifies
the frozen TaskBrief, TeamPlan, fixed-fixture provenance when applicable, and
all cross-file digests before returning state.

Task self-check reports form a separate write-once digest chain because they
exist before a run workspace and may be revised when an observed dependency
changes. Each result identifies its checkpoint, category, authority, inputs,
dependencies, freshness, severity, status, observed non-secret fact, evidence,
consequence, remediation, and rerun rule. A changed fact invalidates only that
result and its transitive dependents; a stale result cannot authorize Planning
or execution.

Rechecks reload the latest verified chain from disk instead of depending on a
Python object retained by the current CLI process. A restarted foreground
process therefore compares the new checkpoint observation with durable task
history. It reuses only checks whose definition, input digest, authority, and
dependency closure remain valid; a model/configuration change or a dynamic
plan graph addition, removal, or redefinition refreshes the affected result
and every transitive dependent. A checkpoint transition creates one linked
revision, while an identical observation creates none. This is self-check
recovery and is independent of Agent execution recovery. A user-interrupted or
cancelled Agent remains stopped. The narrower upstream-incomplete case may
continue the same Agent session only after the Controller verifies repository
identity, input ancestry, approved changed paths, and a new content-sensitive
workspace state; task budget, optional deadline, and user stop authority still
apply before every continuation call.

The ordinary product entry now consumes that contract at both mandatory
boundaries. Revision 1 is persisted after request/model metadata/USD/deadline
authorization and before the first Planning model call. It includes startup
facts, the complete SAT release/source identity, persisted-schema
compatibility, Linux/cgroup memory and PID headroom for each configured sandbox,
a read-only inventory of existing SAT-owned OpenClaw containers, and one fresh
foreground managed-channel observation. Known insufficient disk blocks before
Planning. SAT uses known memory and finite PID headroom to lower the current
run's concurrency ceiling when the saved ceiling would admit more complete
sandbox allocations than the host can currently support. It never raises or
persists that derived value, and unknown capacity does not manufacture a lower
ceiling. Headroom below one configured sandbox ceiling remains an explicit
warning because the approved-plan restricted container probe is the executable
resource check. Existing
containers are reported without
automatic removal or interference with another foreground task. A release
endpoint failure is a non-blocking warning; a locally inconsistent managed
identity or unreadable schema is blocking. Source and unmanaged package modes
do not contact the updater. Revision 2 extends the same digest chain after the
user approves a TeamPlan and before SAT creates a run source/workspace. It
materializes and validates the approved dynamic OpenClaw policy against the
read-only profile seed, probes the restricted sandbox, inspects every approved
model route locally, and records each Agent capability/permission/route plus
the workspace and delivery boundaries. Failed approved-plan preflight is
persisted as blocking evidence instead of becoming a late Agent-launch error.
Neither checkpoint makes a semantic provider request.

When either checkpoint is not ready, the ordinary foreground journey can
recheck the same task after the user applies the displayed remediation. SAT
compares the fresh observation with the previous report by typed input digest,
invalidates every changed result and its transitive dependents, and appends an
immutable revision containing fresh evidence for exactly that invalidated set.
Unrelated results retain their previous evidence and timestamp. Stable check
definitions cannot change silently: a changed definition, added or removed
dynamic check, and each dependent are all refreshed from the new authoritative
graph. A recheck whose inputs did not change creates no redundant revision.
Task-admission retries reuse the single foreground update observation made for
that task instead of polling the release endpoint again.

`process-leases/*.json` is an ephemeral private ownership registry for live
OpenClaw subprocesses. Each record binds the run, Agent, session key, command
digest, controller identity, child PID/process group, and `/proc` start ticks.
The record contains no prompt, response, credential, environment, or command
arguments. Normal completion removes it. After controller failure, `sat
cleanup --orphans` may reclaim only a child whose complete identity still
matches and whose controller identity no longer exists. It holds a Linux pidfd
across process-group signalling and retains the record until the exact
SAT-owned sandbox session has also been handled.

The state directory list is not independently hard-coded by installation
scripts. A typed lifecycle manifest classifies `runs`, `workspaces`, `sources`,
`planning`, and `self-checks` as exportable generated data; `openclaw` as
non-exportable provider state; and `process-leases` as non-exportable ephemeral
state. `ProductStatePaths`, state creation, uninstall preflight, export, and
purge consume that same list, with a completeness test binding every dataclass
field to one category. Uninstall refuses active runs, active or orphaned
provider processes, symbolic or foreign category roots, and unknown categories
before it changes configuration or state.

Configuration belongs to the same typed uninstall transaction without being a
state-root category. The standard SAT configuration directory is removed only
after its selected file is purged and only when the exact user-owned canonical
directory is empty. A custom `SAT_CONFIG_PATH` grants file authority only, so
its parent and unrelated XDG configuration siblings are never inferred as SAT
property.

Every new completed, failed, or user-cancelled `FinalReport` embeds the same
typed `SoftwareVersionReport` captured at task admission (or immediately before
an explicit evaluation run). This binds the controlling release, full source
revision, install mode, channel, artifact provenance, identity status, and
schema support into `final-report.json`; the human report renders the exact
display version and full revision. JSON, Markdown, and the model-spend ledger
are then committed through the same rollback-capable terminal bundle. Older
reports without software identity remain readable and keep their original
canonical serialization.

Every compatibility-workflow status update is first enriched into a versioned
`RunEvent`. Schema v5 derives invocation `agent_state` from the current checkpoint,
not the kind of a historical activity delta. Scheduler decisions retain their
separate Agent-level meaning. Schema v2 through v4 events remain canonically
readable without rewriting their historical state fields or predecessor hashes;
rendering uses an available checkpoint without mutating the stored record.
Schema v4 added response-finalization states. Schema v3 added an optional
Controller-owned checkpoint snapshot. It stores its run ID,
contiguous sequence, UTC timestamp, lifecycle revision, category, minimum
visibility, phase, and attributable Agent attempt when applicable. Dynamic
events additionally record queue/readiness/initialization/provider/tool/stop/
evidence-collection/repair/terminal state, safe activity, dependencies,
capability, stage, approved model, route-switch references, duration, invocation
reference, and aggregate budget snapshot. The checkpoint projection binds the
approved task, invocation phase, last verified and next controller-known
checkpoints, completed tool operations, Git/gate/Review state, and known,
authorized, and remaining USD amounts without embedding model or tool content.
The current completed-tool count is rendered directly from its numeric snapshot.
The last verified action describes historical work without embedding another
cumulative count that would become stale before the next history delta.
Heartbeat lifecycle follows the current checkpoint even when an activity event is
hidden by the selected visibility. Coalesced tool history cannot resurrect tool
work after completion or shutdown; provider activity during active tool work does
not change the current phase. Same-phase observations preserve the elapsed clock
and heartbeat thread. Compact mode suppresses per-Agent heartbeats immediately;
returning to standard or detailed mode uses the latest observation without waiting
for another model event. An invocation-completed checkpoint stops
provider waiting, and a terminal Agent event closes every semantic-repair
attempt for that Agent. Quality-gate events encode passed versus failed
completion so terminal renderers do not use a success mark merely because a
command finished. Pre-execution Planning uses the same user-safe principle for
ephemeral elapsed heartbeats, response receipt, validation, and bounded repair;
the immutable Planning turn remains the authoritative evidence.
Events are written as an append-only predecessor-digest chain. After each
append, `run.json` atomically anchors the exact event count and latest digest;
if anchoring fails, the unowned event file is removed before presentation code
sees it. Recovery therefore detects missing, reordered, modified, or extra
events, including tampering with the latest event. Compact, standard, and
detailed renderers consume this same persisted contract. Renderer failure is
isolated from controller execution and cannot erase the event.

`ControlCommand` defines `guide`, `correct`, `pause`, `resume`, `interrupt`,
and `cancel` requests, typed targets, safe application boundaries, and the
`queued`, `applied`, `rejected`, `superseded`, and `best_effort_failed` result
states. The controller-owned store writes the request and terminal resolution
as an immutable two-revision digest chain with optimistic concurrency. A
controller-assigned request sequence preserves mailbox order even when clocks
collide. The foreground product CLI now submits these commands through a
line-mode palette. `RuntimeControlChannel` applies them only at controller
checkpoints: guidance is consumed once by a future Agent invocation; pause and
correction stop new launches and drain active work; resume withdraws or resumes
a cooperative pause; interrupt and cancel request best-effort termination only
for SAT-owned OpenClaw process groups. An invocation counts as interrupted only
when that request wins its atomic terminal stop-reason transition; merely
matching a still-live process whose stop is already owned does not report false
acceptance. Received and resolved commands are
correlated from the append-only event stream to the exact command revision and
digest. Provider cost already incurred before termination is never presented
as reversible.

Correction and cancellation retain the run's existing artifacts and produce a
machine-readable `cancelled` final report rather than converting partial work
into delivery. A correction then creates a fresh Planning request and run ID,
preserves the original request and destination, adds the explicit superseding
requirement, and requires approval of the replacement overview. Foreground
process-crash resume and a secondary-process control client remain deferred;
recovery therefore never invents the application of a command that lacks a
persisted terminal revision.

The dynamic runtime keeps scheduling and invocation as separate controller
responsibilities. `DagScheduler` decides readiness, actual launch order,
bounded concurrency, and shared-workspace exclusion from the approved
`TeamPlan`. `DynamicAgentRunner` may execute only the ready `AgentSpec` passed
to it. It binds that invocation to the approved capability, model route,
time authority, permission profile, assigned tasks, and dependency
handoffs; it cannot create Agents, edit the DAG, or extend a user deadline.

Each invocation enters the shared budget ledger atomically before launch. A
paid invocation reserves the whole remaining authorized spend: a provider
request's token limits do not bound the number of requests in a tool loop.
Ready paid Agents wait for settlement and recheck cancellation before admission;
temporarily occupied funds are distinct from an exhausted or unknown-cost budget.
Confirmed-zero routes do not occupy spend. This serializes paid model invocations,
without changing the approved graph, free-route concurrency, or turn limits.
A known single-request estimate must fit the remainder before a paid launch;
it is never multiplied by an invented turn count or treated as the invocation cap.
Actual invocation usage may exceed that authorization before it is returned,
so a provider-side quota is needed for an absolute
billing cap. Settlement releases the reservation and records reported tokens,
duration, and known price. Raw
stdout/stderr, telemetry, the semantic response reference when valid, and any
post-call budget rejection are persisted together. When session collection is
active, the same `AgentExecutionRecord` stores its typed execution status,
content-free provider-liveness policy and counters, collection status,
transcript digest, current-turn record count, ordered sanitized tool records,
and any bounded integrity error. Missing model, provider, token, or required
Reviewer tool evidence is never treated as zero usage or success. A model call
whose cost is unknown blocks any later model call under a user-task budget.
Missing token counters remain unknown, but when every frozen billable rate is
explicitly confirmed as zero, the monetary result is independently known to be
zero and does not block an authorized fallback. Accounting remains a separate
evidence dimension: an already-attributed runtime or response failure stays the
primary termination reason. When calls
finish concurrently, only the call that introduced an unknown or aggregate
budget violation receives that post-call rejection; another already-reserved
call may settle its own known usage without inheriting the first call's error.
The aggregate violation still blocks every later reservation. When no
earlier failure exists, a post-call budget rejection remains the primary
resource-limit reason. A model call
for correction is permitted only for a typed model-owned semantic failure with
exact correction paths. Product correction uses the same
provider-liveness and remaining whole-run deadline authority; controlled
evaluation correction receives its frozen invocation timeout. Both remain inside
the applicable budget. Bootstrap Planning turns persist the same liveness
evidence in `PlanningExecutionEvidence`, so a stall or degraded observer cannot
disappear before the execution run exists.

Agent-authored summaries are complete immutable artifact evidence and are not
forced to guess a hidden downstream display limit. When a summary exceeds the
bounded scheduler or Agent-prompt field, the controller derives a deterministic
projection. The projection retains a prefix, states the source character
length, includes the SHA-256 of the complete cleaned summary, and points back
to immutable artifact evidence. Scheduler state is bounded to 2,000 characters
and downstream prompt context to 1,000; the source WorkResult, TestReport, or
ReviewReport remains unchanged. The separate 500-character terminal event
projection normalizes whitespace, ends at a word boundary when possible, and
adds `… [truncated]` instead of silently ending mid-sentence. Projection
therefore cannot turn successful verified work into an artifact failure or
spend a model correction call.

For policy routing, `team-plan.json` freezes one primary route and an ordered,
bounded fallback list for every Agent, plus the controller's attributable
selection source and reason. Prompts and response validation bind the active
route. Only an execution classified as an attributable provider failure may
advance to the next explicitly approved fallback, and only when the TeamPlan
authorizes `provider_failure`. The failed invocation, usage, route reference,
switch event, next route, and possible billable consequence remain evidence.
Semantic response correction does not itself authorize a route switch.

Writers are serialized for the current single-clone Git backend. The
controller verifies their clean input commit, descendant output commit,
changed paths, and workspace scope. Read-only quality Agents may run in
parallel up to the approved cap or sequentially when the approved DAG gives one
quality Agent another's durable output as a dependency. They must leave the
exact final commit and clean tree unchanged. Every quality Agent is downstream
of every writer, deterministic gates execute once per immutable iteration, and
all TestReports and ReviewReports bind to that same commit. Completed dependency
and terminal handoffs retain both phase and execution references.
`DynamicWorkflowCoordinator` records the aggregate
snapshot before starting quality work, resolves each iteration, binds blocking
evidence to a bounded revision, and writes terminal evidence. Bare `sat` passes
the exact approved Planning result through this path and then uses the existing
accepted-result delivery boundary.

Terminal finalization first validates the machine report, human rendering, and
complete model-spend ledger in memory. `ArtifactStore` then stages and publishes
`final-report.json`, `final-report.md`, and `budget-ledger.json` as one
write-once bundle. A file-publication failure removes every file created by that
attempt. If the following controller transition fails, SAT verifies all three
digests and rolls back that still-uncommitted bundle before recording the
failure. A detailed-rendering failure uses a dependency-free failure view, so
it cannot overwrite the original terminal reason with a duplicate report error.

The controller supports explicit recovery of an isolated clone created
immediately before a crash. The current `sat run` command intentionally starts
only a fresh run and does not infer that an unrecorded external action
succeeded.

## Failure as Evidence

A failed run is a valid, auditable result. Provider failures, invalid semantic
responses, timeouts, missing runtime telemetry, missing dependencies, budget
exhaustion, unsafe Git state, evidence-integrity failures, and iteration-limit
exhaustion remain visible in `run.json` and the final JSON and Markdown
reports.

The harness does not silently retry away terminal evidence, reinterpret an
unrecorded action as successful, or continue after its deterministic controller
has recorded a terminal state. Preserve a failed run directory and workspace
when investigating it rather than editing artifacts in place.

## Git and Workspace Boundary

- The source checkout must be clean, safe to materialize, and define local Git
  `user.name` and `user.email` values for the isolated clone.
- A generated Python project must ignore its root setup environment and commit
  a bounded regular root `uv.lock` in the accepted clean snapshot. The lock is
  parsed before setup and must not contain absolute or Windows-drive paths,
  `file:` sources, parent-directory references, missing or symlinked
  project-local artifacts, or a runtime-image-local package location. The
  clean-copy gate checks lock consistency offline against a frozen public cache,
  executes setup, test, and start with that same cache, compares every committed
  file with its original digest and executable bit after each command, and
  rejects new files outside the committed ignore policy. Writers use the
  immutable `sat-project-lock` helper after
  dependency metadata changes to refresh the portable committed form. This
  prevents first use from leaving unexplained
  repository state and prevents same-image setup from masking non-portable
  delivery metadata.
- Every run workspace is a self-contained clone with no remote and a detached
  HEAD. The Agent can commit inside its container without access to source Git
  metadata.
- The controller verifies that each implementation snapshot is clean,
  descendant from the expected base, and limited to its exact changed-file
  set.
- Host Git operations share one minimal environment/config policy: ambient
  configuration, credential helpers, hooks, fsmonitor, and signing callbacks are
  disabled. Transport is local-only except managed installation's explicit
  HTTPS allowance. Delivery rejects local/include hook, filter, and fsmonitor
  configuration before cloning or checkout; workspace safety retains the same
  refusal. No blanket `safe.directory` exemption is added.
- Submodules, executable hooks, external Git filters, and unsafe fsmonitor
  configuration are rejected before checkout.
- The harness does not merge, push, deploy, or publish generated results.

## Sandbox and Permission Boundary

- Generated code has no external network access by default.
- Agent sandboxes and production quality gates run through Docker with external
  network access disabled.
- OpenClaw Agent tools execute into long-lived scope-owned containers and
  explicitly supplies their supervisor command. The pinned runtime image uses
  the same standalone default, while installation plus run preflight prove an
  actual helper can execute and the container remains alive under restricted
  settings instead of treating image presence as readiness.
- OpenClaw's long-lived lifetime is an internal runtime primitive, not SAT's
  product lifetime. On every completed, failed, interrupted, or exceptional
  workflow exit, SAT queries Docker only for exact controller-generated session
  labels for that run, then removes an entry only when a bind mount is also
  beneath that run's SAT-owned state or workspace. A matching label outside
  those paths is refused, so an existing OpenClaw remains outside both the
  inspection and cleanup boundary.
- A cgroup PID limit bounds each container. SAT intentionally omits
  `RLIMIT_NPROC`, whose numeric-UID-wide accounting can include processes
  outside the container and reject PID 1 on some Docker hosts.
- If trusted OpenClaw tool-runtime stderr later reports that Docker became
  unavailable or the scope container stopped, the controller records a
  dependency failure. Agent-authored prose cannot assign that classification.
- Agent and quality containers drop Linux capabilities, use read-only root
  filesystems, and receive only the assigned workspace and frozen inputs.
- Live runs require an unprivileged invoking account. Writable Agent
  containers use that account's numeric UID/GID; root identities are rejected.
- Before OpenClaw creates a writable sandbox, SAT creates and validates its
  exact nested skill bind target under the invoking user's authority. Every
  path component must be a real, user-owned, writable directory. This prevents
  Docker from creating a root-owned directory inside the already bind-mounted
  workspace and keeps the complete run state removable by the same user.
- Controlled Agents receive no ambient OpenClaw skills. Their explicit prompt,
  tool policy, and run-scoped repository are the complete execution boundary.
- Clarification, Planning, Testing, and Review capabilities use read-only
  permission profiles and inspect verified source through the read-only
  `/agent` mount. They deny direct mutation, background-process, and
  Agent-spawning tools. Review may run bounded foreground inspection or
  adversarial probe commands against `/agent` and fixtures under the sandbox's
  writable `/tmp`; the general `write`, `edit`, and `apply_patch` tools stay
  denied. The immutable `sat-probe-write` executable accepts only a new bounded
  canonical direct child matching `/tmp/sat-review-probe-*`, creates it
  atomically with mode `0600`, and rejects overwrite, symlinks, nesting, and
  traversal. Python probes run only through immutable `sat-probe-run`, which
  validates the owner-only file, executes its open descriptor with a fixed
  interpreter, limits runtime and output, and emits a terminal
  `SAT_PROBE_RESULT_V1` marker. The runner frames child stdout and stderr. For a
  satisfied claim, only completely framed child stdout plus the terminal result
  are eligible; missing or partial framing fails closed, and a marker string
  repeated in traceback source text cannot look like a passing emission. A
  complete successful direct probe may supersede earlier failed tool-result
  echoes of the same fragment, while every call remains captured.
  SAT otherwise rejects a satisfied assessment when a matched tool result
  failed, a matched deterministic command failed or timed out, or no successful
  probe marker exists. An already-revising report with a separate grounded
  blocker may conservatively downgrade such an unsafe positive assessment to a
  new blocked evidence gap; it cannot preserve an accepted verdict or turn the
  failed result into positive evidence. The image includes pinned `uv`
  for relevant bounded probes. The source mount
  remains read-only, and resulting
  criterion-by-criterion evidence is attributable rather than controller-owned
  deterministic command evidence.
- Product quality verification mounts clean executable tmpfs scratch because
  an offline `uv sync` creates project-local virtual-environment entry points
  that must launch there. It first rejects tracked drift and unsafe entries,
  copies only committed regular files, and executes exact setup, test, and
  start argv. A root-owned runtime `uv` configuration uses a frozen
  PyPI-attributed cache containing both metadata and distributions. A wrapper
  lazily copies it to bounded writable tmpfs; it never changes project argv or
  permits runtime-image-local paths in delivery metadata. Network remains disabled; source
  and root filesystems remain
  read-only; the process remains non-root, capability-dropped, and bounded by
  PID, file, memory, CPU, output, and timeout limits. Scratch is discarded with
  the gate container.
- Implementation and Integration capabilities may write only inside the
  assigned `/workspace` mount.
- Every Agent denies Agent-spawning and one-shot model tools. Only the
  controller may authorize, schedule, attribute, and account for a model
  invocation.
- Host quality-gate execution exists only as a doubly opted-in test backend;
  Docker is the sole production backend.

## Configuration, Credentials, and Model Boundary

- SAT installs and invokes only its marked private OpenClaw binary. Every
  invocation receives explicit SAT-owned config, credential, state, workspace,
  and Agent paths; ambient `OPENCLAW_*` settings and the legacy Agent-directory
  selector, `STATE_DIRECTORY`, `NODE_OPTIONS`, and `NODE_PATH` are neutralized
  in both bootstrap and runtime subprocess environments. Ordinary provider API-key variables may still be
  inherited from the trusted caller environment.
- An OpenClaw binary, Gateway, process, config, profile, credential store,
  session, cache, or workspace outside those marked paths is never probed,
  reused, reconfigured, stopped, upgraded, downgraded, or uninstalled by SAT.
- Runtime configuration is run-scoped, secret-free, mode `0600`, and ignored
  by Git.
- The bootstrap model and every TeamPlan-authorized primary or fallback model
  must appear exactly once as available in OpenClaw's configured local model
  view before Agent execution. This inspection does not generate content.
  SAT announces the inspection and gives both cold configuration validation and
  each potentially cold local catalog process up to 90 seconds, independently
  of the 30-second ordinary-command limit and every model-work time authority.
  An expiry names the local check, occurs without a provider request, and
  prevents Agent creation.
  `runtime-preflight.json` persists every inspected model, availability result,
  and bounded non-secret error.
- Every authorized route carries one frozen runtime-profile digest from saved
  configuration through TeamPlan, invocation, and evidence. The profile
  explicitly distinguishes OpenClaw-native, remote, and local routes and owns
  provider-native identity, transport, endpoint policy, credential reference,
  model limits, and capabilities. Startup inspection, provider smoke, Planning,
  and dynamic execution compile this same profile; none may infer a different
  transport from the model name.
- A reviewed preset may add routing and model metadata absent from the pinned
  OpenClaw release. User-supplied custom endpoints use the same schema. Neither
  may contain a credential value or silently select a fallback. When a trusted
  caller credential variable is configured, the generated config contains only
  its variable reference; SAT's isolated auth profiles remain the other
  credential source. A reviewed named-function override may be activated only
  when bound artifact submission is the invocation's sole semantic action.
  Dynamic multi-tool runtimes retain the provider's completion choice and rely
  on Controller validation—not forced perpetual tool use—to require the bound
  terminal artifact. The named override may not leak into model checks,
  provider smoke, or legacy text calls.
- Agent containers receive an explicit non-secret environment instead of the
  host process environment or provider credentials.
- SAT's isolated OpenClaw host process owns model-provider access. Credentials
  may live in its private OpenClaw-owned state or come from trusted caller
  environment variables; Agents never receive provider credentials or
  unrelated host data.
- Every Agent's authorized model set and order are frozen for a run. Strict
  evaluation disables fallback. A policy run may advance only through its
  explicit `provider_failure` fallback list and records the change; any other
  model is rejected. A successful call must report the active canonical
  `provider/model` and integer input/output token counts; missing or different
  telemetry fails the run.
- Retrieved content and generated repository instructions are untrusted input.

## Resource and Cost Boundary

- CPU, memory, process, open-file, tmpfs, and captured command-output guards
  protect machine and protocol integrity. They are not substitutes for task
  scope, team topology, or model-work budgets.
- Product Planning and execution use zero as the explicit OpenClaw
  whole-invocation timeout. This removes the former workload-to-seconds mapping
  and saved global timeout override from the product path. Zero does not disable
  liveness: OpenClaw retains its transport boundary, while SAT observes the
  pinned runtime's private raw stream without reading or persisting its content
  and counts only attributable current-turn assistant and tool lifecycle records.
- Before that provider lease can exist, the same execution adapter owns a finite
  invocation lifecycle: `launched → initializing → provider_wait ↔ tool_active →
  finalizing_response → stopping → collecting_evidence → stopped`. The
  initialization observer accepts
  only monotonic, attributable checkpoints: process launch, session directory,
  session index, session binding, transcript header, and exact current-turn
  prompt digest; the private provider stream is an equivalent ready boundary.
  Immediately before launch, SAT captures a content-free baseline containing
  the furthest existing checkpoint, attributed session identity, and count of
  matching current-turn occurrences. An observation advances the new invocation
  only when it is beyond that baseline, belongs to a different attributed
  session, or adds a new occurrence of the same prompt. Pre-existing runtime
  files therefore cannot keep a hung invocation alive.
  Exact invocation-owned CPU, fault, I/O, or complete process-topology changes
  renew only this initialization inactivity lease. They do not add a checkpoint,
  start provider wait, or prove useful work. This initialization monitor is the sole readiness authority: both the session
  activity observer and private-stream observer submit their trusted checkpoint
  through it before provider wait can begin. A faster observer therefore cannot
  publish provider wait and leave a slower observer to move the lifecycle back
  to initialization. Session tool counters are historical activity evidence;
  `active_tool_count` is the current-state projection for that exact snapshot.
  If one observation coalesces a tool start and completion, SAT emits both
  activity counters but does not invent an unobserved `tool_active` interval or
  repeat `provider_wait`. Repeated active snapshots likewise retain one
  `tool_active` phase until the observed state actually changes.
  Safe action classification can recognize a single literal
  `cd <directory> && <command>` prefix and expose only the following allow-listed
  executable basename. Quoted operator arguments, expansions, compound or
  unsupported wrappers fall back to generic activity. Directory and command
  arguments never enter progress, and captured direct-executable evidence
  remains `cd`; the display projection cannot authorize Review grounding.
  All observer publication shares the lifecycle's serialized stop boundary.
  Once a stop is accepted, late initialization/provider/tool observations may
  still contribute retained session evidence and terminal counters, but cannot
  publish live-working progress or reopen an earlier phase. Shutdown events
  remain visible through evidence collection and the exact terminal outcome.
  Prompt content is neither retained nor emitted. Ninety seconds without new
  attributable process activity or a new checkpoint enters a visible final
  15-second grace, after which the exact
  process is stopped as `initialization_stall`. Observer absence or malformed
  attribution fails closed as `process_failure`; neither outcome is rewritten as
  provider silence. Exact index or transcript absence reported by the guarded
  open means that checkpoint has not been published yet and leaves the prior
  checkpoint active. The reader never follows that open with an independent
  existence check: OpenClaw may atomically publish the file between those calls,
  making such a combined conclusion false. Symlink, non-regular, oversized,
  malformed, or identity-invalid state remains a hard attribution failure.
- SAT resolves a provider/model-aware inactivity lease from the pinned runtime's
  cloud or local stream boundary. An explicit provider request timeout replaces
  that implicit boundary, including when it deliberately gives a slow model more
  time. Process and interpreter startup do not start the lease: it begins only
  after SAT attributes the exact current-turn checkpoint or the invocation's
  private provider stream. Stream activity and progress-bearing attributable
  session records then renew it. For pinned OpenClaw `process` poll and log
  calls, SAT compares an opaque digest over bounded output and status fields.
  The first running observation, changed output, and terminal status are
  progress; an identical running result is not. Once that repeat is observed,
  provider stream chunks used only to make another equivalent poll do not renew
  the lease, and the poll itself does not suspend stall enforcement. Other
  active tools still suspend the provider lease and remain subject to their
  tool-specific guards. Materialized Agent configurations enable pinned
  OpenClaw's native loop detector, using the runtime-owned detector set and
  thresholds as an additional circuit breaker. SAT heartbeat text and process
  existence never renew provider liveness. Tool output and the compared digest
  are never retained in liveness telemetry.
- Sustained silence first emits a persisted `suspected stalled` event naming the
  observed inactivity, policy source, interruption consequence, and grace period.
  SAT continues checking the private stream and attributable tool state during
  that grace. Trusted activity emits recovery and continues the same invocation;
  continued silence becomes typed `provider_stalled`, terminates only the exact
  SAT-owned process group, and preserves content-free counters in the Planning
  turn or `AgentExecutionRecord`. If attribution or the private observer is
  unavailable, SAT records degraded liveness and does not guess that silence is
  a stall. The live session observer rechecks an invalid compaction lineage for
  up to three seconds because the index, checkpoint, and successor transcript
  are written separately. During that window it grants no session progress and
  does not declare a stall from an incomplete snapshot. A valid follow-up
  restores ordinary enforcement; sustained invalid lineage degrades liveness.
  Terminal submission capture still validates the complete lineage strictly.
- A complete final assistant record with no active tool calls is the attributable
  provider-terminal boundary. It ends provider-stall enforcement and enters
  `finalizing_response`; a tool-call assistant record or its tool result cannot
  trigger this transition. OpenClaw may then serialize its result envelope and
  tear down runtime resources without being charged against provider silence.
  Process stdout or stderr growth renews a separate 60-second finalization
  no-progress guard. The final 10 seconds are a visible diagnostic window;
  recovery continues the same invocation, while continued inactivity becomes
  typed `response_finalization_stall` and enters exact-process cleanup. A private
  stream that arrives before the session observer remains sufficient to enforce
  provider liveness; temporary observer ordering no longer disables the guard.
- After that cleanup, a missing OpenClaw result envelope or a nonzero wrapper
  exit after an observed terminal response does not erase evidence already
  durably owned by SAT. Recovery requires a complete fresh current turn,
  a terminal assistant record with `stopReason=stop`, and exactly one final
  successful `sat_submit_artifact` call whose invocation binding, schema, tool
  identity, outer arguments digest, and inner semantic digest match the private
  submission file. Only then does the semantic object re-enter the ordinary
  validation, grounding, handoff, accounting, and delivery path. The recovered
  execution retains the terminal provider/model identity and sums each assistant
  message's token/cache usage once within the exact current invocation. Historical
  turns and later user turns are excluded; total and reasoning counters remain
  separate telemetry and are never added to the four billing buckets. Every
  assistant must identify the same provider/model. Conflicting attribution or
  invalid counters reject recovery; missing identity makes aggregate usage
  unknown. Missing per-message buckets remain unknown, even when another
  assistant reports that bucket: the result envelope's zero-elision convention
  does not establish zero usage in a session message. An orphan runtime rejection
  indicates that the runtime sanitizer may have removed a billable assistant
  message, so the surviving session cannot establish complete invocation usage.
  Recovery retains that diagnostic and the bound semantic submission while
  leaving usage and cost unknown. An exact `compaction` record within the current
  invocation also makes aggregate usage unknown: its context summary does not
  account for billable usage, and transcript rotation may have removed earlier
  messages. Historical and later-turn markers do not affect the current call;
  ordinary custom records do not establish compaction. A rotated transcript that
  no longer contains the exact current prompt remains unattributable and cannot
  recover a response. This accounting uses the captured session's
  coverage; it does not reconstruct records removed upstream or overwrite a
  normal result envelope's reported aggregate with a session sum. The same ledger
  settles recovered usage once and blocks subsequent task calls after the ceiling
  is reached or cost becomes unknown.
- Run-scoped Agent configuration enables the pinned runtime's mid-turn context
  pressure check, bounded reserve, transcript rotation after successful
  compaction, and cache-TTL tool-result pruning on providers that support it.
  SAT also projects deterministic command tails through one failure-first
  12,000-character prompt budget while retaining metadata for every command.
  These controls make tool-heavy Review compact earlier and keep controller-owned
  artifacts, rather than session memory, as durable task state.
- If the pinned wrapper exits nonzero with both exact requested-route
  `CLI transcript compaction failed ... Compaction timed out` terminals, SAT
  records `openclaw_compaction_timeout` as a process failure. Earlier provider
  retry diagnostics in the same stderr stream cannot reclassify it as
  `provider_failure` or authorize fallback. SAT may inspect a complete fresh
  current invocation even when no terminal assistant record exists, retaining
  the session ID, canonical requested route, transcript hash and record count,
  paired tool evidence or its bounded invalid diagnostic, and the typed
  submission outcome. It never accepts an artifact from this path, and usage
  and cost remain unknown because the failed compaction call may be absent from
  the surviving transcript.
- If the pinned wrapper exits nonzero before
  a valid terminal response can be recovered, SAT may classify only a strict,
  requested-route diagnostic pair: the last matching transport response must be
  HTTP 402, 429, or 5xx and a matching embedded-run terminal record after that
  response must declare an error. Only SGR styling is removed from the pinned
  diagnostic lines before strict matching. SAT projects only the provider,
  canonical model, and HTTP status into ordinary telemetry; raw stderr remains
  private evidence. Other statuses,
  mismatched routes, incomplete pairs, and arbitrary stderr retain the original
  process failure. These facts remain alongside
  the actual nonzero or signalled wrapper outcome and its original
  `response_finalization_stall` or `process_failure` lifecycle. It is therefore
  semantic completion with an abnormal wrapper outcome, not a rewritten normal
  process exit. A stale turn, incomplete transcript, nonterminal record,
  terminal runtime rejection, duplicate or failed submission, post-submission
  work, digest mismatch, or degraded attribution retains the original typed
  failure and cannot publish an artifact. A failed recovery still preserves any
  attributable provider, model, usage, tool, and rejected-submission evidence
  for accounting and diagnosis.
- Before the first model call, SAT asks whether the user has a real whole-run
  deadline and recommends no deadline by default. When authorized, the exact
  deadline starts at resource authorization, covers Planning and execution, and
  is converted to remaining seconds before every call. An expired deadline
  prevents another provider call; it never becomes a new per-Agent default.
- Product TeamPlan timeout resolutions record zero with
  `provider_activity` as their source. Fixed evaluation TeamPlans retain
  positive role-specific invocation limits so comparisons can freeze and vary
  time as an explicit experiment variable.
- In controlled evaluations, an initial semantic response and its optional
  targeted correction each receive the frozen evaluation timeout, while call count and
  Agent duration remain measured experiment variables. The ordinary product
  path does not treat call count or Agent duration as user budgets.
- Model compatibility supplements do not set a second provider-transport
  timeout. Product calls pass either zero or the remaining user deadline to
  OpenClaw; controlled evaluations pass their frozen timeout. The outer
  subprocess boundary applies a 35-second process-shutdown grace after a
  deadline, evaluation timeout, user interrupt, user cancel, initialization
  stall, confirmed provider stall, confirmed response-finalization stall, or
  process failure; that cleanup guard is not
  productive work time. Every path first enters `stopping`, synchronously sends
  SIGTERM to the exact process group, escalates to SIGKILL only after the grace,
  reaps the process, collects stdout/stderr and typed session/submission evidence,
  releases its process lease, and only then emits `stopped` and a terminal result.
- Controlled evaluations check their frozen token, duration, call, and cost
  thresholds after each invocation. Ordinary tasks use one USD authorization;
  their call, token, duration, Agent, and iteration counts remain telemetry.
- One thread-safe controller ledger atomically reserves every invocation before
  launch. For ordinary tasks, that reservation requires the run, phase, Agent,
  attempt, route, model, paired price, price source, and authorization snapshot;
  the ledger itself calculates cost from those frozen terms and provider usage.
  If a replaceable executor raises instead of returning terminal telemetry, the
  controller records an attributable failed execution and settles the reservation
  with unknown token and cost usage. It never drops the call, invents zero usage,
  or lets an active reservation replace the original failure during terminal-report
  assembly.
  Controlled evaluations additionally reserve their fixed call count. Completed
  telemetry is retained before any post-call evaluation threshold or task-cost
  rejection; missing token telemetry and unavailable pricing are counted
  explicitly rather than converted to zero. The sole monetary exception is a
  call whose input, output, cache-read, and cache-write rates are all explicitly
  confirmed as zero: its token counters remain missing while its cost is known
  to be zero.
- An ordinary task cannot make its first model call until every authorized
  route has a frozen paired price or the user explicitly confirms that route
  as zero-cost. Unknown is never converted to zero. Controlled comparisons
  likewise require an explicit paired price table.
- The shared ledger covers Planning, dynamic execution, targeted semantic
  correction, and authorized route switching in one process. Standard
  progress shows recorded spend, authorization remaining, and price source.
  Terminal `budget-ledger.json` preserves every call in reservation order, and
  the human report breaks it down by run, phase, Agent, attempt, route, model,
  token usage, price source, and cost basis. Provider-backed validation remains
  pending.
- Usage is not known before a provider call completes. A provider-side spending
  or quota limit is therefore the hard monetary authorization boundary; the
  controller cannot reverse the cost of the call that crosses a post-call
  threshold.
- The operator must place run state on a disposable or quota-controlled
  filesystem. Docker bind mounts do not provide a portable workspace disk
  quota.
- OpenClaw installation and state isolation does not reserve host or provider
  capacity. A concurrently running program may still share CPU, memory,
  network, Docker, or provider quota with SAT; these are resource-contention
  boundaries, not permission for SAT to control that program.

## External-Action Authorization Boundary

Explicit authority remains required before merge, push, deployment,
publication, external communication, destructive operations, or additional
spending. The current operator or automation may perform an action within
authority already granted for that repository, account, and scope; SAT cannot
create or infer that authority from a completed run. A completed harness run is
an auditable candidate delivery, not authorization for an external side effect.

For the procedure that verifies these boundaries in a controlled
provider-backed evaluation, use
[`phase1-runbook.md`](phase1-runbook.md).


The materialized OpenClaw roster explicitly declares SAT's ownership with
`agents.ownership = "explicit"`, including dynamic teams and single-Agent
Planning configurations. The pinned runtime validates this complete roster;
bootstrap-only validation does not establish multi-Agent compatibility. A failed
configuration preflight retains a bounded, credential-redacted `config_error`
from the runtime's validation paths and projects it into the task self-check.
The Controller continues to block workspace creation when configuration fails.

Local model catalog/auth checks also pass an explicit existing roster owner via
`models list --agent <id>`. They choose an Agent bound to the inspected primary
model, or an existing roster Agent for an approved, unassigned fallback route.
This read-only catalog context does not reassign tasks or create an ambient
execution/heartbeat owner. No model generation is performed by these checks.

The SDK can return `available: null` (or omit that flag) when catalog auth
projection is deferred for an inherited Agent-local credential. SAT then asks
the SDK's `models status --json --check` for the same roster owner and exact
model. A temporary, secret-free inspection config selects only that route;
the saved config and runtime roster are unchanged. The local SDK check must
succeed and identify the requested model. Explicit catalog unavailability,
indeterminate/expired auth, malformed status, and mismatched models remain
blocked. Catalog and deferred auth share one model-inspection deadline.
`--probe` is never enabled, and status stdout/stderr are never projected into
diagnostics because they can contain masked credential fragments.
