# Plan 1: Raw-log session memory for Claude Code

## Problem

Source: "The Bitter Lesson for Agent Memory" (Arjun Kumar, Hatchery, 2 Dec 2026, https://hatchery.build/blog/the-bitter-lesson-for-agent-memory). Its claim: skip encoding and consolidation; keep an immutable event log and give the agent closed-loop search (`sessions_list`, `sessions_search` over FTS5, `sessions_read` for a verbatim window, `sessions_query` for read-only SQL). Results are largely author-reported. The wiki ("dreaming") only helps weaker models, and the L0/L1/L2 cache hierarchy is untested future work; both are out of scope.

Findings in this repo and environment:
- The repo is empty: no commits, no `docs/plans/`, no AGENTS.md, no test suite. This is plan 1; cycle 1 creates the test harness.
- Claude Code already writes the event log: `~/.claude/projects/<project-dir>/<session-id>.jsonl` plus 296 nested subagent files at `<project-dir>/<session-id>/subagents/agent-*.jsonl` (verified with `find -mindepth 3`). About 425 MB in total.
- Each line is one JSON object. Only top-level `type` `user` and `assistant` carry conversation (`uuid`, `parentUuid`, `isSidechain`, `timestamp`, `cwd`, `gitBranch`, `message`). Other types seen: `api-request`, `api-request-blob` (its `message` has role user/system, so role cannot be used to classify), `attachment`, `mode`, `permission-mode`, `file-history-snapshot`, `ai-title`, `last-prompt`, `tools-used`, `session-owner`. (Verified on the live session file, Claude Code 2.1.341; the format is undocumented and may change.)
- Shapes the parser must handle (seen in the sample): one API message split over several `assistant` rows sharing `message.id`, each with its own `uuid`; many rows with identical timestamps; `thinking` blocks with empty text and a large base64 `signature`; `tool_result.content` as a string or a list that can hold `tool_reference` blocks; `toolUseResult` duplicating results; `isMeta: true` user rows holding skill/command expansions; both `sessionId` and `session_id` keys.
- No uuid appears in more than one top-level transcript (27,482 user/assistant uuids scanned), so resume does not copy history across files.
- SQLite 3.55.0 with FTS5 is available in system Python (verified).
- `cleanupPeriodDays` is not set in `~/.claude/settings.json`; Claude Code's default is unverified.
- Unverified assumptions, all resolved by Step 0: `mcp` Python SDK API (server class, sync tools, stdio, which thread tools run on, an in-process client for tests), `claude mcp add` syntax and scope, the MCP tool timeout, WAL sidecar file modes, `uv init --package` layout, ingest time and DB size on the real tree.

Nothing in Claude Code today lets the agent search past sessions. This plan adds a local MCP server that does.

## Step 0: spike (throwaway, no commit, before cycle 1)

Go/no-go: stop and re-plan if any fails. Record results in Decisions.
- Pin an `mcp` version; confirm a stdio server with a sync tool works, which thread runs it, stdout stays clean, and find an in-process client for tests.
- Rough ingest of the real tree: total time, DB size with and without a per-block text cap, parse-only time with a cheap `"type":"user"|"assistant"` line prefilter.
- Confirm `claude mcp add --scope user` syntax and the tool timeout.
- Confirm WAL/`-shm` files inherit the DB file mode.

## Step 0 results (spike run 2026-12-12, go)

- `mcp` 2.3.0 installs with `uv add mcp`. In 2.x `FastMCP` is gone: use `from mcp.server.mcpserver import MCPServer`, `@srv.tool()`, `srv.run()` (stdio default). Pin `mcp>=2.3,<3`.
- Sync tools run on an AnyIO worker thread (not main), so a connection per call is required (confirmed). `from mcp import Client; async with Client(srv)` is the in-process test client; `list_tools` and `call_tool` work.
- Full ingest of the real tree (402 files, 111,613 lines, 47,144 user/assistant rows) with a `"type":"user"|"assistant"` byte prefilter: 5.6 s total, 1.6 s parsing; DB 90 MB plus 10 MB WAL. A 20,000-char per-block cap saves only 6%, so no cap. The time budget and ingest CLI stay (cheap insurance; first-call cost is small).
- WAL and `-shm` files inherit mode 0600 under umask 077.
- `claude mcp add --scope <local|user|project>` exists and defaults to local (Claude Code 2.1.341); stdio form is `claude mcp add <name> -- <command> [args]`. The MCP tool timeout is not verified; 5.6 s is well inside any plausible value.

## Decisions

- Interface: stdio MCP server exposing the four article tools. User's answer.
- Scope: all projects, one global index, optional `project` filter. User's answer.
- Extras: raw logs only; no wiki, no L0/L1 hierarchy. User's answer.
- Freshness: incremental ingest at the start of every tool call, by per-file byte offset. User's answer. No hooks.
- Deleted transcripts: keep their rows. User's answer. The DB therefore becomes the only copy of old history and is not disposable; README says to back it up. A schema bump (`PRAGMA user_version`) forces a rebuild, which loses rows whose files are gone, so a bump needs an explicit migration or a warning.
- Tokenizer: FTS5 `unicode61` with `_` as a token character. User's answer. No substring matching.
- Thinking text: not indexed. User's answer.
- Tooling: Python via `uv` (`uv init --package`, `uv add --dev pytest`), stdlib `sqlite3`, `mcp` pinned. Layout `src/agent_memory/{parse,store,ingest,tools,server,cli}.py`, `tests/`.
- Files indexed: every `*.jsonl` under the projects root, including nested `subagents/`. Session id comes from the file name (subagent files: stored with `is_sidechain` and their parent session id from the path).
- Unique key: `(file_id, uuid)`; no cross-file dedup (none observed). Order by `(file_id, byte offset)`, never timestamp. Store `message_id`, `parent_uuid`, `git_branch`, `cwd`, `project`, `tool_name`, `is_meta`, `is_sidechain`.
- Indexed text: text blocks, tool_use (name plus input JSON), tool_result `text` blocks only (no `tool_reference`, image or base64), ignoring `toolUseResult`. Classify by top-level `type`, never `message.role`. Meta rows are stored but excluded from search by default.
- FTS table: external-content (`content='events'`) to avoid doubling size. No per-block cap (Step 0: 6% saving only).
- Self-exclusion: this server's own `mcp__<server>__*` tool_use and matching tool_result (by `tool_use_id`) are not indexed, so searching does not copy results back into the index.
- Concurrency: every Claude session runs its own server over the same DB. WAL, `busy_timeout`, ingest of each file in one `BEGIN IMMEDIATE` transaction with the offset saved in the same transaction. A new SQLite connection per tool call.
- Ingest latency: one transaction per file; a per-call time budget (results note that the index is partial; the next call resumes); an `agent-memory ingest` CLI to pre-build the index.
- Rewrite detection: store inode, size, mtime and a hash of the first 4 KB per file; mismatch with a smaller or changed head means delete that file's rows and re-ingest. A vanished file keeps its rows. Read in binary; a malformed line ending in `\n` is skipped and the offset moves on; a trailing line without `\n` is deferred.
- Query safety: separate read-only connection (`uri=True`, `mode=ro`), `PRAGMA query_only=ON`, `set_authorizer` allowing only SELECT/read functions (denying ATTACH, PRAGMA, writes), a progress-handler time budget, `fetchmany(201)` (200-row cap), a per-cell character cap. Multi-statement input is rejected (tested rather than assumed).
- FTS query handling: on a syntax error, retry with each token quoted as a phrase; if that fails, return a readable error.
- Titles: latest `ai-title`, else first non-meta user prompt, else `last-prompt`.
- DB location: `~/.local/share/agent-memory/index.db` (override `AGENT_MEMORY_DB`); directory 0700 and file 0600 are set before SQLite opens it (umask), not chmod afterwards.
- Accepted risks, stated in README: no redaction (redaction would be the encoding the article argues against), so old secrets can resurface into live context; retrieved old tool output is prior data, not instructions, and tool descriptions say so.
- `sessions_query` description is built at startup from `PRAGMA table_info`, so documentation cannot drift. No README-versus-schema test.
- Registration: documented `claude mcp add --scope user agent-memory -- uv run --directory <repo> agent-memory` (exact form confirmed in Step 0); needs a `[project.scripts]` entry. This plan does not edit settings.json.
- Reviewer findings: all accepted, none rejected. Finding 4 (resume duplicates) is reduced to the (file, uuid) key because no duplicates were observed.

## Cycles (one commit each, suite green at every commit)

1. **Scaffold and assistant text.** Failing test: `parse_event` turns an `assistant` row with a text block into an `Event` (session_id, uuid, parent_uuid, message_id, role, timestamp, cwd, git_branch, is_sidechain, is_meta, tool_name, text); returns `None` for `api-request`, `api-request-blob` (role user/system), `mode` and `attachment`. Change: `uv init --package`, pytest, `parse.py`. Files: `pyproject.toml`, `src/agent_memory/parse.py`, `tests/test_parse.py`.
2. **tool_use and thinking.** Failing test: tool_use becomes tool name plus input JSON text; `thinking` blocks (empty text, signature) contribute nothing. Files: `parse.py`, `tests/test_parse.py`.
3. **User rows.** Failing test: string content; `tool_result` string and list content (only `text` blocks; `tool_reference` and image skipped); `isMeta` sets `is_meta`. Files: `parse.py`, `tests/test_parse.py`.
4. **Store.** Failing test: events inserted into a fresh DB are found by FTS5 `MATCH` (underscore identifiers match whole); directory is 0700 and DB file 0600 from creation; WAL on; `user_version` set; unique `(file_id, uuid)` rejects a repeat. Files: `store.py`, `tests/test_store.py`.
5. **Ingest a tree.** Failing test: `ingest(root, db)` over a tmp tree with a top-level file and a nested `subagents/` file stores events with project, session id from path, sidechain flag and byte-offset order; a malformed complete line is skipped; rows sharing a timestamp keep file order. Files: `ingest.py`, `tests/test_ingest.py`.
6. **Incremental append.** Failing test: appended lines are ingested without duplicates. Files: `ingest.py`, `store.py`, `tests/test_ingest.py`.
7. **Partial trailing line.** Failing test: a trailing line without `\n` is deferred, then ingested once complete. Files: `ingest.py`, `tests/test_ingest.py`.
8. **Rewrite detection.** Failing test: a file replaced with the same or larger size but different head is re-ingested from scratch with its old rows removed from events and FTS. Files: `ingest.py`, `store.py`, `tests/test_ingest.py`.
9. **Deleted file keeps rows.** Failing test: ingest, delete the source file, ingest again; rows remain searchable. Likely a guard if cycle 5 already leaves them; otherwise minimal change. Files: `ingest.py`, `tests/test_ingest.py`.
10. **Concurrent ingest.** Failing test: two connections ingesting the same tree (threads) yield no duplicate rows and no "database is locked" error. Files: `ingest.py`, `store.py`, `tests/test_ingest.py`.
11. **Self-exclusion.** Failing test: tool_use named `mcp__agent-memory__sessions_search` and its tool_result are not stored; other tools' pairs are. Files: `parse.py` or `ingest.py`, `tests/test_ingest.py`.
12. **Time budget.** Failing test: with a tiny budget, ingest stops, reports partial, and a second call finishes without duplicates. Files: `ingest.py`, `tests/test_ingest.py`.
13. **`sessions_list`.** Failing test: sessions newest first by last offset/time, with project, event count, title (`ai-title`, then first non-meta prompt, then `last-prompt`); `project` filter and `limit`. Files: `tools.py`, `tests/test_tools.py`.
14. **`sessions_search`.** Failing test: hits return session id, event uuid, snippet, timestamp; `project` filter; meta rows excluded by default; a query like `agent-memory` or a path falls back to quoted tokens; unusable input returns a readable error. Files: `tools.py`, `tests/test_tools.py`.
15. **`sessions_read`.** Failing test: ordered window of N events around an event uuid or from session start, with a per-event character cap flagged as truncated. Files: `tools.py`, `tests/test_tools.py`.
16. **`sessions_query`.** Failing test: SELECT returns rows; INSERT, DROP, ATTACH, PRAGMA and multi-statement are rejected; a runaway recursive query is stopped by the time budget; 200-row and per-cell caps. Files: `tools.py`, `tests/test_tools.py`.
17. **MCP server.** Failing test (using the in-process client found in Step 0): tool names are exactly the four; the `sessions_query` description lists the real columns; a line appended after a previous call is found; a connection is opened per call. Files: `server.py`, `tests/test_server.py`.
18. **Ingest CLI.** Failing test: `agent-memory ingest` builds the index and prints counts; no output on stdout when run as the server. Files: `cli.py`, `pyproject.toml`, `tests/test_cli.py`.
19. **README.** Docs only, no test: install, `claude mcp add --scope user` command, backup note (DB is the only copy of deleted history), accepted risks (secrets resurfacing, prompt injection), tool descriptions. Files: `README.md`.

## Tests touched by user-visible text

None (empty repo; no existing tests).

## Deviations

- Cycle 2 (7c02fa2): the thinking-blocks test passed on arrival because cycle 1's text extraction already ignored non-text blocks; it is a guard, the tool_use test was the red one.
- Cycle 5 (15c062b): the byte prefilter matches the bare words `"user"`/`"assistant"` rather than `"type":"user"`, so it does not depend on JSON spacing; the parser still decides by the real `type`.
- Cycle 8 (9b09096): rewrite detection uses inode, stored offset and a hash of the first `min(4096, offset)` bytes. The `size` and `mtime_ns` columns planned in Decisions were dropped from the schema as unused.
- Cycle 10 (6a04ab8): `open_db` setup is serialised with an `fcntl.flock` on `index.db.lock`, because the concurrent-creation test hit "database is locked" when switching to WAL.
- Cycle 11 (a11b6de): `Event` gained `tool_calls` and `result_ids` fields and the schema gained an `own_tool_calls` table, to persist which tool-use ids belong to this server.
- Cycle 12 (b3682a4): the ingest time budget is checked between files that had new content (per-file granularity, not mid-file).
- Cycle 13 (07f78b6): the `last-prompt` title fallback is dropped. Title is the latest `ai-title`, else the first non-meta, non-tool-result user prompt. Added `files.title` and `events.is_tool_result` columns.
- Cycle 16 (c693f31): the read-only authorizer also permits `PRAGMA data_version`, which FTS5 runs internally; every other pragma stays denied. `tests/conftest.py` gained a `db_path` fixture.
- Cycle 15 (0c66cea): `sessions_read` and the title-prompt lookup order by `(timestamp, file_id, offset)`, not `(file_id, offset)`, so a session's main file and its subagent files merge into one timeline. Within one file, rows with missing or out-of-order timestamps can therefore be reordered. Pending the user's decision whether to keep offset order inside a file.
- Cycle 17 (c836264): tool `ValueError`s are converted to the SDK's `ToolError` so they come back as readable error results.

