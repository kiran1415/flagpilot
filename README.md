# FlagPilot AI

FlagPilot is a local Python CLI that lets you inspect and change Flagsmith resources in a conversation. A single LangGraph agent uses your selected LiteLLM model, the installed Flagsmith CLI, and a Flagsmith MCP server. A workflow planner resolves resource scope, previews dependent changes, requests terminal approval for each exact write and checks the result with an independent read.

## Install

Install Python 3.11 or later and [uv](https://docs.astral.sh/uv/getting-started/installation/). From the project directory, run:

```bash
uv sync
uv run flagpilot init
uv run flagpilot chat
```

To install the command on your PATH instead, use `uv tool install .`. Setup asks for the LiteLLM provider prefix and the model ID as listed by that provider. Choose a model that supports tool calling. Setup can store the keys in your OS keyring. Chat transcripts live in memory until you clear them or exit. Workflow summaries and checkpoints are saved locally.

### Connect Flagsmith

**CLI.** Install the official v2 `flagsmith` executable on PATH. On Homebrew, use `brew install Flagsmith/tap/flagsmith`. Run `flagsmith login` for SaaS or configure the CLI with an Organisation key. Start FlagPilot from the directory whose Flagsmith configuration you want to use. Check `flagsmith --help` and `flagsmith auth status` to verify installation and authentication. FlagPilot discovers the installed command tree and reads leaf help on demand. A registry entry for a command grants access only when the installed executable also advertises that path and its arguments. [Official installation and CLI reference](https://github.com/Flagsmith/flagsmith-cli)

**URLs.** Configure `FLAGPILOT_FLAGSMITH_API_URL` for the Flagsmith Core API and `FLAGPILOT_FLAGSMITH_MCP_URL` for the MCP endpoint. You can set them in `~/.config/flagpilot/config.json`, use `flagpilot init`, or override them with environment variables. For a local Flagsmith API on port 8000, set `FLAGPILOT_FLAGSMITH_API_URL=http://localhost:8000/api/v1`. The API and MCP are separate services. A local MCP server must be running at its own URL, such as `http://localhost:8002/mcp`. If you only run the API locally, use CLI mode. [Flagsmith local setup guide](https://docs.flagsmith.com/getting-started/run-locally-with-a-coding-agent) · [MCP endpoint and authentication](https://github.com/Flagsmith/flagsmith/blob/main/docs/docs/deployment-self-hosting/mcp-server.md)

**MCP.** Create an Organisation API key under the organisation’s API Access settings. Grant the permissions needed for your tasks. FlagPilot sends `Authorization: Api-Key <organisation-key>` to the configured MCP endpoint over Streamable HTTP and discovers its tool catalog. The official SaaS endpoint is `https://mcp.flagsmith.com/mcp`. The local CLI uses the configured Core API URL while retaining its own authentication and configuration. [Flagsmith MCP integration guide](https://docs.flagsmith.com/integrating-with-flagsmith/mcp-server)

### Configure the model

| Provider | Prefix to enter at setup | Provider key variable |
| --- | --- | --- |
| OpenAI | `openai` | `OPENAI_API_KEY` |
| Google Gemini | `gemini` | `GEMINI_API_KEY` |
| Anthropic | `anthropic` | `ANTHROPIC_API_KEY` |
| OpenRouter | `openrouter` | `OPENROUTER_API_KEY` |
| Groq | `groq` | `GROQ_API_KEY` |
| Custom OpenAI-compatible service | `custom` | `CUSTOM_API_KEY` |

Enter the model ID without the LiteLLM routing prefix. For OpenRouter, retain the vendor portion of the model ID. Use the custom adapter for other OpenAI-compatible providers. For `custom` or a user-defined provider name, setup also asks for the service’s HTTPS base URL. Loopback HTTP is supported for local services. Custom model and MCP endpoints have separate keyring entries.

Non-secret settings are stored in `$XDG_CONFIG_HOME/flagpilot/config.json`, defaulting to `~/.config/flagpilot/config.json`. Environment settings override the file. The supported overrides include `FLAGPILOT_PROVIDER`, `FLAGPILOT_MODEL`, `FLAGPILOT_API_BASE`, `FLAGPILOT_FLAGSMITH_API_URL`, `FLAGPILOT_FLAGSMITH_MCP_URL`, `FLAGPILOT_TIMEOUT` (seconds per model or tool call, default 40), and `FLAGPILOT_MAX_ITERATIONS` (model turns per request, default 12).

Keys are resolved in this order:

1. For the model, `FLAGPILOT_LLM_API_KEY`, then the provider key variable. For hosted MCP, `FLAGPILOT_ORG_API_KEY`, then a compatible SaaS `FLAGSMITH_API_KEY`.
2. The selected account under the `flagpilot` OS keyring service.
3. A hidden prompt in an interactive terminal. Session keys expire from application memory on exit.

For environment-file configuration, copy [.env.example](.env.example) to `.env`, restrict its permissions, and use `uv run --env-file .env flagpilot chat`. To keep keys out of files and shell history, use the keyring or the hidden prompt. Supply credentials through setup or the environment, outside the chat conversation.

## Use

```bash
flagpilot config
flagpilot chat
flagpilot chat --tools all
flagpilot chat --tools cli
flagpilot chat --tools mcp
```

The default is `all`. The startup display shows the model and provider discovery status. If one provider is unavailable, the session can continue with the other. CLI readiness confirms local command discovery. Individual reads and writes still require upstream permission.

Try “Show my projects,” “Compare checkout_v2 between staging and production,” or “Enable dark_mode in development.” Use `/tools` to see the currently exposed tools, `/clear` to discard conversation history, `/help` for session commands, and `/exit` to leave.

### Execution and approval

- CLI execution uses an argument array, bounded output, closed stdin and a timeout. FlagPilot validates command paths, positional counts and long options against installed help and local policy. Raw API access, credential printing, arbitrary file arguments and endpoint overrides are excluded from model-selected calls.
- MCP uses the discovered JSON schemas for model function definitions and validates arguments before execution. Exact, reviewed tool names determine read/write classification. Unknown tools and schemas containing external references are excluded.
- Before a write, the terminal shows the actual operation, scope, and proposed arguments. CLI writes require explicit organisation and project selectors. Environment-level flag writes also require an explicit environment. For MCP, resource discovery supplies parent scope. Some server operations address a resource indirectly. FlagPilot blocks a write when it cannot establish its scope.
- Environment discovery substitutes session-local references for client-side environment keys. These references can be used in the corresponding provider’s environment selector. Configured authentication secrets and credential fields are scrubbed before results enter conversation history. Tool output is presented to the model as data.
- Reads may be followed by an equivalent read through another available provider. Rejection or an unconfirmed write stops the plan. Inspect the saved report before resuming. A rollout may take several individually approved steps, depending on the deployment and its versioning configuration.

## Plan and verify an experiment

```bash
flagpilot chat --dry-run
```

> Create a checkout experiment in Staging with 80% control and 20% treatment. Show me the plan before making changes and verify the configuration afterward.

The planner lists organisations, projects, environments, features and segments. If several projects have a Staging environment, include the project or organisation in the request. The preview shows each step’s scope, prerequisites, original configuration and expected change. A dry run performs discovery and capability checks. Its final status is **PREDICTED**. The registry also blocks direct writes in dry-run sessions.

For a new flag, the first step creates a disabled project feature with `control` as its default value and a zero-weight `treatment` option. The second step enables checkout in Staging and assigns treatment 20%. The remaining 80% receives the default value. Each submission has its own approval prompt. The report displays the observed default, enabled state and variant weights. This configures traffic allocation. Conversion measurement requires a separate analytics integration.

Run the same request in `flagpilot chat` or resume the preview to apply it. Compatible existing flags can be reweighted. Explicitly ask to reuse an existing flag to add missing string variants with zero project weight. Specify “for segment Beta” to target a discovered segment. Ambiguous matches, archived names, incompatible options and missing readback capabilities stop planning. Environments requiring server-side change requests also stop before submission.

For several changes, try “Create checkout in Store, then enable checkout in Staging in Store.” The planner validates dependency IDs and orders the steps. Approval rejection or failed verification stops dependent steps. A partial report identifies changes already applied. A timeout triggers a pinned readback and ends execution with **UNCERTAIN**, even if the desired state is visible.

On compatible MCP deployments, FlagPilot can read full environment weights from the configured Flagsmith Core API using the same organisation credential. The read uses a fixed route and numeric resource IDs. This capability is available for the official SaaS endpoint pair or same-origin self-hosted endpoints. Versioned environments can also supply live-version state reads. The plan is pinned to one provider before mutations.

## History and resume

```bash
flagpilot history
flagpilot history show WORKFLOW_ID
flagpilot resume WORKFLOW_ID
```

Checkpoints live in `$XDG_STATE_HOME/flagpilot/history.sqlite3`, defaulting to `~/.local/state/flagpilot/history.sqlite3`. The database records a summary of the objective reconstructed from validated intent, deployment, resource IDs, dependency order, approvals, step outcomes, observations and timestamps. Raw prompts, credentials and provider transcripts are excluded. `/clear` clears chat memory.

Resume reconnects to the saved provider and deployment, rediscovers scope and checks completed or interrupted steps against current state. Every pending mutation requires a fresh approval. An unresolved in-flight write or a changed resource stops the resume. SQLite revision checks prevent two sessions from claiming the same saved revision.

## Audit a project

> Audit the Store project and identify potentially stale feature flags.

The read-only audit lists each feature’s environment states and available lifecycle and evaluation evidence. The default evaluation window is 30 days. Missing days are reported as incomplete coverage. Positive evaluations, explicit stale lifecycle stages, and complete windows with zero evaluations lead to different recommendations. Each cleanup candidate has a proposed owner review. Audits execute no deletes.

## Compare the providers

```bash
flagpilot compare --runs 3
flagpilot compare --operation projects --organisation-id 1
flagpilot compare --operation environments --organisation-id 1 --project-id 2
flagpilot compare --operation features --organisation-id 1 --project-id 2
```

Use IDs from your deployment. Each paired benchmark uses one SaaS Organisation key and checks parent membership and complete, matching resource IDs. Trials alternate provider order. The table reports latency, calls, tokens, verified success and estimated model cost. Missing price or usage data appears as unknown. Benchmarks use your model account.

The scoped listing tool consults measurements for the exact operation, deployment and parent IDs. It validates current capabilities and scope before executing. Write workflows use their own execution history and capability checks. `--tools cli` and `--tools mcp` pin provider selection. For a custom endpoint pair, select the provider explicitly for changes.

## Test

```bash
uv run pytest -q
uv build
```

Tests use a fixture executable for subprocess checks, mock HTTP for a real MCP SDK handshake, discovery and cleanup, and scripted model responses for orchestration. They cover schema and command validation, write approval and rejection, uncertain outcomes, read fallback, model routing, credential handling, timeouts, and benchmark constraints. A live smoke test requires your own provider credentials. Start with a read such as “List my organisations” in each tool mode.
