# question-bank

<p align="center">
  <img src="docs/banner.png" width="360" alt="question-bank">
</p>

<p align="center">
  <img src="https://img.shields.io/badge/License-MIT-blue" alt="License: MIT"/>
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white" alt="Python 3.12+"/>
  <img src="https://img.shields.io/github/actions/workflow/status/marcosconci1/question-bank/tests.yml?label=Tests" alt="Tests workflow status"/>
</p>

<p align="center">
  <b>Store, validate, and search exam questions locally.</b> Ingest from CSV files, exam-board PDFs, or any PDF with a text layer, with provenance on every question.
</p>

question-bank is a local-first engine for building a personal question bank from exam material. One command, `question-bank ingest`, turns declared sources into validated JSON records. Every record carries its source, its extraction adapter, and its location: page range for PDFs, row number for CSV.

Ingestion is adapter-based. A generic CSV adapter maps any tabular source through a column-mapping manifest. A deterministic adapter handles the exam-board PDF formats already supported (FGV, IADES, Cesgranrio, FCPC). For any other PDF with a text layer, a language-model adapter extracts candidates one page batch at a time, validates them strictly, and quarantines anything it cannot trust. Scanned PDFs without a text layer are refused: there is no OCR and no guessing.

Retrieval comes from a separate search layer: a local BM25 index that works with no API key, plus optional semantic search through your own embedding endpoint. An MCP server exposes the bank to coding agents, and a web UI browses it. During ordinary local use, nothing leaves your machine except the page text you deliberately send to the extraction model and the query chunks you deliberately send to the embedding endpoint. If you opt in to ChatGPT through Secure MCP Tunnel, tool arguments and returned bank data also leave your machine through that connection.

## How ingestion works

```mermaid
graph LR
  M[sources.json manifest] --> K{kind}
  K -->|csv| C[CSV adapter]
  K -->|pdf-board| B[Board adapter]
  K -->|pdf-llm| L[LLM adapter]
  C --> V[Validation]
  B --> V
  L --> V
  V -->|clean| Q[questions/ JSON records]
  V -->|rejected| R[Quarantine JSONL with reason]
```

Each source is declared in a `sources.json` manifest with a `kind`, an `exam` slug, and a `year`. Exam names are free-form slugs: `poscomp`, `sat-math`, whatever you are studying. Exam-specific rules apply only to the exams that have them, and every other exam passes the same structural checks. The pipeline writes a candidate only when validation passes; failures land in `reports/ingest-quarantine.jsonl` with the reason. The LLM adapter accounts for every page it reads: extracted, empty, or explicitly quarantined. Anything the pipeline cannot trust lands in the quarantine journal with the reason, so nothing is dropped silently.

Every question also carries concept tags. The tags live in a local registry, `docs/tags.md`: one concept per line with a slug, a display name, and a level (area, topic, or subtopic). Validation checks question tags against that registry, so the bank stays curatable across sources.

## Quick start

```bash
uv sync --locked                      # install the CLI and search engine
uv run qb init --with-example         # create a local bank + sample CSV
uv run qb ingest                      # validate and load declared sources
uv run qb search "hash function"      # keyless local BM25 search
uv run qb doctor                      # check configuration and storage
```

Or declare your own source in `reports/sources.json` next to your bank (CSV, exam-board PDF, or text-layer PDF):

```json
[
  {
    "id": "my-exam-2025",
    "kind": "csv",
    "path": "my-exam.csv",
    "exam": "my-exam",
    "year": 2025,
    "options": {"answer_column": "key", "id_prefix": "my-exam-"}
  }
]
```

CSV ingestion works offline. PDF ingestion through the LLM adapter needs an OpenRouter key and uses the model in `QUESTION_EXTRACT_MODEL` (default `openai/gpt-4o-mini`) at temperature 0, with one bounded repair call per batch.

## ChatGPT through a private MCP tunnel

The packaged `question-bank-mcp` executable speaks MCP over stdio. [OpenAI Secure MCP Tunnel](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) can connect that private process to ChatGPT through outbound HTTPS, without opening an inbound port or deploying a public MCP endpoint.

1. Install the package in a checkout and choose the bank to serve. `QUESTION_BANK_ROOT` must point to the bank directory containing `questions/`, which can be outside the checkout:

   ```bash
   cd /path/to/question-bank
   uv sync --locked
   ```

   This installs the executable at `/path/to/question-bank/.venv/bin/question-bank-mcp`.

2. Create or select a tunnel in OpenAI Platform tunnel settings and obtain its `tunnel_id` and a restricted runtime API key. Install `tunnel-client` using the OpenAI guide, then configure it to launch the installed executable with your bank path:

   ```bash
   read -rsp "OpenAI runtime API key: " CONTROL_PLANE_API_KEY; echo
   export CONTROL_PLANE_API_KEY
   TUNNEL_ID="<tunnel-id>"

   tunnel-client init \
     --sample sample_mcp_stdio_local \
     --profile question-bank \
     --tunnel-id "$TUNNEL_ID" \
     --mcp-command "env QUESTION_BANK_ROOT=/path/to/your/bank /path/to/question-bank/.venv/bin/question-bank-mcp"

   tunnel-client doctor --profile question-bank --explain
   tunnel-client run --profile question-bank
   ```

   Keep `tunnel-client run` healthy while discovering and calling tools. Do not put the runtime key in the MCP command, source files, or shell history.

3. In ChatGPT, open **Plugins**, select the plus button, then **Add custom MCP server** and choose **Tunnel** under **Connection**. Select the same tunnel or enter its `tunnel_id`, configure authentication, review the risk warning, and create the plugin. With the tunnel client running, discovery should expose `search-questions`, `get-question`, `list-topics`, and `get-stats`; all four carry the MCP read-only annotation.

   For an answer-safe example, ask ChatGPT to use the Question Bank plugin's `get-question` tool with:

   ```json
   {"id": "<question-id>"}
   ```

   The default `practice` view returns the stored question without its `answer` or `rubric`. Use `list-topics` (case- and accent-insensitive; most registry topic names are unaccented) and `search-questions` (whose `filters.tags` accepts registered slugs or display names) first if you need to find an ID.

### Owner-only OAuth self-hosting (opt-in)

`question-bank-mcp` and `qb mcp` remain stdio-only servers with the same four read-only tools. If you want bearer-token authentication enforced by the server itself before any tool dispatch, install the optional `oauth` extra and run the opt-in `question-bank-mcp-owner` entry point over a private Unix socket (no TCP port is bound):

1. Install the optional OAuth dependencies:

   ```bash
   cd /path/to/question-bank
   uv sync --locked --extra oauth
   ```

   This installs `.venv/bin/question-bank-mcp-owner`. (`uv sync --locked --all-extras` also includes it.)

2. Configure a dedicated OAuth client and resource in your OIDC/OAuth 2.0 identity provider, separate from any other self-hosted MCP server:

   - **Client / application**: create a dedicated OAuth client for Question Bank rather than reusing a client from another project.
   - **Audience / resource identifier**: register the exact external HTTPS tunnel URL (`<question-bank-resource-url>`) as a distinct API/resource audience so tokens minted for other servers are rejected.
   - **Scope**: define and grant the dedicated read-only scope `question-bank:read`.
   - **Owner identity**: record your fixed public HTTPS issuer URL (`<oauth-issuer-url>`) and your immutable owner subject claim (`<owner-subject>`, JWT `sub`). Email addresses and display names are never used for authorization.

3. Create an owner-only (`0700`) socket parent directory and start `question-bank-mcp-owner` with an explicit `--bank-root` (it never falls back to ambient bank environment variables):

   ```bash
   install -d -m 700 /run/user/<uid>/question-bank-mcp

   /path/to/question-bank/.venv/bin/question-bank-mcp-owner \
     --issuer-url "<oauth-issuer-url>" \
     --resource-url "<question-bank-resource-url>" \
     --owner-sub "<owner-subject>" \
     --bank-root /path/to/your/bank \
     --unix-socket /run/user/<uid>/question-bank-mcp/mcp.sock
   ```

   By default, the verifier discovers the provider's JWKS from `<oauth-issuer-url>` and enforces that `jwks_uri` is a public HTTPS URL on the exact same origin as the issuer; you can also pin it explicitly with `--jwks-url "<same-origin-jwks-url>"`. The server binds the Unix socket with owner-only (`0600`) permissions, refuses to bind if configuration is invalid, the socket parent is not a caller-owned `0700` directory, or an active socket already exists at that path, and removes its socket on shutdown.

4. Point your Secure MCP Tunnel HTTP profile for `<tunnel-id>` at the Unix socket (`/run/user/<uid>/question-bank-mcp/mcp.sock`) targeting `http://localhost/mcp`, and configure the custom MCP server in ChatGPT with OAuth using the Question Bank client credentials and scope `question-bank:read`. Protected-resource metadata advertises `http://localhost/mcp` for tunnel rewriting, while the token verifier pins the external `<question-bank-resource-url>` audience (supporting both string and array `aud` claims), RS256 signatures with a non-empty `kid`, the fixed issuer, the exact `<owner-subject>`, token expiration, and the `question-bank:read` scope.

   Keep OAuth client secrets, bearer tokens, and OpenAI runtime API keys out of source files, shell history, and logs. Token verification and JWKS fetches fail closed without echoing credentials in responses or diagnostics.

### Access and data boundaries

- Associate the tunnel only with the intended Platform organization and ChatGPT workspace. Tunnel creation/editing requires Tunnels **Read + Manage**; running the client and selecting the tunnel require **Read + Use**. ChatGPT workspace permissions for custom MCP servers apply separately.
- Use a runtime key with only the required tunnel permissions, protect the bank with local filesystem permissions, and restrict plugin access to the people authorized to read it. The stdio server provides no authentication layer of its own.
- Read-only tools do not write to the bank, but their results can still be sensitive: `get-question` supports a `solution` view with answers and rubrics, and `get-stats` returns practice performance.
- When ChatGPT uses the plugin, tool arguments and results—including question content and requested statistics—travel through the tunnel to OpenAI and ChatGPT. Normal ChatGPT app-level logging still applies. Do not connect a private bank until its organization, workspace, and plugin access boundaries are verified.

## What is inside

| Piece | What it does |
| --- | --- |
| `qb` / `question-bank` CLI | `init`, `import`, `ingest`, `validate`, `search`, `stats`, `mcp`, `doctor`, `diagnose` |
| `src/question_bank/` | Adapters, validation, provenance, quarantine, event journal |
| `question-search` CLI | Local BM25 search, optional semantic search, index status |
| MCP server (`question-bank-mcp`) | Exposes `search-questions`, `get-question`, `list-topics`, and `get-stats` over stdio |
| Owner OAuth MCP (`question-bank-mcp-owner`) | Opt-in read-only Streamable HTTP MCP server over a private Unix socket with owner-only OAuth (`question-bank:read`) |
| `integrations/` | Plugins and setup guides for Hermes Agent, Claude Code, and Codex |
| `web/` | Optional local web UI for practice, search, stats, and topic frequency |
| Tags registry | `docs/tags.md`: concept slugs with names and levels, checked at validation |
| `docs/` | `install.md`, `ingestion.md`, `querying.md`, `tags.md` |

Diagnostics are local by design: `doctor` reports per-check OK/WARN/FAIL and exits nonzero on failure; the JSONL journal keeps 30 days (1 MB) of ingestion and doctor events with secrets scrubbed on write; `diagnose` prints a redacted bundle with no home paths, no file contents, and no key values. There is no telemetry.

## Requirements

- Python 3.12 or newer and [uv](https://docs.astral.sh/uv/)
- Optional: `OPENROUTER_API_KEY` for LLM PDF ingestion and semantic search; `QUESTION_BANK_ROOT` to relocate the bank; `QUESTION_EXTRACT_MODEL` to choose the extraction model

## License

MIT
