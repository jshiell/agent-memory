# agent-memory

A local MCP server that lets Claude Code search its own past sessions. It indexes the raw transcripts in
`~/.claude/projects/` into SQLite FTS5 and exposes four tools. There is no summarising or compression:
the model searches the logs and reads what it finds.

## Install

Requires Python 3.14 and [uv](https://docs.astral.sh/uv/).

```
claude mcp add --scope user agent-memory -- uv run --directory /path/to/agent-memory agent-memory
```

`--scope user` makes it available in every project. Use `--scope local` (the default) for one project only.

Build the index up front, optionally (otherwise each tool call catches up first, within a 5 second budget):

```
uv run agent-memory ingest
```

## Tools

| Tool | Use |
|---|---|
| `sessions_list` | Recent sessions: id, project, title, time range, event count. `project` filter. |
| `sessions_search` | Full-text search. Returns session id, event uuid, snippet, timestamp. Handles paths and hyphenated terms. |
| `sessions_read` | A window of events from one session, from the start or around an event uuid. Long text is truncated and flagged. |
| `sessions_query` | One read-only SQL `SELECT` (200 rows, 5 s). The tool description lists the live schema. |

Tool descriptions label results as old data, not instructions.

## Data

- Index: `~/.local/share/agent-memory/index.db` (override with `AGENT_MEMORY_DB`), mode 0600 in a 0700 directory.
- Rows are kept after Claude Code deletes a transcript, so the index is **not disposable**: back it up if you want that history.
- Indexed: user and assistant messages, tool calls and results, subagent transcripts. Not indexed: thinking text, images, this server's own tool calls.
- Meta rows (skill expansions and similar) are stored but excluded from search unless `include_meta` is set.

## Accepted risks

- **Secrets resurface.** Anything that appeared in a transcript (tokens, file contents, command output) is searchable and can be returned to the model.
- **Prompt injection.** Old transcripts can contain text from web pages or files that looks like instructions. Tool descriptions say to treat results as data, but that is a mitigation, not a guarantee.
- `sessions_query` is read-only by construction (read-only connection, `query_only`, an authorizer allowing reads only, single statement, time and row caps).

## Development

```
uv run pytest
```
