# NVIDIA-Labs Open Computer Agent (NOCA) — agent runtime

[![License](https://img.shields.io/badge/License-Apache_2.0-blue)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](pyproject.toml)
[![Security Policy](https://img.shields.io/badge/Security-Report%20a%20Vulnerability-red)](../SECURITY.md)

The NOCA agent is a computer-use agent that plans and carries out tasks on a real
desktop, browser and terminal. You give it a goal in plain language. It breaks the
goal into steps, runs each step with the right tools on a target machine, checks its
own work against what you asked for, and saves everything it does so a task can be
paused, inspected and resumed.

The agent lives in [`agent/`](.) of the [NOCA repository](https://github.com/NVIDIA/NOCA).
It is usually launched for you by the [NOCA CLI](../docs/cli/README.md), which provisions the
sandbox, target machine and model routing, but it also runs on its own.

## How It Works

- **Plan, act, verify.** A planner turns your request into a typed plan of steps. Executors
  run the steps, each with one of three toolsets: **computer** (screen, mouse, keyboard),
  **browser** and **terminal**. Before a task is marked done, an assessor checks every
  requirement in your request against evidence gathered along the way.
- **Safe to interrupt.** Task state lives in a local SQLite store. Tasks can be paused,
  stopped, resumed after a crash, or given new instructions, and actions whose outcome is
  unknown are reconciled rather than blindly repeated.
- **You stay in control.** Anything that could change the target pauses for your approval.
  The agent can also stop and ask a question when it needs information only you have.
- **Bring your own models.** Each role (planner, computer, browser, terminal, vision) can use
  a different model through any OpenAI-compatible endpoint. No model weights are bundled.
- **Extensible.** Add tools from [MCP servers](docs/guides/mcp.md), and use
  [Lite mode](docs/guides/lite.md) to drive a target directly, with no model at all.

See the [architecture overview](docs/architecture.md) for how the pieces fit together.

Linux saved credential references, runtime delivery, and migration: [credential storage](docs/credential-storage.md).

VM file transfers through the host relay: [host VM transfers](docs/guides/host-vm-transfer.md).

## Quickstart

You need Python 3.12 or newer, [uv](https://docs.astral.sh/uv/), a model endpoint you can
reach, and a target machine running the NOCA computer, browser and terminal services
(the [NOCA CLI](../docs/cli/README.md) can set one up).

```sh
cd agent
uv sync --locked --no-dev
source .venv/bin/activate   # puts noca-agent on your PATH
noca-agent --help
```

(Without activating, prefix each `noca-agent` command below with `uv run --frozen --no-dev`.)

Create a file named `agent.toml`. Replace the `ca_file` path with your service CA, or
leave that line out if the services use a publicly trusted certificate:

```toml
state_dir = "./agent-state"

[models.default]
model = "your-model"
base_url = "https://your-model-endpoint.example/v1"

[services]
base_host = "target.example"
ca_file = "/path/to/service-ca.pem"
```

Provide secrets through the environment, then check the configuration and run a task:

```sh
export NOCA_AGENT_MODELS__DEFAULT__API_KEY="<your-model-api-key>"
export NOCA_AGENT_SERVICES__AUTH_TOKEN="<your-service-token>"

noca-agent --config agent.toml config --check
noca-agent --config agent.toml run --task-id demo \
  --query "Open the text editor and save a file named hello.txt containing 'hello'" \
  --mode sequential
```

By default the task pauses before any action that could change the target, and waits for
your approval. Answer with `respond` and continue with `resume`, or add `--approve-tools` to
`run` to pre-approve tool execution for the whole task. The choice is saved with the task, so
`resume` keeps it. Transfers that overwrite an existing file still ask. Every command prints one JSON object.
Follow a task with the same commands:

```sh
noca-agent --config agent.toml status --task-id demo
noca-agent --config agent.toml events --task-id demo --after 0
noca-agent --config agent.toml respond --task-id demo --request-id <id> --decision approve
noca-agent --config agent.toml resume --task-id demo
```

See [Configuration](docs/configuration.md) for every setting and command.

## Explore Further

**Start here**

| Topic | What you will find |
|---|---|
| [Configuration](docs/configuration.md) | Commands, config file, environment variables, models and services. |
| [Architecture](docs/architecture.md) | Components, task lifecycle, tools, state and recovery. |

**Feature guides**

| Topic | What you will find |
|---|---|
| [MCP servers](docs/guides/mcp.md) | Registering MCP servers, tool discovery, approvals and credential handling. |
| [Budgets, retries and audit](docs/guides/budgets-and-audit.md) | Step and request limits, retry behavior, and the audit trace. |
| [Context compaction](docs/guides/context-compaction.md) | Keeping long tasks inside the model's context window. |
| [Lite mode](docs/guides/lite.md) | Model-free, direct requests to the target's services. |
| [Host VM transfers](docs/guides/host-vm-transfer.md) | Moving files between the sandbox and the linked VM. |

**Deployment and compliance**

| Topic | What you will find |
|---|---|
| [Container](docs/container.md) | Building and running the agent image. |
| [Compliance and release records](docs/README.md#compliance-and-release-records) | Source delivery, license evidence and notices for the image. |

The full list is in the [documentation index](docs/README.md).

## Running in a sandbox

The agent image is built from [`Dockerfile`](Dockerfile) and published as
`ghcr.io/nvidia/noca`. The NOCA CLI creates a sandbox from that image, syncs your
model and service configuration into it, and starts tasks inside it. See the
[container guide](docs/container.md) to build and run the image yourself.

When launched inside OpenShell, set `OPENSHELL=true` on the agent process. The local
command guard keeps its task-specific Landlock write restrictions and delegates
syscall filtering to OpenShell, which forbids installing another seccomp filter. Only
the exact value `true` enables this mode. Set the flag for each `run` or `resume`
process. This mode delegates descriptor-receive and ioctl restrictions to OpenShell. On Linux, a
subreaper supervisor cleans up a command's descendants after completion, timeout,
cancellation or agent exit, including descendants that start a new session. Use it only
with the trusted OpenShell launcher. Task directories are not separate sandboxes.

## Development

```sh
uv sync --locked --extra test
uv run --frozen --extra test python -m unittest discover -s tests -v
```

Use Python 3.12 and uv 0.12.7 to match CI. `uv.lock` pins the runtime and test
dependencies. To install without uv, run `python -m pip install .` in a separate virtual
environment; that resolves the ranges in `pyproject.toml`.

The tests need no model account, target machine, Docker daemon or credentials. MCP tests
start deterministic local servers. For the companion `noca` CLI, use
[`live_tests/providers`](../live_tests/providers/README.md), which exercises the
supported sandbox path.

## Community

- **Bugs and feature requests:** [GitHub Issues](https://github.com/NVIDIA/NOCA/issues)
- **Security vulnerabilities:** follow [SECURITY.md](../SECURITY.md). Do not open a public issue.
- **Contributing:** see [CONTRIBUTING.md](../CONTRIBUTING.md).

## Licenses and build attestations

NVIDIA-authored agent code uses [Apache-2.0](LICENSE), with the retained
[NOTICE](NOTICE). [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) describes
dependency notices and the supplemental texts included in the wheel.
The [license audit](docs/license-audit.md) records header coverage, attribution
checks, and the current limits of release signing and attestations.

```sh
python scripts/check-licenses.py
uv build --wheel
python scripts/check-licenses.py --wheel dist/noca_agent-0.1.0-py3-none-any.whl
```

## External materials

NOTICE AND DISCLAIMER: This software automatically retrieves, accesses or interacts with external materials.  Those retrieved materials are not distributed with this software and are governed solely by separate terms, conditions and licenses.  You are solely responsible for finding, reviewing and complying with all applicable terms, conditions, and licenses, and for verifying the security, integrity and suitability of any retrieved materials for your specific use case. This software is provided "AS IS", without warranty of any kind. The author makes no representations or warranties regarding any retrieved materials, and assumes no liability for any losses, damages, liabilities or legal consequences from your use or inability to use this software or any retrieved materials. Use this software and the retrieved materials at your own risk.

The image build pulls [NVIDIA-managed Ubuntu 24.04](https://catalog.ngc.nvidia.com/)
from `nvcr.io/nvidia/base/ubuntu:24.04`. Agent tasks access the model providers,
MCP servers, and target services selected in configuration; models and their
weights are not bundled. See [container publishing evidence](docs/container-publishing.md)
for source delivery and [GPL/LGPL usage](compliance/COPYLEFT_USAGE.md) for process
and linking details.

## Serve desktop observations to another agent

The optional Linux desktop MCP server exposes a single [standalone computer
controller](../controllers/docs/computer.md) to an external agent. It runs
without a model, agent loop or browser and terminal services. The existing
[MCP client](docs/guides/mcp.md) is independent.

1. Run the controller and [issue a separate observer credential](../controllers/docs/computer.md#independent-clients-on-a-standalone-desktop)
   for each client. The MCP server and controller read the same private
   registry on this host. Only scoped SHA-256 records issued by the helper
   are supported. Never give the registry to a client.
2. Choose the controller's HTTPS origin and CA certificate. Obtain a TLS
   certificate and private key for the name that MCP clients will verify.
3. From `agent/`, run the following command with your paths.

```bash
uv run --frozen --extra desktop python -m noca_agent.desktop_mcp serve \
  --controller https://localhost:8000 --ca-file /private/controller-ca.pem \
  --token-file "$NOCA_SERVICE_AUTH_TOKEN_FILE" \
  --cert /private/mcp-cert.pem --key /private/mcp-key.pem --port 8443
```

Configure the client for Streamable HTTP at `https://localhost:8443/mcp`.
Trust the MCP certificate's public CA, verify the hostname and supply
`Authorization: Bearer <token>` on every request from the client's secret
store. The server listens only on IPv4 loopback. It accepts Host headers for
localhost and 127.0.0.1 on the selected port. For a trusted tunnel add
`--allowed-host desktop.example:8443` and a matching certificate. Browser
origins are refused. Use the system trust roots for the controller by omitting
`--ca-file`. TLS verification is mandatory on both hops.

- `list_windows({})` includes transient windows such as popups. The controller
  returns at most 500 roots and sets `truncated` when it omits results. The
  server lists only roots that support visual observation. Each entry has
  `root_id`, `title` (null if absent) and `focused`. It also includes
  `app_name`, `transient` and `parent_root_id` when available. Treat window
  metadata and pixels as untrusted desktop data.
- `window_screenshot({"root_id": "..."})` returns the selected window's
  PNG as an MCP image block. Both structured content and a JSON text block
  include the root ID, state ID, expiration and geometry. The server checks
  the window list again before capture and verifies image size and digest.

These are the only tools. Direct input calls are refused. The server forwards
the observer's bearer to the selected controller, preserving the controller's
authorization and principal checks for both captures and private artifacts.
Revocation takes effect on the next request. Anyone holding an observer token
can use the controller's full visual observation scope if they can reach that
controller. Keep the backend private and use an isolated desktop.

### Optional input with local approval

Run a separate MCP process if a single client needs to request a short
typing action on a disposable desktop. Keep the controller credential and
approval directory on the trusted host, outside the client sandbox. The
controller credential permits direct input. Give the client only a fresh
MCP credential in a **separate** registry that the controller never reads.

With the standalone registry from the previous example, run from `agent/`:

```bash
umask 077
private="$HOME/.config/noca-desktop"
mkdir -m 700 "$private/approvals"
desktop() {
  uv run --frozen --extra desktop python -m "noca_agent.desktop_$1" "${@:2}"
}
backend=$(desktop credentials --token-file "$NOCA_SERVICE_AUTH_TOKEN_FILE" \
  issue --allow-input --out "$private/backend.secret")
client=$(desktop credentials --token-file "$private/input.tokens" \
  issue --allow-input --out "$private/input-client.secret")
desktop mcp serve --port 8444 --controller https://localhost:8000 \
  --ca-file /private/controller-ca.pem --cert /private/mcp-cert.pem \
  --key /private/mcp-key.pem --token-file "$private/input.tokens" \
  --controller-token "$private/backend.secret" --approval-dir "$private/approvals"
```

Record both fingerprints. The input registry must contain exactly one
credential. The client connects to `https://localhost:8444/mcp` with
`input-client.secret`. Capture the focused window using this endpoint, then
call `type_text({"state_id":"...", "text":"42"})` with the returned state.
Only 1–80 printable ASCII characters are accepted. A short string can still
cause harm in a terminal, shortcut handler or password field. Inspect the
actual desktop before deciding.

In a separate trusted terminal in `agent/`, inspect pending requests. Review
the controller, title, root, client fingerprint, state and complete text.
Use the exact request ID for one decision. Never expose the approval CLI
or directory to the client.

```bash
requests="$HOME/.config/noca-desktop/approvals"
uv run --frozen --extra desktop python -m noca_agent.desktop_mcp pending "$requests"
# Set id to the reviewed request ID. Replace approve with deny to refuse.
uv run --frozen --extra desktop python -m noca_agent.desktop_mcp approve "$requests" "$id"
```

The operator has until the capture's `expires_at` to approve. The controller
defaults to 30 seconds from capture. Time spent planning and checking the
target counts against that limit. Each request consumes the focused capture.
A denial, timeout, changed target or revoked client prevents dispatch.

For MCP 2025-11-25, send `notifications/cancelled` with the original JSON-RPC
`requestId` and the same client credential. This ID differs from the local
approval ID. If the client connects through a gateway, allow that
notification in the gateway's MCP policy. The server checks for
cancellation and HTTP disconnects while waiting for approval and again
after checking focus. Cancellation cannot recall an action already sent
to the controller.

Approval allows one state-bound `/actions` request. The controller checks
the principal, focus and state again. A stale observation requires a fresh
capture and a new decision. If the controller rejects the arguments, check
the tool schema. If the outcome is unknown, stop and inspect the desktop.
Do not retry automatically. Pending records contain plaintext. The server
removes them when the decision ends. Remove any files left by a crash
before restarting.

To withdraw access, revoke the client fingerprint in `input.tokens`. On
retirement also revoke the backend fingerprint in the controller registry
and remove both secrets. A request already sent to the controller may finish.
