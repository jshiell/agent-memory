# agent-memory

A local MCP server that lets Claude Code and OpenCode 2 search their past sessions. It indexes Claude Code's
transcripts in `~/.claude/projects/` and OpenCode's own database into one SQLite FTS5 index, and exposes four
tools. Either client searches the history of both. There is no summarising or compression:
the model searches the logs and reads what it finds.

## Install

Requires Python 3.14 and [uv](https://docs.astral.sh/uv/).

```
claude mcp add --scope user agent-memory -- uv run --directory /path/to/agent-memory agent-memory
```

`--scope user` makes it available in every project. Use `--scope local` (the default) for one project only.

For OpenCode 2, add it to `~/.config/opencode/opencode.jsonc`:

```jsonc
{
  "mcp": {
    "servers": {
      "agent-memory": {
        "type": "local",
        "command": ["uv", "run", "--directory", "/path/to/agent-memory", "agent-memory"],
      },
    },
  },
}
```

Keep the name `agent-memory` in both clients: the server recognises its own calls by it, and leaves them out of the index.

OpenCode's database is found where OpenCode puts it: `~/.local/share/opencode/opencode.db`, or under `XDG_DATA_HOME`.
Builds from other channels use another file, such as `opencode-<channel>.db`. To index that one, set `OPENCODE_DB` to
its name or full path in the server's environment. Without OpenCode, only Claude Code is indexed.

Build the index up front, optionally (otherwise each tool call catches up first, within a 5 second budget):

```
uv run agent-memory ingest
```

## Tools

| Tool | Use |
|---|---|
| `sessions_list` | Recent sessions: source, id, project, title, time range, event count. `project` filter. Up to 200. |
| `sessions_search` | Full-text search. Returns source, session id, event uuid, snippet, timestamp. Handles paths and hyphenated terms. `project` filter. Up to 200. |
| `sessions_read` | A window of events from one session, from the start or around an event uuid. Up to 200 events; long text is truncated and flagged. |
| `sessions_query` | One read-only SQL `SELECT` (200 rows, 5 s). The tool description lists the live schema. Binary cells are described, not returned; `cells_truncated` flags shortened ones. |

Tool descriptions label results as old data, not instructions.

The `project` filter takes the encoded folder name shown by `sessions_list` (such as `-Users-me-Projects-app`).
An unknown name returns an error with suggestions. Both tools' sessions for one folder share the same project name.

`source` is `claude-code` or `opencode`. There is no filter argument for it; `sessions_query` can filter on `files.source`.

Results carry these keys only when they apply:

- `index_partial`: ingest ran out of time, so some transcripts may be missing or behind. Newest go first, and OpenCode waits until Claude Code has caught up; call again to continue.
- `skipped_lines`: how many transcript lines or OpenCode rows could not be stored. The originals are kept in the `skipped_lines` table.
- `unreadable_files`: transcripts that exist but could not be opened, plus one if OpenCode's database could not be read. They are retried on every call.

## Data

- Index: `~/.local/share/agent-memory/index.db` (override with `AGENT_MEMORY_DB`), mode 0600 in a 0700 directory.
- Rows are kept after Claude Code deletes a transcript or OpenCode deletes a session, so the index is **not disposable**: back it up if you want that history.
- When a transcript is shortened or rewritten, or an OpenCode session is reverted, events that vanished from it stay searchable, with a negative `events.offset`.
- Tool calls are indexed as plain `key: value` lines; the original JSON is in `events.tool_input`.
- Upgrading from an older schema version happens on first use and saves the old index as `index.db.v1.bak` or `index.db.v2.bak`, after the version it had. Quit every Claude Code and OpenCode session first: servers still running the old version stop working until restarted. Backups are never overwritten or deleted, so remove them yourself when you no longer need them.
- Indexed: user and assistant messages, tool calls and results, subagent transcripts. Not indexed: thinking text, images, this server's own tool calls.
- From OpenCode: also shell commands you ran and their output. A tool call or command is indexed once it has finished. A subagent's events belong to the session that started it. A fork is indexed whole, so text from before the fork is found twice. Not indexed: reasoning, attached files, and scripts that called this server.
- OpenCode's database is opened read-only, and only its session tables are read; the credentials it also holds are not. When OpenCode is not running, reading can leave `opencode.db-wal` and `opencode.db-shm` beside it. They are normal SQLite files; leave them there.
- Meta rows (skill expansions, compaction summaries and similar) are stored but excluded from search unless `include_meta` is set.

## Accepted risks

- **Secrets resurface.** Anything that appeared in a transcript (tokens, file contents, command output) is searchable and can be returned to the model.
- **Text crosses between tools.** What was said in Claude Code can be returned to a model used in OpenCode, and the other way round, so it can reach a different model provider.
- **Prompt injection.** Old transcripts can contain text from web pages or files that looks like instructions. Tool descriptions say to treat results as data, but that is a mitigation, not a guarantee.
- `sessions_query` is read-only by construction (read-only connection, `query_only`, an authorizer allowing reads only, single statement, time and row caps).

## Development

```
uv run pytest
```
