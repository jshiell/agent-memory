# Plan 3: Index OpenCode 2 sessions

## Problem

The request: "extend this tool to support OpenCode 2 as a backend". OpenCode 2 can already start this server over MCP, but the index holds only Claude Code transcripts:

- Ingest walks `*.jsonl` files under one root (`src/agent_memory/ingest.py:31`, `:52`), and that root is `~/.claude/projects` (`src/agent_memory/cli.py:17`).
- `parse_event` knows only Claude Code's row format (`src/agent_memory/parse.py:27`).
- The only own calls it skips are those named `mcp__agent-memory__…` (`src/agent_memory/ingest.py:16`).
- Nothing in the index says which tool a session came from (`src/agent_memory/store.py:12`).

### What OpenCode 2 stores

Read from the source of v2.6.7 (commit e78283a2). Paths are relative to its `packages/`.

- **Place:** one SQLite database in WAL mode, `$XDG_DATA_HOME/opencode/opencode.db`, by default under `~/.local/share` (`util/src/global-roots.ts:5`). `OPENCODE_DB` overrides the name, resolved against that folder. Builds from other channels use `opencode-<channel>.db` (`cli/src/database-path.ts:4`).
- **Secrets:** the same database holds credentials and account tokens.
- **Tables needed:** `session_v2`, `session_message`, `session_part` and `event_sequence`. `session_part` came in a later migration (`core/src/database/migration/20261029002625_session_part.ts`), so older version 2 databases lack it.
- **Assistant content:** the message's `session_part` rows in order, followed by any content still inline in the message (`withParts`, `core/src/session/history.ts:134`). Both forms occur.
- **Changes:** rows are edited in place. `event_sequence.seq` advances in the same transaction as every durable event (`core/src/bus.ts:430`). `session_v2.time_updated` does not move for every change, so it cannot be the signal.
- **Text while streaming:** saved empty at the start and complete at the end, never half-written (`core/src/session/message-updater.ts:309`).
- **Removals:** a committed revert deletes messages from a point onwards.
- **Subagents:** separate sessions with `parent_id` set. Forks have no `parent_id`; their messages are copies with new ids.
- **Tool names:** a direct MCP call is recorded as `agent-memory_sessions_search` (`core/src/tool/runtime.ts:403`). By default MCP tools run through Code Mode instead: the recorded tool is `execute`, and `state.metadata.toolCalls` lists inner calls such as `agent-memory.sessions_search` (`core/src/codemode/tool.ts:903`, `:1474`).
- **OpenCode 1 history:** OpenCode moves it into the version 2 tables itself (`core/src/database/v1-migration.bun.ts`). An imported session with no messages gets sequence `-1` (`:947`).
- **Media:** only file bytes are moved out to blobs (`core/src/session/blob.ts`). Text stays in the rows.

### Spike results (2026-12-27, isolated OpenCode instance)

- Importing a session with `opencode session import` wrote inline content, no `session_part` rows, and times in epoch milliseconds.
- Python's `sqlite3` with `mode=ro` reads the database while OpenCode has it open, including during a write. It also works with OpenCode closed, but then leaves `-wal` and `-shm` files beside the database.
- It fails if OpenCode is closed, those files are absent and the folder is read-only.
- Reading and parsing a made-up session of 20,000 tool parts (about 40 MB) took 0.5 s, and comparing its text 0.1 s.
- Claude Code's folder name equals the session directory with every character other than A-Z, a-z and 0-9 replaced by `-`, in all 9 project folders on this machine that could be compared (longest path 119 characters).

**Not verified:** nothing has been run against a real session with `session_part` rows, reverts, subagents or MCP calls. Those facts come from the source. The sandbox blocks the real OpenCode database, and it should stay blocked because of the credentials. The manual check in the last cycle covers this.

## Decisions

The first seven were put to the user, who chose the recommended option each time.

- **Scope: a second source in the same index.** Either client searches both tools' history. OpenCode is skipped when it is not installed.
- **Project name: the session directory encoded as Claude Code does it.** One filter then finds both tools' sessions for a folder.
- **Content: match Claude Code.** Index user and assistant text, tool calls and results, and shell commands with their output. Compaction summaries, skills, system and synthetic text are meta. Reasoning is left out.
- **Reverted or deleted text stays searchable,** as for Claude Code.
- **Add a `source` field,** `claude-code` or `opencode`, to `sessions_list`, `sessions_search` and the `files` table. There is no source filter argument. This needs schema version 3.
- **Subagents belong to the parent session,** flagged `is_sidechain`, as for Claude Code.
- **Forks are indexed whole.** Duplicate hits are accepted; leaving out the copied part would make a fork unreadable on its own.

Settled while drafting:

- **Open read-only and name every column.** Query only the four tables above, never `select *`, and never copy the database, so credentials cannot reach the index. Do not use SQLite's `immutable` option, which ignores the WAL and would miss recent messages.
- **One `files` row per OpenCode session,** with path `<database path>#<session id>`. A subagent's row carries its topmost ancestor's session id and project.
- **File path and connection:** resolve the database path first, so one database reached by two paths is not indexed twice, and build the `mode=ro` address with `as_uri()`.
- **When to re-read:** take the larger of `event_sequence.seq` and the session's highest `session_message.seq`, each `-1` when missing. OpenCode guards against a missing or rewound sequence the same way (`core/src/bus.ts:37`). `files.ingested_to` holds that value plus 2, so 0 still means never read. Read a session again when that value, its project, its session id or its title differs from the stored row. Compare titles after `storable`, or an altered title would cause a re-read on every call.
- **Lock order:** list the sessions that need reading without a lock. For each one, `begin immediate` on the index, check its row again, then read its sequence and content in one OpenCode read transaction. A slow server then cannot write older data over newer.
- **Re-read whole sessions and store only differences.** There is no reliable marker for which messages changed. An event has changed when its offset, role, timestamp, meta flag, tool name, text or tool input differs; `cwd` is left out, so moving a session does not rewrite it. Unchanged events keep their row. Changed ones are deleted explicitly and then inserted, because FTS has no update trigger (`src/agent_memory/store.py:59`) and `insert_event` removes only copies with a negative offset (`:126`).
- **Vanished events get `offset - 2^62`,** which is always negative and keeps their order. Only events with `offset >= 0` are moved: shifting the same event three times leaves the integer range (reproduced). An event that comes back gets its normal offset again. A part that is malformed on this read does not count as vanished, so its stored copy stays (precedent: `tests/test_ingest.py:333`). Negative offsets already mean "no longer in the transcript" (`src/agent_memory/store.py:119`).
- **Text edited in place is replaced, not kept twice.** This matches a rewritten Claude Code event with the same uuid (`src/agent_memory/store.py:124`).
- **Event ids:** the message id for single-event messages, `<message id>:<position>` for assistant content, and `:result` added for output. Position counts parts and inline content together, so it survives OpenCode moving inline content into parts.
- **Timestamps:** epoch milliseconds become `YYYY-MM-DDTHH:MM:SS.mmmZ`, because times are compared as text. A call uses its created time, a result its completed time, other assistant content its message's time.
- **Text:** index only `text` items of tool output, since file items and user attachments can hold inline base64. Pass all text and titles through `storable`.
- **Offsets:** `seq * 2^20 + position * 2`, plus 1 for output. This keeps transcript order, and later messages do not shift earlier ones.
- **Index tool calls and shell commands only once finished.** Otherwise a running `execute` that is calling this server would be indexed before it can be recognised.
- **Own calls:** skip a tool named `agent-memory_…`, and any `execute` whose recorded calls include a name starting `agent-memory.` or `agent-memory_`, with their results. Code Mode also accepts the underscore form for tools it does not list (`core/src/codemode/tool.ts:1259`). This assumes the server is registered as `agent-memory`, as the Claude Code prefix already does.
- **Failures:**
  - No database, or one without `session_v2`: skip silently.
  - A database that cannot be read: count 1 in `unreadable_files`, and keep what is indexed.
  - A message or part of unexpected shape: keep it in `skipped_lines` and carry on.
  - Errors writing the index itself still propagate. Both databases raise the same Python errors, so OpenCode reads go through one function that raises its own exception, and only that is caught.
- **Claude Code first, then OpenCode with the time that is left.** If Claude Code's pass runs out of time, the call reports `index_partial` and OpenCode waits for the next call. Every call makes progress, so repeated calls finish. The time left never goes below zero, and a result is partial only when sessions that need reading remain.
- **Missing parent:** OpenCode deletes a parent before its subagents (`core/src/session.ts:446`). If an ancestor's row is missing, a known subagent keeps its stored session id and project; a new one uses the last parent id it can reach. A loop of parents ends the search.
- **An empty `OPENCODE_DB` counts as unset.** OpenCode would resolve it to the data folder, which is not a database.
- **Upgrade in one transaction, straight to version 3,** with one backup named after the starting version, which is read inside the transaction. Starting from version 2 must not run the version 1 text conversion. A version 1 index gets only `index.db.v1.bak`, which `tests/test_migrate.py:136` already requires.
- **Servers still running version 2 code are refused** with the existing "newer version" error (`src/agent_memory/store.py:89`), since the database is opened on every call.
- **`build_server` takes `opencode_db=None` as a new last argument,** so existing calls keep working.

From the review on 2026-12-27. The user accepted all findings except these, which are settled as follows:

- **Edited parts: documented, not handled.** If a message loses a part, ids by position shift, so that text can be lost and a later part appear twice. In OpenCode 2.6.7 only tests publish the event that does this (`session.message.content.updated`). Matching parts by text would be code for a case that does not occur.
- **No skipping of scripts that merely mention `agent-memory`.** A finished `execute` records its calls (`core/src/codemode/tool.ts:903`), and one ended by a restart carries only a short notice (`core/src/session/execution/restart.ts:572`). A name match would lose unrelated scripts.
- **A shell command may serve as the title of an untitled session.** The user typed it, and it costs no extra code.

## Cycles (one commit each, suite green at every commit)

Develop in a separate worktree with `AGENT_MEMORY_DB` set to a scratch file, so that the live index is not upgraded early.

Cycles 4 to 24 test through `ingest_opencode(database, conn, budget_seconds=None)`, using a builder in `tests/opencode_db.py` that creates the four tables with OpenCode's column names. Nothing calls it in production until cycle 25. Unless a cycle says otherwise, its files are `src/agent_memory/opencode.py` and `tests/test_opencode.py`.

**Index and lookup**

1. **Schema version 3.** Failing test: a version 2 index opens as version 3 with its rows intact, `files.source` set to `claude-code`, and `index.db.v2.bak` beside it. Run the failed-upgrade and concurrent-open tests from version 2 as well. Guards: the existing version 1 tests, including the single backup; a version 2 row whose text looks like a version 1 tool call is unchanged. Change: replace `migrate_v1_to_v2` with one `migrate` that runs the needed steps in one transaction, keeping the names `back_up` and `convert_tool_text` that the tests patch; add `source text not null default 'claude-code'` as the last column of `files`. Files: `migrate.py`, `store.py`, `tests/schema_v2.sql` (a copy of today's schema), `tests/test_migrate.py`.
2. **Return `source`.** Failing test: `sessions_list` and `sessions_search` return `source` for each row, with one file set to `opencode`. Files: `tools.py`, `tests/test_tools.py`.
3. **Find the database.** Failing test, one case each: default path; `XDG_DATA_HOME` set and empty; `OPENCODE_DB` relative, absolute and empty; `:memory:` gives none. Change: `default_opencode_db()`, and an automatic fixture that sets `HOME` to a temporary folder and clears both variables, so tests never open a real database. Files: `cli.py`, `tests/conftest.py`, `tests/test_cli.py`.

**Content**

4. **User and assistant text.** Failing test: a session with inline content is indexed with its project, title, source, timestamps and order, without reasoning or empty text, and `sessions_read` returns it. Files: also `store.py`, `tests/opencode_db.py`.
5. **`session_part` rows.** Failing test: parts come first in order, then inline content. Guard: a database without the table still works.
6. **Finished tool calls.** Failing test: a call event (`tool_name`, `tool_input`, `key: value` text) and a result event (`is_tool_result`) holding only text items; running calls are absent. Reuse `tool_call_text` and `tool_input_json`.
7. **Failed tool calls.** Failing test: the result includes the error message.
8. **Shell commands.** Failing test: a finished command gives a user event and a result event; a running one is absent.
9. **Meta text.** Failing test, one case per type: completed compaction, skill, system and synthetic messages are found only with `include_meta`. Guard: other message types store nothing.
10. **Skip own direct calls.** Failing test: `agent-memory_sessions_search` leaves no events.
11. **Skip own calls through `execute`.** Failing test: the dotted and the underscore name each leave no events. Guard: an `execute` with only other calls is indexed.

**Changes**

12. **Skip unchanged sessions.** Failing test: a second ingest reads no messages when nothing changed, including when the sequence row is missing.
13. **Store only differences.** Failing test: edited text replaces the old text in search, a tool call that finishes later appears, and unchanged events keep their row ids. Files: also `store.py`.
14. **Renamed or moved sessions.** Failing test: title and project follow, without a new sequence, and events keep their row ids.
15. **Keep removed text.** Failing test: after a revert and new messages, the removed events are still searchable, with negative offsets in their original order that stay the same over three more re-reads. Guard: after the session is deleted, all its events remain. Files: also `store.py`.
16. **Returning events (guard).** An event that comes back has one row and its normal offset.
17. **Two servers at once (guard).** Concurrent ingests of a changing session leave no duplicates, no errors and the newest text.

**Subagents**

18. **Subagents in the parent session.** Failing test: a nested subagent's events appear under the topmost session, flagged `is_sidechain`; the list shows one session with the parent's title; when the parent moves, the subagent's project follows.
19. **Missing parent.** Failing test: a known subagent whose parent is gone keeps its session and project. A loop of parents does not hang.

**Failures and time**

20. **Malformed rows.** Failing test: a malformed message and a malformed part each land in `skipped_lines` once, even after a second read; the rest is indexed, and an earlier good copy stays.
21. **Nothing to read.** Failing test: a missing database, and one without `session_v2`, give a clean result.
22. **Unreadable database.** Failing test: a file that is not a database counts as 1 unreadable. Guard: a locked index still raises.
23. **Newest first.** Failing test: the most recently updated session is read first.
24. **Time budget.** Failing test: with a zero budget one session is read and the result is partial; repeated calls finish, and the last one is not partial.

**Connection**

25. **Server and command line.** Failing tests: one `sessions_search` call and one `agent-memory ingest` each cover both tools' sessions; partial and unreadable results from the two sources are combined. Change: `ingest_all` in a new `sources.py`, which takes the already open connection. Files: `sources.py`, `server.py`, `cli.py`, `tests/test_server.py`, `tests/test_cli.py`.
26. **Tool description.** Failing test: the `sessions_list` description names OpenCode. Files: `server.py`, `tests/test_server.py`.
27. **Documentation (no test).** README:
    - setup for OpenCode, and `OPENCODE_DB` for other channels;
    - the `source` field, and what is and is not indexed;
    - the version 3 upgrade and the `-wal`/`-shm` files;
    - under accepted risks, that text now crosses between the two tools and their model providers.

    `docs/manual-checks.md`:
    - Upgrade the live index to version 3. Starting a server upgrades it, so quit all sessions and note the counts before the new code first runs; then upgrade, compare, and include undo steps.
    - Check against the user's real OpenCode database: a session with tool calls, a subagent, a revert, and a search made from OpenCode that does not find itself.

    Files: `README.md`, `docs/manual-checks.md`.

## Tests touched by user-visible text

No existing assertion needs to change. These pin nearby output and must stay green:

- `tests/test_server.py:33` (exactly four tools), `:39` ("not instructions"), `:44` (table names in the query description), `:51` (empty result), `:60` (one `open_db` per call), `:104` (project filter wording), `:128-168` (warning keys and "index is still catching up"), `:179` (`skipped_lines` columns).
- `tests/test_store.py:61`, `:66`, `:94` (schema version, repeated uuid rejected) and `tests/test_ingest.py:151` (time budget).
- `tests/test_cli.py:34` (clean stdout), `:9` and `:47` (the exact "Indexed …", "Skipped lines kept for later" and "Files that could not be read" lines).
- `tests/test_migrate.py:86`, `:105`, `:116`, `:136` (schema match, backup name, failed upgrade, single backup).

No test contains the words "Claude Code" from the `sessions_list` description.

## Out of scope

- A source filter argument.
- Finding databases of other OpenCode channels automatically.
- Reading OpenCode 1 databases that OpenCode 2 has not imported.
- Removing duplicate hits from forks.

## Known limitations

- A live OpenCode session is read whole on every call that follows a change. The time budget is checked between sessions, not within one.
- A tool call left unfinished by a crash is not indexed until OpenCode marks it as failed, which happens when that session next runs.
- A script that `execute` moved to the background reports its output later as synthetic text. If it searched this index, those results are stored as meta, hidden by default.
- OpenCode's one-time import of version 1 data can replace a session's messages without changing its sequence. Such a session is not read again until its next change.
- If OpenCode ever removes a part from a kept message, that text can be lost and a later part appear twice (see Decisions).
- Text edited in place in OpenCode replaces the earlier version in the index.
- If the server is registered under another name, its own calls are indexed.

## Deviations

- **Cycle 14 (ef57870):** titles do not go through `storable`. Text that is not valid UTF-8 made Python refuse the row, and with it the whole database, so all text read from OpenCode is decoded with a replacement character instead. That also keeps the title comparison stable. Text inside JSON still goes through `storable`.
- **Cycle 17 (6f2a6f2):** not only a guard. Taking the index lock before reading, and checking the session again under it, had not been built by an earlier cycle, so two of its three tests failed first.
- **Cycle 19 (5b5d482):** also covers a session deleted between listing and reading, which is passed over.
- **Between cycles 19 and 20 (8bb2f53):** an extra commit makes the test builder change rows and sequence in one transaction, as OpenCode does. Without that the concurrency test failed now and then.
- **After cycle 20 (3d82192):** an extra commit passes tool names through `storable`, since half an emoji in one stopped the ingest.
- **Cycle 22 (6c2240c):** also counts a folder that may not be read as unreadable, instead of treating OpenCode as not installed.
- **Cycle 25 (31a55b4):** also tests a real server process started from the command line.
- **After cycle 27 (c06c519, 37c92b4, 483f1cb):** extra commits from the audit. An impossible time that raised `OSError` stopped the ingest; a malformed assistant message hid its good parts; and tests now guard the read-only open, the tables read, the single snapshot, the resolved path, and a change without a sequence row.
