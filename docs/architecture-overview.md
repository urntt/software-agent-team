# Architecture Overview

This one-page map is for new contributors. It summarizes the guided execution
lifecycle and the `src/software_agent_team/` modules that own each step.
Durable product decisions stay in [`VISION.md`](../VISION.md). Detailed
Planning, runtime, installation, and contributor contracts stay in the
documents linked below.

## Execution Lifecycle

A normal `sat` run is one Controller-owned transaction:

```text
REQUEST
→ CLARIFICATION
→ PLANNING AND USER APPROVAL
→ MULTI-AGENT EXECUTION
→ DOCKER QUALITY GATES
→ INDEPENDENT REVIEW
→ ATOMIC DELIVERY
```

1. **Clarification.** After local diagnostics, provider setup, and task
   authorization, Planning asks only for product decisions that remain
   material. The user can answer, revise, or cancel before any execution Agent
   is created.
2. **Planning.** The Planner proposes requirements, implementation intent, a
   task-defined Agent team, model routes, evidence, and delivery boundaries.
   The Controller validates that proposal. Only an approved `TeamPlan` may
   start execution.
3. **Multi-agent execution.** The Controller creates the approved Agents,
   schedules their dependency DAG, and records typed submissions, Git
   snapshots, tool evidence, and budget use. Agents write in isolated
   workspaces. Independent Review remains the acceptance authority.
4. **Docker quality gates.** Deterministic project commands run in the pinned
   restricted sandbox before Agent judgment. Failed gates become revision
   evidence and keep the run from being reported as a successful delivery.
5. **Review and decision.** Independent Review Agents inspect the same
   evidence. The Controller accepts, requests a bounded revision, or stops
   with a failure report.
6. **Atomic delivery.** An accepted clean workspace is copied through a
   same-parent staging directory and published with Linux no-replace semantics
   into the new project directory the user chose. SAT reports the exact setup,
   start, and test commands from the accepted `sat-project.json`.

The Controller owns lifecycle transitions, Agent creation, permissions,
scheduling, budgets, and the terminal result. Persisted artifacts, not hidden
chat history, are the handoff boundary. See
[`adaptive-orchestration.md`](adaptive-orchestration.md) and
[`runtime-evidence.md`](runtime-evidence.md).

## Module Map

| Concern | Modules |
| --- | --- |
| CLI entry and guided product flow | `entrypoint.py`, `cli.py`, `_cli_help.py`, `product.py`, `user_configuration.py`, `paths.py` |
| Clarification and Planning | `planning.py`, `planning_normalization.py`, `planning_terminal.py`, `self_check.py` |
| Team, route, and artifact contracts | `teams.py`, `artifacts.py`, `assembly.py`, `responses.py`, `response_corrections.py`, `submissions.py` |
| Controller lifecycle and scheduling | `dynamic_workflow.py`, `dynamic_runner.py`, `scheduling.py`, `run_control.py`, `workflow.py`, `controls.py`, `runtime_controls.py` |
| Agent runtime and evidence | `execution.py`, `invocation.py`, `prompting.py`, `openclaw_runtime.py`, `openclaw_session_evidence.py`, `runtime_configuration.py`, `model_runtime.py`, `model_routing.py` |
| Docker quality gates and Git workspaces | `quality_gates.py`, `git_workspace.py`, `git_policy.py`, `sandbox_lifecycle.py`, `workspace_mounts.py`, `docker_engine.py` |
| Budgets, progress, and terminal display | `budgets.py`, `progress.py`, `reporting.py`, `terminal_dashboard.py`, `terminal_presentation.py`, `terminal_metrics.py` |
| Persistence, identity, install, and release | `artifact_store.py`, `integrity.py`, `state_layout.py`, `schema_compatibility.py`, `versioning.py`, `releases.py`, `managed_install.py`, `updates.py` |

Helper modules such as process leases, configuration compilation, and the
canonical full gate are listed with the complete repository layout in
[`development.md`](development.md). Installation and the verified
`SHA256SUMS` path live in [`installation.md`](installation.md).
