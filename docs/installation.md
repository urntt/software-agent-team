# Installation, Configuration, and Uninstallation

This user and operator guide owns the supported Linux/WSL installation
lifecycle, startup diagnostics, first-run model configuration, user-local
state, export behavior, and removal boundaries. Start with the repository
[`README.md`](../README.md) for the shortest install-to-first-build path.

## External Prerequisites

SAT diagnoses the supported device conditions during installation and startup,
but it cannot grant organizational authorization. Before installation, the
user or organization must decide that the following are permitted:

- Linux, or Windows through WSL;
- Docker running Linux containers;
- Model-provider use and any associated data transfer or cost;
- Generated-code execution inside SAT's restricted containers.

The installer does not install or start an OS-level Docker daemon. Install
Docker first and make a local Linux-container daemon available to the
unprivileged Linux/WSL user. The installer and every `sat` launch check the
selected daemon directly.

An already configured [rootless Docker daemon](https://docs.docker.com/engine/security/rootless/)
is supported without membership in the system `docker` group. Select its
context or set `DOCKER_HOST=unix://$XDG_RUNTIME_DIR/docker.sock` before the
first install. SAT records the canonical local socket and daemon identity;
subsequent `sat`, update, and quality-gate commands use that recorded daemon
even if the shell's Docker context changes. A remote TCP/SSH Docker endpoint
is not an installation target. Rootless mode requires working user namespaces,
`newuidmap`/`newgidmap`, sufficient subordinate UID/GID ranges, and cgroup v2
with systemd delegation that actually enforces memory, PID, and CPU limits.
SAT proves the isolation and limits with a restricted container before
accepting the engine. See the Docker
[rootless setup and limitations](https://docs.docker.com/engine/security/rootless/tips/)
for host prerequisites. SAT does not add users to groups, install or start
Docker, change subordinate-ID allocation, enable lingering, or request sudo.
If the host does not provide those prerequisites, its administrator must
prepare the daemon or you must use a different supported host.

SAT pins Python 3.12, OpenClaw 2026.9.6, OpenClaw's local Node.js 24.19.0
runtime, Python dependencies through `uv.lock`, and the generated-code sandbox
image through `configs/product-policy.json`.

Private runtime setup uses SAT's own dependency-only installer, not a moving
upstream installation script. `configs/toolchain.sh` binds both runtime versions
and the platform-specific Node and OpenClaw package checksums. Downloads must
match before extraction or installation; Node's linked SQLite is also checked.
`configs/openclaw-runtime/package-lock.json` freezes the complete npm tree,
including platform-specific optional packages, with registry archive integrity.
Its checksum and the root manifest checksum are bound by `toolchain.sh`; setup
checks them before `npm ci --ignore-scripts`. Bundled files inherit the containing
OpenClaw archive's integrity. The versioned lifecycle allowlist is empty: no
dependency install/prepare/postinstall script is authorized. The supported SAT
text-model and sandbox-helper paths are verified with the real pinned runtime;
unrelated native integrations are outside that compatibility claim. Installed
package versions are checked before the private launcher is published. A changed
lock requires a fresh application-version runtime, preserving the previous tree
on failure. Existing matching dependencies are reused only with their frozen
manifest/lock identity.

When uv is absent, bootstrap and checkout setup use the same helper to download
uv `0.12.0` from a versioned GitHub release and verify the architecture-specific
SHA-256 before executing its binary. They never execute a downloaded installer
script. Existing shared uv executables, including an explicit `UV_BIN`, are
retained; the helper publishes only an absent target and does not modify shell
profiles or replace shared tools.
No Gateway discovery, refresh, restart, or onboarding runs during setup. The
private launcher is published only after dependency version checks succeed.
The installer also removes inherited system-service state roots and Node preload
settings before dependency probes and package installation. Node's
compile cache lives at `.sat/openclaw/compile-cache/`, owned by the installing
user with mode `0700`. Setup refreshes an existing private launcher without
reinstalling matching dependencies. Each launch validates this cache before
executing Node; a symlink, foreign owner, or unsafe permissions fails safely
without changing the suspect path. SAT ignores ambient `NODE_COMPILE_CACHE`
and `NODE_DISABLE_COMPILE_CACHE` settings and never adopts the shared temporary
Node cache. Raw dependency probes and custom evaluation executables run with
caching disabled unless SAT's private launcher enables its owned cache.

SAT never adopts an OpenClaw installation that predates SAT. Its pinned binary
and Node.js runtime live under the marked application-private
`.sat/openclaw/` directory. Provider configuration, credentials, sessions, and
session caches live under SAT's separately owned user-state root. The disposable
Node compile cache belongs to the private installation instead: removing that
installation removes its compile cache, not another runtime's cache. It is not
part of a configuration or run-data export. An OpenClaw binary,
Gateway, config, credential store, profile, or state directory anywhere else
is neither probed nor modified, even when it is compatible and already
configured. SAT runs role calls in OpenClaw local mode, so it does not attach
to, stop, or reconfigure an already running Gateway.

This is a state and ownership guarantee, not a reservation of shared hardware
or provider capacity. Concurrent programs can still compete for CPU, memory,
network bandwidth, Docker capacity, or a provider quota when the user gives
them access to the same external resources.

## Managed One-Command Installation

Run this command as a normal Linux/WSL user:

```bash
bash -o pipefail -c 'curl -fsSL \
  https://github.com/urntt/software-agent-team/releases/latest/download/bootstrap.sh \
  | bash' && exec "${SHELL:-/bin/bash}" -l
```

To inspect the published assets before executing the bootstrap, download them,
verify the release checksums, and then run the verified script:

```bash
release=https://github.com/urntt/software-agent-team/releases/latest/download
curl -fsSLO "$release/SHA256SUMS"
curl -fsSLO "$release/bootstrap.sh"
curl -fsSLO "$release/sat-release.json"
sha256sum --check SHA256SUMS
bash bootstrap.sh && exec "${SHELL:-/bin/bash}" -l
```

`SHA256SUMS` lists the SHA-256 digests of `bootstrap.sh` and
`sat-release.json`. Perform the download and check in an empty directory. A
failed `sha256sum --check` stops the install before `bootstrap.sh` runs. The
one-command `curl | bash` path above remains the shortest supported install.

The final login-shell step activates the standard user-local command path on a
new device. The only next product command is:

```bash
sat
```

The published bootstrap asset binds its shell entry point and temporary helper
to the same exact release tag and full Git revision. The stable release API
lookup is pinned to that tag; moving `main` cannot change this transaction.
The development checkout's `scripts/bootstrap.sh` is a template and refuses a
stable install until rendered for a published release.

The bootstrap:

1. Checks Linux/WSL, unprivileged identity, Git, curl, and safe target paths;
2. Downloads and verifies the temporary helper at the asset's release tag;
3. Resolves the latest published stable release to one SemVer, full source
   revision, tag, source-archive digest, and schema-support manifest;
4. Uses that verified manifest and the code-owned state layout to reject any
   already-known schema or ownership incompatibility before cloning, runtime
   setup, or image construction;
5. Clones that immutable target into SAT-owned version storage and runs all
   installation checks before changing the active application;
6. Atomically activates the verified version through
   `${XDG_DATA_HOME:-$HOME/.local/share}/software-agent-team/app`, records its
   provenance and selected Docker engine, and removes the temporary helper.

The installation then:

- Checks architecture, required commands, Docker access, and Linux-container
  mode;
- Bootstraps uv and prepares the Python toolchain plus a marked SAT-private
  OpenClaw runtime when needed;
- Synchronizes the locked SAT environment;
- Builds and resolves the pinned sandbox image with SAT ownership and exact
  configured-reference labels, then starts a restricted probe,
  executes the immutable Reviewer probe runner's self-test inside it, verifies
  that the container remains alive, and removes it; the image also contains the
  pinned `uv` used by bounded Reviewer probes of generated-project commands;
- Runs focused offline configuration and CLI installation checks;
- Creates `$HOME/.local/bin/sat` and `$HOME/.local/bin/sat-uninstall` without
  overwriting unrelated commands;
- Reports the exact application, launcher, runtime, and image identities.

The managed path does not run repository formatting, lint, or the complete
developer test suite on the user's device. Those checks remain mandatory for
contributors and CI through `make check`.

The process is idempotent for the same owned installation. Advanced operators
may override `SAT_INSTALL_ROOT`, `SAT_REPOSITORY_URL`, `SAT_BIN_DIR`, or
`UV_BIN`, but those are not normal first-use questions. A custom application
path receives a dedicated hidden sidecar root for version storage and locks;
SAT never claims a generic sibling such as `versions/`. `SAT_INSTALL_CHANNEL`
may explicitly select `dev`, and only that channel accepts `SAT_INSTALL_REF`.
`SAT_RELEASE_API_URL` is an advanced stable-release resolver override.
The OpenClaw prefix is intentionally not configurable: accepting an arbitrary
prefix would allow installation to mutate a pre-existing OpenClaw runtime.

Rerunning the same one-command bootstrap is also the recovery path when an
installed predecessor cannot complete its own updater. The freshly downloaded
helper supplies the current transaction engine, but it still resolves and
installs the requested immutable target and preserves the active installation
until that target proves compatibility. Recovery never requires deleting a run
lock, configuration, provider state, or prior release.

If this early check reports that the advertised target cannot consume current
persisted state, stop every SAT task first. Keep the old evidence by renaming
the complete state root to a new, nonexistent sibling directory, or use a SAT
release or explicit migration that can read it. A backup must remain outside
the active state root: creating `old-runs-backup/` or another ad hoc child there
makes the lifecycle incomplete and correctly blocks both startup and uninstall.
The early manifest check can only reject an incompatibility it can already
prove. The fully installed candidate still runs its own authoritative scanner
before activation, so a future layout unknown to the bootstrap helper remains
fail closed.

If Docker, a download, or an offline check interrupts installation, correct the
reported condition and rerun the same command. A lifecycle ownership marker
makes that retry distinguish SAT staging from unrelated files. The current
application link and installation record do not change until the candidate has
completed setup and verification; a failed activation restores both. User
configuration and state remain outside version storage. A sandbox image that
builds but exits before OpenClaw can execute tools is rejected before SAT
reports installation success or creates a new launcher.

The staged installer removes the invoking process's `VIRTUAL_ENV` only from its
child environment so uv resolves the candidate's own `.venv`; it preserves
other explicitly supplied environment such as proxy settings, and it does not
modify the caller's shell or another virtual environment on disk.

If the stable release endpoint returns HTTP 404, SAT reports that the stable
channel has no published or accessible verified release and stops without
substituting `main`. Development evaluators may deliberately choose the separate
dev channel:

```bash
curl -fsSL \
  https://raw.githubusercontent.com/urntt/software-agent-team/main/scripts/bootstrap.sh \
  | env SAT_INSTALL_CHANNEL=dev bash
```

For a reproducible candidate rehearsal, also set `SAT_INSTALL_REF` to its full
Git revision. This is an explicit channel choice, not a recovery fallback; a
normal user should wait for a published stable release.

Contributors installing from a source checkout should follow
[`Checkout Installation`](development.md#checkout-installation) instead.

## First Launch

Run `sat` in a directory that may receive one new project child:

```bash
mkdir -p "$HOME/projects"
cd "$HOME/projects"
sat
```

SAT first performs a fast, non-provider startup inspection covering:

- Linux/WSL and supported x86-64 or ARM64 architecture;
- Non-root UID and GID;
- A writable real project-parent directory;
- Git and Docker commands;
- The pinned OpenClaw runtime;
- Docker daemon access and the pinned sandbox image;
- Available storage plus Linux/cgroup memory and PID headroom for at least one
  policy-bounded sandbox;
- Existing OpenClaw containers whose bind mounts prove that they belong to
  SAT's state boundary, reported without inspecting or changing another
  OpenClaw installation;
- Active, orphaned, and stale SAT provider-process leases, identified by PID,
  process group, and Linux process start time rather than PID alone;
- `sat` launcher visibility.

Every failed condition includes a corrective action. SAT does not rebuild the
toolchain or image during normal startup; a missing installed component points
back to the installer.

If task admission or approved-plan readiness is not ready, SAT stops before
the next model call, Agent creation, source preparation, or workspace mutation.
The foreground prompt lets the user apply the reported remediation and recheck
the same task. A changed observation appends a new immutable self-check
revision: only the changed result and its transitive dependents receive fresh
evidence, while unrelated results retain their original evidence and
timestamps. A recheck with no changed input creates no duplicate revision.

Before Planning's first model call, SAT materializes and checks every configured
profile in the finite bootstrap route chain. A missing fallback therefore stops
before any provider request instead of appearing only after the primary fails.

After the user approves the plan and before the first runtime Agent call, the run
preflight repeats the restricted container and tool-execution probe against the
exact immutable image ID recorded for that run. It also verifies that every
route authorized by the approved TeamPlan
resolve through the run-scoped catalog and SAT's isolated auth boundary. These
checks catch a stale container or unresolved primary or fallback route before
spending provider tokens.

SAT prints a status message before each potentially cold local catalog wait.
Model inspection may take up to 90 seconds per selected route; ordinary local
preflight commands retain a 30-second limit. Both values are recorded as
infrastructure-check settings and are independent of the timeout later granted
to any Agent. If model inspection times out, SAT identifies that exact phase,
states that no provider request was made, and stops before creating an Agent.
If the SDK catalog defers its auth-availability flag, SAT completes the same
bounded check with the SDK's local auth/runtime readiness command. It makes no
provider request and does not display credential-bearing status output.

OpenClaw keeps role sandboxes alive for session reuse by default. SAT's run
sessions are unique and immutable, so SAT removes the exact run-scoped role
containers before returning a completed or failed result, and also attempts
the same cleanup after interruption. Selection requires both SAT's exact
session key and a bind mount inside SAT-owned state or the run workspace; an
existing OpenClaw installation is never a cleanup target.
At the next task admission, SAT also performs a read-only inventory of any
such containers that already exist. It distinguishes running from stopped
resources and shows exact abbreviated container IDs. This observation never
silently removes a container because another foreground SAT process may still
own a running task.

SAT persists a private lease immediately after each isolated OpenClaw child is
started and removes it after that exact child reaches a terminal state. A new
foreground process can therefore distinguish a concurrently active invocation
from a proven orphan whose controller identity no longer exists. PID reuse is
classified as a stale lease and is never signalled. Inspect without changing
anything, or explicitly recover only proven remnants:

```bash
sat cleanup
sat cleanup --orphans
```

Recovery first terminates the exact orphaned process group, then revalidates
and removes only containers with the leased session key and a bind mount under
SAT's owned state root. Active leases and resources outside that root are left
unchanged. If Docker cleanup fails, the lease remains so the operation can be
retried rather than losing its ownership evidence. Recovery holds a Linux
pidfd across signalling so a PID or process-group reuse race cannot redirect
the action; without pidfd support it fails closed.

On the first configured run, SAT then:

1. Explains that SAT uses its own isolated OpenClaw provider state and that any
   existing OpenClaw remains untouched;
2. Creates a private staged copy of SAT's isolated provider state and offers to
   open OpenClaw-native credential setup there;
3. Reads only the staged isolated default model without probing the provider
   and asks the user to confirm or replace the exact `provider/model` reference;
4. Compiles the selected route into SAT's transport-neutral, secret-free runtime
   profile and checks its schema, endpoint policy, required capabilities, and
   exact local catalog/auth identity without generating content;
5. Atomically commits the validated SAT profile and staged provider state. A
   failure or cancellation before activation completes restores both previous
   authorities, including their file bytes and permissions. Recovery storage is
   reserved before either changes; interruption after a directory rename is
   recovered from the actual owned paths. If recovery itself fails, SAT reports
   the retained backup location rather than deleting the original provider state;
6. Reports local readiness separately, then offers one explicit minimal provider
   smoke check, disabled by default because it can incur usage;
7. Asks what the user wants to build;
8. States the current small-project Python 3.12 execution profile and asks the
   user to confirm that runtime boundary;
9. Asks for one new direct child project directory;
10. Shows the request, destination, exact model, and provider-usage consequence;
11. Requires explicit authorization before model-backed Planning;
12. Preflights the finite default-first route chain authorized for both
    clarification and Planning, then uses the active route through the read-only
    bootstrap capability for bounded material clarification, with elapsed
    model-wait heartbeats and visible response validation or bounded repair. An
    attributable provider failure may switch to the next preflighted route only
    after the failed call's cost is settled and no accepted or pending typed
    submission exists;
13. Shows one complete requirements, implementation, Dynamic Team, dependency,
    permission, model, timeout, concurrency, iteration, and budget overview;
14. Lets the user approve, request a natural-language revision, make a supported
    safe edit, or cancel before any execution Agent is created.

Interactive text is validated before it enters Planning evidence. If the terminal
supplies an invalid Unicode byte sequence, SAT explains the affected field and
asks for that answer again instead of exposing a schema-validation traceback.

Declining the profile or Planning authorization exits without a model request.
Cancelling Planning preserves its evidence but creates no execution run or
delivered project.

The optional provider smoke check has a 180-second infrastructure ceiling. SAT
launches it inside a Linux child-subreaper boundary, assigns a private inherited
process identity, and verifies PID start times before signalling. If the check
times out, SAT stops the original process and any descendant that created a new
session, reports the exact timeout, and directs the user to check provider and
network availability before retrying with `sat configure`. A process-boundary
failure is reported separately and never presented as a provider response.
If OpenClaw returns a non-zero provider result, SAT prefers its nested JSON
error code, status, and message, removes the configured environment credential,
strips terminal control characters, and limits the displayed detail. Empty or
unstructured failures retain a bounded generic fallback, so a provider error
cannot echo an API key or inject terminal control sequences.

## Saved Configuration

SAT configuration is stored atomically with mode `0600` at:

```text
${XDG_CONFIG_HOME:-$HOME/.config}/software-agent-team/config.json
```

Schema version 11 stores one or more secret-free model profiles, the default
bootstrap profile, strict or policy routing, optional capability and stage
overrides, and the only currently supported runtime switch condition:
`provider_failure`. A profile contains a canonical OpenClaw `provider/model`,
one versioned runtime profile and its canonical SHA-256 digest, its authorized
SAT Agent capabilities, deterministic integer priority, paired
input/output prices with their source and observation time, separate cache
read/write prices with their own source and observation time, and context-window
capacity with its source and observation time. The runtime profile declares the
provider-native model ID, native/remote/local endpoint class, API transport,
base URL where applicable, credential reference, context and output limits,
modalities, and relevant tool/streaming capabilities. It never contains a
credential value.

Setup discovers non-secret facts from the isolated runtime when possible,
displays them, and lets the user correct prices. It asks for context only when
discovery fails and never treats an unknown price as zero. Ordinary input
excludes cached input; output already includes billable reasoning. If the
catalog omits cache prices, SAT asks for both rates before the first task call.
Enter zero for cache writes only when that route does not bill that bucket
separately. The explicit zero confirmation is not a substitute for missing
usage evidence.

Before task authorization, the route summary shows all four frozen rates
(uncached input, output, cache read, and cache write), including the independent
ordinary and cache price sources. Blank input is not zero; unknown rates require
completion, and entering two zero rates requires explicit confirmation before
that price pair can be authorized.

Advanced configuration can set cache rates without a dialogue:

```bash
sat configure --non-interactive --profile-cache-pricing default=0.10,0
```

The example rates are illustrative, not provider pricing advice.

The same configuration may contain a positive adaptive `max_concurrency`;
`compact`, `standard`, or `detailed` progress visibility; `auto`, `live`, or
`log` display; and `auto`, `always`, or `never` color. `auto` uses a bounded,
colored live panel only on a capable TTY. Non-TTY output and `TERM=dumb` fall
back to deterministic append-only lines without terminal control sequences. The
guided first-use flow writes one strict default profile and uses controller
defaults for other fields. Existing schema-v1 through schema-v10 values migrate
one way into schema 11; old price pairs are preserved and missing cache prices
must be completed before another task, not silently set to zero;
the former scalar model and price fields become the default profile rather
than a second source of truth.

Before each task's first model call, SAT refreshes every authorized route and
freezes a task-scoped metadata snapshot. It then asks for one maximum total
model spend in USD and, separately, whether to set a whole-run deadline; no
deadline is the recommended default. Calls, tokens, Agent count, Reviewer
count, iterations, and cumulative Agent duration are measured but are not
separate ordinary-product limits.

Before each paid call, the task ledger atomically reserves estimated spend
against that USD authorization, including reservations held by other active
calls. One provider request's token limits do not bound a tool-loop invocation,
so every paid invocation conservatively occupies all remaining authorization
until it settles. Other paid Agents wait and recheck cancellation; a confirmed-free
route occupies none. An invocation can exceed its local authorization before
usage returns, so this policy is not a provider billing cap. Configure a provider-side
spending or quota limit if a hard billing boundary is required.
When a frozen single-request token bound is available, a remaining authorization
below that estimate refuses another paid launch instead of starting with a smaller
reservation. The bound is conservative, rather than a prediction of the next prompt.

The normal first-run wizard stores only one strict default model profile in SAT
configuration and uses checked-in runtime defaults. Credential entry and
persistence remain owned by OpenClaw, but its state is isolated at:

```text
${SAT_STATE_ROOT:-${XDG_STATE_HOME:-$HOME/.local/state}/software-agent-team}/openclaw/
```

This directory is not shared with `~/.openclaw` or any caller-selected
OpenClaw profile. Credentials may instead come from a trusted caller
environment. They are excluded from SAT configuration, exports, generated
projects, and run evidence.

Every saved route compiles through one runtime-profile registry. An
OpenClaw-native route delegates transport and authentication to SAT's isolated
OpenClaw state. A reviewed SAT preset or user-supplied remote/local route
instead records an explicit API, endpoint class, base URL, provider-native model
ID, capabilities, and only a credential reference. The same frozen profile and
digest drive setup validation, later startup checks, provider smoke, Planning,
dynamic execution, telemetry validation, and reports. There is no
consumer-specific model-name fallback.

The accepted transport values are `openai-completions`, `openai-responses`,
`openai-chatgpt-responses`, `anthropic-messages`, `google-generative-ai`,
`google-vertex`, `github-copilot`, `bedrock-converse-stream`, `ollama`, and
`azure-openai-responses`. A custom route must explicitly declare tool support.
Remote endpoints require HTTPS, a public host, and a non-empty credential
environment variable; embedded credentials, query strings, fragments, and
private hosts are rejected. Local endpoints require an explicit `local` marker
and an HTTP(S) loopback or private host. Declaring a local provider does not
grant network access to Agent sandboxes.

The persistent `openclaw.json` file is optional. SAT materializes a private,
temporary, secret-free effective configuration from the frozen profile for each
local check or invocation. A present symlink or non-regular private config is
rejected. Credential values remain in OpenClaw's private auth store or the
trusted caller environment and never enter the effective config, profile, or
digest.

Configuration staging preserves npm-managed internal links without following
their targets. A plugin's `node_modules/openclaw` peer may refer to a previous
marked SAT runtime, including the former global Node installation layout. When
normal upgrades have retired that application, SAT verifies the current active
managed lifecycle and requires the missing release to be a direct sibling in
that same version storage. Only a recognized SDK package path qualifies; the
staged copy binds the peer to the current marked private SDK without following
or recreating the retired target. An unowned or unrelated missing target fails
closed.
Internal links become relative so they remain valid after activation. Links in
configuration, credentials, sessions, or npm entries that escape these boundaries
are refused with the affected path. Catalog failures retain a bounded, redacted
runtime diagnostic; a nonzero local catalog exit is not a provider outage.

Before provider prompts, configuration staging checks for historical SQLite
state. With SAT inactive, it delegates shared-state and agent-schema/media
migration to the pinned SDK's Doctor migration owners. The migration runs as
the current user in the verified local sandbox image, with networking disabled,
the SDK mounted read-only, and only the uncommitted private-state copy writable.
Caller credentials are not passed to that container. Unknown database registry
targets and newer schemas are refused; cancellation or failure preserves live
state. The original configuration and credentials change only after local
validation and transaction commit. A cleanup failure retains the exact candidate
and container identity for recovery instead of deleting a mounted tree.
This does not require an `openclaw` command on the global PATH.

Reconfigure or inspect the secret-free values with:

```bash
sat configure
sat configure --show
```

The pinned OpenClaw DeepSeek plugin currently selects
`deepseek/deepseek-v4-flash` during guided setup. SAT reviews that exact route's
transport and tool capability while leaving authentication in the isolated
OpenClaw credential store, so the completed wizard does not also require a
`DEEPSEEK_API_KEY` environment variable. This review does not extend to another
DeepSeek model ID or a custom provider that happens to use the same endpoint.

An OpenClaw-native route or reviewed SAT preset otherwise needs only a model.
For example, the separate DeepSeek V4.1 Flash preset uses
`DEEPSEEK_API_KEY` from the trusted caller environment:

```bash
export DEEPSEEK_API_KEY='<provider key>'
sat configure --non-interactive --model deepseek/deepseek-flash
```

The reviewed stable Gemini Flash presets similarly use `GEMINI_API_KEY` from
the trusted caller environment. They add the exact selected model to the pinned
OpenClaw catalog, use the native Google Generative AI transport, and select
`medium` thinking for provider smoke and Agent invocations. The reviewed model
IDs are `gemini-3.1-flash-lite`, `gemini-3.5-flash-lite`,
`gemini-3.5-flash`, `gemini-3.6-flash`, `gemini-3.7-flash`, and
`gemini-3.8-flash`; the last two reject OpenClaw's `minimal` one-shot default:

```bash
export GEMINI_API_KEY='<provider key>'
sat configure --non-interactive --model google/gemini-3.8-flash
```

Each preset applies only to its listed exact `google/...` reference. SAT does
not infer the transport, limits, or capabilities of another Google model.

Configure a custom OpenAI Responses endpoint through the same ordinary command,
without editing a run JSON or adding model-specific Python code:

```bash
export QWEN_API_KEY='<provider key>'
sat configure --non-interactive \
  --model private/qwen \
  --profile-api default=openai-responses \
  --profile-endpoint-kind default=remote \
  --profile-base-url default=https://models.example/v1 \
  --profile-native-model-id default=qwen-runtime-id \
  --profile-credential-env default=QWEN_API_KEY \
  --profile-context-window-tokens default=120000 \
  --profile-max-output-tokens default=16384 \
  --profile-input-modalities default=text \
  --profile-supports-tools default=true
```

Use `anthropic-messages` in `--profile-api` for an Anthropic Messages endpoint.
A local Ollama route uses `--profile-api default=ollama`,
`--profile-endpoint-kind default=local`, and a local URL such as
`--profile-base-url default=http://127.0.0.1:11434`; it does not require a
credential flag unless that local service does.

Both interactive and non-interactive configuration validate every resulting
profile before saving. A successful command prints `local routes validated;
live check not run`; it has not spent provider tokens. A missing credential,
unknown transport, unsafe endpoint, absent tool capability, unavailable exact
model route, cancellation, or other validation failure prints no success and
preserves the previous configuration. Every later launch repeats the same local
validation without reopening setup while all saved routes remain ready. If a
saved route becomes unavailable, SAT enters explicit repair; the saved model
remains the proposed value even when OpenClaw reports a different default, so
pressing Enter cannot silently switch providers or models.

Pricing, additional model profiles, route policy, adaptive maximum concurrency,
and progress presentation are advanced configuration and are not part of normal
first-use setup. For example:

```bash
sat configure --non-interactive --model provider/model \
  --max-concurrency 4 \
  --progress-visibility detailed \
  --progress-display log \
  --progress-color never
```

This sets a scheduling cap and restores detailed append-only plain progress;
dependency readiness and
shared-workspace writer safety may reduce actual concurrency. Fixed-evaluation
verification concurrency
remains a separate `sat run` option documented in the
[`Phase 1 evaluation runbook`](phase1-runbook.md). When no trustworthy price is
available, task admission asks the user to supply it or explicitly confirm a
zero-cost route before the first model call rather than
inventing `$0.00`.

For only the next guided run, leave the saved configuration unchanged and use:

```bash
sat --progress-visibility detailed --progress-display log --progress-color never
```

SAT calls this the **append-only log display** because every visible terminal
update becomes a new line. It is distinct from the complete persisted event
journal, which SAT records in every display mode.

To make that presentation the saved default for an existing configuration:

```bash
sat configure --non-interactive \
  --progress-visibility detailed \
  --progress-display log \
  --progress-color never
```

An advanced policy-routing example is:

```bash
sat configure --non-interactive \
  --routing-mode policy \
  --add-model-profile fast=provider/fast-model \
  --profile-capabilities fast=implementation,integration,testing,review \
  --profile-priority fast=10 \
  --route-capability implementation=fast \
  --allow-provider-switch
```

The default profile starts bootstrap clarification and Planning. When provider
failure switching is authorized, profiles that support both bootstrap
capabilities form one finite priority-ordered fallback chain and are all
preflighted before Planning starts.

For each runtime Agent, the controller resolves Agent edit, stage override,
capability override, default-profile support, then lowest numeric eligible
priority. The Planning overview exposes the resulting primary route, reason,
finite configured fallback list, and pricing before approval. A fallback is not a silent retry:
it must be in that Agent's approved assignment, is used only after an
attributable provider failure, consumes the run call budget, and is recorded
with the failed call and possible cost consequence. Planning additionally
requires settled cost and no accepted, stored, or pending typed submission;
otherwise it fails closed on the current route. `--clear-model-routing`
returns configuration to one strict default profile.

Set an absolute `SAT_CONFIG_PATH` only when the configuration location must be
overridden. Keep the same value set for later `sat` and `sat uninstall`
commands.

## Product State and Delivery

Internal product data lives beneath:

```text
${XDG_STATE_HOME:-$HOME/.local/state}/software-agent-team/
```

Its separate `planning/`, `runs/`, `workspaces/`, `sources/`, and `openclaw/`
directories contain write-once Planning and run evidence, isolated Agent
clones, trusted seed repositories, and SAT's isolated OpenClaw state. Use an
absolute `SAT_STATE_ROOT` only for a deliberate state-location override. SAT
creates an exact ownership marker and refuses to adopt an existing unowned
directory, so an override cannot make an arbitrary OpenClaw or user directory
eligible for writes, export, or purge.

Before changing permissions or reading provider configuration, startup checks
the state root, ownership marker, every code-owned category, and any unknown
top-level entry. A category owned by another UID is reported with its exact
path and observed/expected UID instead of surfacing a raw `Operation not
permitted` exception. Stop active SAT tasks and have the operating-system
administrator restore that exact SAT path to the invoking user, then retry.
SAT does not automatically change ownership, delete old evidence, or ignore an
unknown category.

SAT generates every run ID and internal path after confirmation. The model
works only in the isolated workspace. A completed, accepted workspace is copied
through a same-parent staging directory and published with Linux no-replace
semantics into the new project child chosen by the user. SAT refuses a
destination that exists initially or appears during the build, and never
presents a failed workspace as a successful delivery. A filesystem that cannot
provide atomic no-replace publication fails safely instead of falling back to
an overwrite-prone operation.

The terminal result reports status, destination, summary, acceptance count,
elapsed time, report path, limitations or unresolved findings, and exact
project setup, start, and test commands. Those commands come from the accepted
project's validated `sat-project.json`; SAT does not assume a task domain, Web
framework, or fixed application entry point.

## Updating an Installation

Check the current release and source provenance locally:

```bash
sat --version
sat version
sat version --json
```

The short form prints the release plus an exact-revision suffix when one is
available. The detailed form separates the numeric release, full Git revision,
dirty state, install mode, managed channel, artifact digest, and provenance
status, followed by the readable interval for each independently versioned
persisted schema family. These commands do not contact an update endpoint.

Check the currently selected managed channel without mutation:

```bash
sat update --check
sat channel status
```

Apply an available target with an interactive confirmation:

```bash
sat update
```

`sat update --yes` is the explicit non-interactive form. Stable update
availability compares only the numeric release version. A different Git
revision bound to the same stable number is an identity conflict, not an update
to accept. Dev-channel checks may report an exact ref revision change, but that
commit-only drift is not a normal stable update notification.

The managed installation records the exact local Docker socket, daemon ID,
owner, and cgroup mode with the active release. An update keeps that engine even
if your shell selects another context. When an older updater activates a release
that introduces the engine record, the staged candidate leaves a private
engine snapshot; the first normal command verifies it and atomically upgrades
the legacy record. `sat --version` stays read-only and does not perform that
migration. If the recorded daemon has been replaced, SAT refuses Docker work
rather than silently adopting the new one. Preserve configuration and data with
`sat uninstall`, then install against the intended daemon to establish a new
binding.

Switching channels is separate and always explicit:

```bash
sat channel switch dev
sat channel switch dev --ref <branch-tag-or-full-commit>
sat channel switch stable
```

An explicit dev `--ref` also retargets an installation that is already on the
dev channel. SAT resolves and displays the exact commit before confirmation;
if the ref still resolves to the installed revision, it makes no change. With
no `--ref`, switching to the already active channel is a local no-op and
`sat update` remains the command that refreshes its recorded target.

Install, update, and channel switch use one transaction: validate lifecycle
ownership, resolve an immutable target, show the current and target identities,
obtain confirmation, hold the exclusive lifecycle lock, apply the stable
manifest's read-only fast preflight, claim the immutable
final release path before creating path-bound Python or OpenClaw runtime files,
and install and verify the complete application there. The verified candidate,
not the older active updater, then runs its versioned read-only compatibility
entry point against every persisted schema family. The transaction engine
requires one strict result bound to the candidate revision and the advertised
complete schema registry. The candidate also interprets persisted run phases
with its own lifecycle enum and reports every active run identity. Only then may
the transaction engine atomically replace the logical application link and
installation record. A missing, malformed, inconsistent, failed, mismatched, or
active-run result stops activation.

Candidate schema discovery recognizes the owner-bound, empty `runs/.lock` file
as RunStore coordination metadata rather than a run. It still rejects unsafe
lock shapes, unknown root entries, invalid run identities, and run directories
without the required `run.json` instead of broadly ignoring non-schema files.
Every managed bare `sat` holds the shared form of the same lifecycle lock from
task entry through terminal cleanup. Activation therefore cannot pass an
admitted task, a new task cannot enter during activation, and a process that
loaded an inactive predecessor is told to rerun `sat` instead of continuing
under mixed versions. Kernel process exit releases the lease after a crash.
SAT then executes the final user-facing launcher; failure restores the prior
link and record and removes only launchers created by that transaction. An
active run, unsupported newer state, conflicting launcher, source drift, or
failed candidate stops
before activation. If activation itself fails, the previous link, record, and
sandbox-image tag are restored. A successful change retains the active
application and one direct predecessor, then removes only older direct version
directories whose managed marker proves ownership. The target records the
active predecessor and candidate image references independently before it
changes Docker state. Before a staged installer may move an existing mutable
image tag, the transaction pins the exact predecessor under a unique temporary
local rollback reference. It removes that reference only after activation or
rollback has settled. A cached sandbox container can prevent Docker from
removing the last predecessor tag. This defers reclamation rather than failing
a verified activation: the handoff retains the exact temporary reference and
immutable image identity, and subsequent startup retries removal after those
containers release the image. Before another installer writes its handoff, SAT
moves outstanding transactions intact to separate transaction identities. The
active updater retries those records even after their original release or
channel has changed; an old candidate need not remain active. Older targets'
original handoffs remain readable: the updater keeps its added rollback anchor
in a separate transaction record instead of adding an unsupported field to the
old target's handoff. SAT never forces image deletion. Activation owns
image rollback once under the update lock; if recovery also fails, diagnostics
retain both bounded activation and rollback causes. If staging and image
rollback both fail, the installer reports both bounded install-owned causes. When both releases use one mutable
reference, it removes
the superseded image only when both SAT labels match that reference and the
exact image has neither a remaining tag nor a container reference. When the
reference changes, the tagged predecessor lineage remains available to the
retained rollback application; only detached legacy roots carrying the exact
old reference are eligible for cleanup. The stage records each relevant
immutable parent chain before the build and the candidate chain afterward.
Cleanup stops before any retained ancestry, tag, container reference, or child
outside the recorded removal chain. Each exact removal disables Docker's
recursive parent pruning, so the daemon cannot cross the verified plan
boundary. An older installation whose legacy parent metadata already ends at a
missing image record can still upgrade: capture stops at that absent boundary
and never invents or deletes the missing history. This also removes attributable
legacy-builder label and command intermediates without a broad prune.
Unattributable roots, shared ancestors, and foreign Docker resources remain
untouched. Failed activation applies the same rule in reverse after restoring
the previous tag. User configuration and isolated provider state are not
rewritten.

These commands operate only on a verified managed installation. A contributor
or other source checkout receives an explicit refusal instead of an implicit
Git mutation. It follows the workflow in
[`development.md`](development.md#checkout-installation).

For a contributor checkout, follow the update workflow in
[`development.md`](development.md#checkout-installation).

## Guided Uninstallation

`sat uninstall` is the canonical command. The existing `sat-uninstall` launcher
remains a compatibility alias to the same ownership-bound script until SAT 1.0;
it will be removed in that major release. It has no separate removal logic.
Releases predating the subcommand use this compatibility launcher.

Run from any directory:

```bash
sat uninstall
```

The default removes SAT launchers and the complete marked managed application,
including retained versions and each version's private OpenClaw binary. A
source checkout is preserved after its checkout-local environment and private
runtime are removed. Before changing files, a managed uninstall binds the
active release marker, lifecycle-root marker, installation record, logical
application link, and recorded launchers; every installation mode refuses an
active run, active or orphaned provider process, and a concurrent managed
install/update. By default it preserves:

- SAT configuration;
- Planning and self-check evidence, generated runs, workspaces, and trusted
  sources;
- SAT's isolated OpenClaw provider configuration, credentials, and sessions;
- Every OpenClaw installation and profile outside SAT;
- uv and its managed Python installation;
- Docker and the sandbox image.

Export configuration and generated state first with:

```bash
sat uninstall --export-to "$HOME/sat-backup" --yes
```

The new absolute destination must not already exist and must be outside the
application, managed lifecycle root, and SAT state. The export can contain
`configuration/config.json`, `data/planning/`, `data/self-checks/`,
`data/runs/`, `data/workspaces/`, `data/sources/`, and `EXPORT.txt`. Provider
credentials and ephemeral process leases remain excluded.

Deletion requires explicit purge flags and may follow the same export:

```bash
sat uninstall \
  --export-to "$HOME/sat-backup" \
  --purge-config \
  --purge-data \
  --yes
```

SAT's isolated provider state has its own choice because it contains secrets
and is intentionally excluded from export:

```bash
sat uninstall --purge-provider-state --yes
```

That flag can delete only the `openclaw/` child of a validated SAT-owned state
root. It cannot select or delete `~/.openclaw`, a named OpenClaw profile, or
another installation.

Without a terminal, `--yes` is required. Use `sat uninstall --help` to review
all keep, purge, export, and confirmation options. `make uninstall` invokes the
same script from a contributor checkout.

## Ownership and Recovery Boundaries

Uninstallation removes only SAT's marked private OpenClaw binary. SAT's
isolated provider state is preserved unless `--purge-provider-state` is
explicitly selected. Every other OpenClaw binary, running process, Gateway,
profile, configuration, credential, and session remains outside the ownership
boundary. uv, Docker, and the sandbox image are also preserved. The uninstaller
deletes managed version storage only when regular root, release, and install
records agree on the exact active identity and owned paths; it refuses missing,
symbolic, invalid, or mismatched metadata. It also refuses symbolic
configuration or state targets and a missing or mismatched state-ownership
marker before export or purge.

One code-owned state-category manifest defines every SAT state directory and
whether it belongs to generated data, isolated provider state, or ephemeral
lifecycle state. One inspector decides whether a layout is safe to consume, and
each caller projects its own next step from that decision: startup asks you to
make a state root usable, while uninstall asks you to make the existing one
removable. An uninstall that cannot prove ownership therefore reports how to
remove or restore that exact directory, and never suggests selecting another
`SAT_STATE_ROOT`.

Product state creation, export, purge, and completeness tests all consume that
manifest. The uninstaller performs a read-only validation of
the complete manifest and process/run liveness before compatibility repair or
deletion. `--purge-data` therefore includes self-check evidence, while inactive
process leases are never exported and are removed with the application. When
data and provider state are both purged, the ownership marker and empty state
root are removed too. An unknown future category fails closed instead of being
silently preserved under a successful full-purge message.

Older Docker bind setup may also have left empty, root-owned SDK skill directories
under `openclaw/sandbox/skills-workspaces/`. Before provider configuration staging
or an explicitly selected provider purge, SAT verifies the state owner, inactive
runs/processes/sandboxes, each exact directory identity, and the known empty
mountpoint shape. A fixed, networkless helper in the verified local quality image
restores only those directories to the invoking UID/GID. It mounts only the sandbox
cache, never the provider root or credentials, and uses neither recursive chown nor
sudo. Unknown owners, links, unexpected directories, and nonempty skill leaves
fail safely. The current pinned SDK already skips missing skill mount sources;
this compatibility operation handles directories retained from older releases.

If a later purge fails after export or earlier cleanup, the error retains those
completed steps, the bounded filesystem path and OS error category. The application
remains installed until state cleanup succeeds. Check the completed export before
retrying; omit export or select a new nonexistent destination rather than overwriting
the previous export. The export still excludes provider credentials.

The same Python lifecycle transaction owns configuration removal. With the
normal or `XDG_CONFIG_HOME` layout, `--purge-config` removes `config.json` and
then removes the exact SAT-dedicated configuration directory only when it is
empty. It never removes the XDG configuration root or another application's
sibling. If unknown content remains in the SAT directory, the uninstaller
preserves that content and reports the non-empty directory. An explicit
`SAT_CONFIG_PATH` authorizes removal of that file only; SAT does not infer
ownership of its custom parent directory. Symbolic or non-canonical
configuration paths fail before export or deletion.

Releases that predate user-owned sandbox mountpoint preparation can leave one
empty root-owned `.openclaw/sandbox-skills/skills` tree inside an otherwise
user-owned SAT workspace. Before exporting data or deleting any selected
state, the current uninstaller scans only SAT's validated workspace root. When
it finds that exact empty historical shape, it uses the already-installed,
no-network sandbox image to remove only those directories through a
capability-minimized bind mount. It never invokes `sudo`, follows a symbolic
link, recursively repairs arbitrary content, pulls an image, or inspects any
OpenClaw state outside SAT. An unavailable image, unexpected content, or failed
repair stops the uninstall before configuration or data is deleted, so the
same command can be retried after remediation.

Preservation is the default because removing a CLI must not silently destroy a
generated project or its audit evidence. Inspect a completed export before
selecting any purge option.
