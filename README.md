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
| `sessions_list` | Recent sessions: id, project, title, time range, event count. `project` filter. Up to 200. |
| `sessions_search` | Full-text search. Returns session id, event uuid, snippet, timestamp. Handles paths and hyphenated terms. `project` filter. Up to 200. |
| `sessions_read` | A window of events from one session, from the start or around an event uuid. Up to 200 events; long text is truncated and flagged. |
| `sessions_query` | One read-only SQL `SELECT` (200 rows, 5 s). The tool description lists the live schema. Binary cells are described, not returned; `cells_truncated` flags shortened ones. |

Tool descriptions label results as old data, not instructions.

The `project` filter takes the encoded folder name shown by `sessions_list` (such as `-Users-me-Projects-app`).
An unknown name returns an error with suggestions.

Results carry these keys only when they apply:

- `index_partial`: ingest ran out of time, so some transcripts may be missing or behind. Newest files go first; call again to continue.
- `skipped_lines`: how many transcript lines could not be stored. The originals are kept in the `skipped_lines` table.
- `unreadable_files`: transcripts that exist but could not be opened. They are retried on every call.

## Data

- Index: `~/.local/share/agent-memory/index.db` (override with `AGENT_MEMORY_DB`), mode 0600 in a 0700 directory.
- Rows are kept after Claude Code deletes a transcript, so the index is **not disposable**: back it up if you want that history.
- When a transcript is shortened or rewritten, events that vanished from it stay searchable, with a negative `events.offset`.
- Tool calls are indexed as plain `key: value` lines; the original JSON is in `events.tool_input`.
- Upgrading from schema version 1 happens on first use and saves the old index as `index.db.v1.bak`. Quit every Claude Code session first: servers still running the old version stop working until restarted. Backups are never overwritten or deleted, so remove them yourself when you no longer need them.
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
