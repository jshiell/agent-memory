# Plan 2: Ingest and index correctness

## Problem

A review of the code on 2026-12-26 (at 6295b96, 68 tests passing) found these defects. All were reproduced except where marked.

1. **One bad line disables every tool, permanently.** `_ingest_line` catches only `ValueError` and `KeyError` raised while parsing. A repeated or null uuid, a lone surrogate, a non-object JSON line, a string `message`, a non-object content block or a null tool name raises elsewhere. Ingest then fails at the same line on every call, and later files are never reached. A transcript deleted during the scan raises `FileNotFoundError`.
2. **Words in tool inputs are not searchable.** `json.dumps` escapes newlines, tabs and non-ASCII, so `alpha⏎bravo` is indexed as `alpha`, `nbravo`. 229 of the 640 tool calls on disk contain newlines.
3. **A shortened or replaced transcript erases its history.** The old rows are deleted, against plan 1's decision to keep history.
4. **Partial results look complete.** The server ignores `IngestResult.partial`. Plan 1 promised a note; the omission is not in its Deviations. Files are processed alphabetically, so the newest may be the ones missing.
5. **Some rewrites go unnoticed.** Only the first 4 KB is hashed, so a later change leaves old text mixed with new.
6. **An interrupted first run breaks the database.** Tables exist but `user_version` is 0, so every later open fails with "table files already exists".
7. **`sessions_read` can reorder events within one file.** This is plan 1's pending cycle 15 decision. Transcripts on disk have 18 adjacent out-of-order pairs.
8. **Smaller defects.**
   - Negative `limit` and `count` bypass the limits.
   - Binary cells crash `sessions_query`, `select ?` gives a misleading error, and shortened cells are not flagged.
   - An unknown project silently returns nothing.
   - `custom-title` rows are ignored.
   - `os.umask` is process-wide, so concurrent calls could race (from reading, not reproduced).

**Constraint:** the live index holds 689 files, of which 651 no longer exist on disk. It cannot be rebuilt from transcripts, so stored rows must be migrated in place.

## Spike results (2026-12-26, on scratch copies)

The copy was complete: event count (17,442), file count (689) and latest timestamp matched the live index.

- **Migration:** all 5,556 stored tool-call rows matched `<name> <json>` and converted, with no encoding failures. Conversion plus an FTS `rebuild` took 0.19 s. Rolling back also restored `user_version`, and the FTS integrity check passed.
- **Size:** tool-call text is 4.6 MB of a 32 MB index, so keeping the original JSON as well is cheap.
- **Backup:** `Connection.backup` took 0.04 s. It hangs when run on a connection that holds its own write transaction. It succeeds through a second connection while the first holds the write lock.
- **Old code against a renamed `files.offset`:** ingest fails with "no such column: offset", and nothing is written or deleted.
- **Negative offsets for vanished events:** a prototype ran versions A, B, A, then a rewrite seen empty, half-written and complete, then a truncation. No duplicates, no lost events, and the FTS integrity check passed.
- **Schema creation:** `executescript("begin; ...; pragma user_version=1; commit;")` works.
- **Bind errors:** unsupported value types raise `sqlite3.ProgrammingError`; oversized integers raise `OverflowError`.
- **Read order:** a running maximum of `timestamp` per file keeps file order and still merges files by time.
- **Custom titles:** the field in `custom-title` rows is `customTitle`.

Not run yet: the complete version 2 migration as one piece (cycle 5 tests it).

## Decisions

Review findings from 2026-12-26 are folded in. The first two were put to the user, who accepted the recommendations.

- **Keep the original tool-input JSON** in a new `events.tool_input` column: a JSON array of `{"name", "input"}`, one entry per tool call in the row. `text` holds the searchable form. The flattened form alone would lose nesting and types, and for most sessions no other copy exists.
- **Lock out servers running older code.** The migration renames `files.offset` to `files.ingested_to`, so old code fails before it writes. Sessions open during the upgrade lose the memory tools until restarted.
- **Bad lines: skip, keep and report.** Each line runs in a savepoint. On `ValueError`, `KeyError`, `TypeError`, `AttributeError`, `OverflowError`, `RecursionError`, `sqlite3.IntegrityError` or `sqlite3.ProgrammingError`, roll back that line and store it in `skipped_lines(file_id, offset, error, raw)`, with `unique(file_id, offset, raw)` so a re-ingest does not record it twice. Other SQLite errors (locked, disk full) still propagate. Replaying stored lines is left to a later version.
- **Repeated uuid in one file: keep the first**, and record the second as skipped. The `unique(file_id, uuid)` key stays.
- **Lone surrogates: replace the character, keep the row.** Applies to event text and titles, including text decoded during the migration.
- **Files that fail to open:** roll back that file and continue. A vanished file needs no report. Any other `OSError` is counted in `IngestResult.unreadable_files`.
- **Tool input text: one `key: value` line per leaf value, after the tool name.** Values are unescaped; nested keys use the innermost name.
- **Schema version 2, one migration.** Adds `files.tail_hash`, `files.custom_title`, `events.tool_input` and `skipped_lines`; renames `files.offset`; converts stored tool-call text; rebuilds FTS. Everything arrives together so version 2 never changes after it lands. A row that does not parse is left unchanged and never fails the migration.
- **Migration order,** under the setup lock:
  1. `BEGIN IMMEDIATE` on connection A, then re-read `user_version`.
  2. Back up through a second connection B to a 0600 temporary file, close both, and rename it into place.
  3. Migrate and commit on A.
- **Backups are never overwritten or deleted.** Use `index.db.v1.bak`, or the next free `index.db.v1.bak.N`.
- **Newer schema than the code knows: refuse with a readable error.**
- **Rewritten files: one `files` row, with vanished events at negative offsets.** On a rewrite, subtract the stored end position from every event offset of that file, then ingest from 0. Each insert first deletes an event with the same file and uuid and a negative offset; the line's savepoint restores it if the insert fails. The title stays unless the new version sets one. FTS is unaffected because only inserts and deletes have triggers.
- **Rewrite detection: also hash the 4 KB before the stored position.** An empty `tail_hash` (migrated rows) means unknown: accept the file and fill it in. Use one file handle and `os.fstat` for reading, hashing and the inode, so a file replaced part-way cannot mix versions. A same-length edit between the two hashed ranges stays undetected.
- **Order files newest first by mtime.** Files that vanish before `stat` are skipped.
- **Report an incomplete index.** List tools return `{"result": [...]}`, matching today's structured output. All four tools add `index_partial`, `skipped_lines` (total stored) and `unreadable_files` only when they apply. "No session", "No event" and unknown-project errors add a note when the index is partial. The text form becomes one JSON object rather than one per item.
- **Read order: file order within a file, time order between files.** Sort by the running maximum of `timestamp`, partitioned by `file_id, offset < 0`; break ties by `is_sidechain`, `file_id`, `offset`. Leading missing timestamps use the first real one in their partition. This settles plan 1's pending decision.
- **Title order:** `custom_title`, `ai-title`, then the first human prompt, preferring the main file over subagent files. `custom-title` rows before a stored position are not backfilled.
- **Limits: reject out-of-range values with a readable error.** `limit` and `count` are 1 to 200; `max_chars` is at least 1.
- **Unknown project: error with up to five suggestions,** the indexed names containing the last path component of the given text, ignoring case. Compare with `instr`, not `LIKE`, because `_` and `%` are wildcards. Descriptions say the filter takes the encoded name shown by `sessions_list`.
- **Binary cells become `<binary, N bytes>`**; `cells_truncated` reports shortened cells.
- **The umask stays as it is.** Creating files another way risks closing a raw descriptor on a live database, which drops SQLite's locks. The race is unreproduced and mostly matters at first creation.
- **Development: a separate git worktree, with `AGENT_MEMORY_DB` set to a scratch file for every command.** The worktree stops live sessions running unfinished code; the variable stops development commands opening the live index. Neither is enough alone.

## Cycles (one commit each, suite green at every commit)

1. **Lone surrogates are kept.** Failing test: event text and a title containing one are stored with a replacement character, and the surrounding words are searchable. Files: `parse.py`, `tests/test_parse.py`, `tests/test_ingest.py`.
2. **Vanished and unreadable files.** Failing tests: a file deleted between listing and opening is skipped, leaves no `files` row or open transaction, and other files are indexed; a file that cannot be read is counted. Files: `ingest.py`, `tests/test_ingest.py`.
3. **Atomic schema creation and version check.** Failing tests: a failure part-way through creation leaves an empty database that opens normally next time; a newer `user_version` is refused readably; connections are closed on failure. Files: `store.py`, `tests/test_store.py`.
4. **Backup helper.** Failing tests: the backup is 0600 and readable as version 1; an existing backup is not overwritten; it completes while another connection holds the write lock (with a timeout, so a hang fails the test). Files: `store.py`, `tests/test_store.py`.
5. **Searchable tool inputs, with migration to version 2.** These share a commit so old and new rows never differ in format. Failing tests:
   - Words after newlines and tabs, and accented words, are found; nested objects, lists and non-string values render; `tool_input` holds the original JSON.
   - A version 1 database built from a frozen copy of the old schema migrates: the same words are found, old escaped tokens are not, `tool_input` is filled, and non-tool rows are unchanged.
   - A row that does not parse is unchanged, and an escaped lone surrogate does not fail the migration.
   - The old code's `select offset, inode, head_hash from files` fails.
   - A backup exists and still holds version 1.
   - A failure mid-migration leaves version 1 intact, and the next open succeeds.
   - Guard: two concurrent opens migrate once.

   Files: `parse.py`, `store.py`, `ingest.py`, `tests/test_parse.py`, `tests/test_store.py`.
6. **Bad lines do not stop ingest.** Failing test, parametrised over a repeated uuid, a null uuid, a non-object line, a string `message`, a non-object block, a null tool name and an object as timestamp: good lines before and after it, and a later file, are indexed; the raw line is in `skipped_lines`; a second run adds nothing. Files: `ingest.py`, `store.py`, `tests/test_ingest.py`.
7. **CLI reports problems.** Failing test: output includes skipped lines and unreadable files when above zero. Files: `cli.py`, `tests/test_cli.py`.
8. **Rewrites keep vanished history.** Failing tests:
   - After a truncation, old and new events are both searchable in the same session.
   - Versions A, B, A leave each event once.
   - A rewrite seen empty, then half-written, then complete leaves each event once.
   - A bad new line does not remove the old event with the same uuid.
   - Guards: the title survives; an identical file with a new inode leaves no duplicates.

   Files: `ingest.py`, `store.py`, `tests/test_ingest.py`.
9. **Detect rewrites past the first 4 KB.** Failing test: same first 4 KB, different tail, and the new text replaces the old. Guard: a migrated row with an empty `tail_hash` is not treated as rewritten. Files: `ingest.py`, `tests/test_ingest.py`.
10. **Newest files first.** Failing test: with a zero budget, the file with the latest mtime is ingested first. Files: `ingest.py`, `tests/test_ingest.py`.
11. **Read order.** Failing tests: out-of-order and missing timestamps keep file order; subagent events still merge by time; a late vanished event does not displace current ones; ties put the main file first. Files: `tools.py`, `tests/test_tools.py`.
12. **Titles.** Failing tests: `custom-title` wins even when an `ai-title` follows; a main-file prompt wins over an earlier subagent prompt. Files: `parse.py`, `ingest.py`, `store.py`, `tools.py`, `tests/transcripts.py`, `tests/test_tools.py`.
13. **Argument checks.** Failing tests: out-of-range `limit`, `count` and `max_chars` are rejected; an unknown project, including a real path, gives suggestions; descriptions explain the project name. Files: `tools.py`, `server.py`, `tests/test_tools.py`, `tests/test_server.py`.
14. **Report an incomplete index.** Failing test, per tool: each of the three keys appears when it applies and is absent otherwise; "not found" errors carry the note when partial. Files: `server.py`, `tests/test_server.py`.
15. **`sessions_query` results.** Failing tests: a binary cell works through the server; `select ?` reports a binding error; `cells_truncated` is set. Files: `tools.py`, `tests/test_query.py`, `tests/test_server.py`.
16. **README and manual check.** Docs only: skipped lines, incomplete-index keys, vanished history, `tool_input`, backups, project names and limits. Create `docs/manual-checks.md` with the rollout check below.

## Existing tests affected

Two passing tests assert behaviour this plan deliberately changes. **Approving the plan approves these edits:**

- `test_tool_use_block_becomes_name_and_input_json` (cycle 5) expects `Bash {"command": "ls"}`; it becomes `Bash\ncommand: ls`.
- `test_file_truncated_below_stored_offset_is_reingested` (cycle 8) expects the old rows to be gone; it will expect them kept.

These cover touched output and should pass unchanged:

- `test_ingest_command_builds_the_index_and_prints_counts` ("1 sessions, 2 events")
- `test_file_rewritten_with_different_content_is_reingested_from_scratch` (same uuids, so new text replaces old)
- `test_each_call_ingests_new_transcripts_first` (`{"result": []}`)
- `test_query_rejects_multiple_statements` ("one statement")
- `test_same_uuid_in_same_file_is_rejected` (the store still rejects; ingest handles it)

## Rollout (done by the user)

1. Before merging, quit every Claude Code session. Run the old `uv run agent-memory ingest` and note the counts. With nothing running, copy the whole `~/.local/share/agent-memory/` directory somewhere safe.
2. Merge. If an agent session does the merge, quit it straight afterwards.
3. Run `uv run agent-memory ingest`. Expect at least the noted counts, and `index.db.v1.bak` beside the index.
4. Start a session and search for a word that begins a line in an old tool call.

To undo: quit all sessions, check out the previous commit, remove `index.db`, `index.db-wal` and `index.db-shm`, then **copy** `index.db.v1.bak` to `index.db`. Events indexed since the migration are recovered only if their transcripts still exist.

## Out of scope

- Redaction, substring search, and a wiki or summary layer (plan 1 decisions).
- Recovering rows already deleted by an earlier rewrite.
- Repairing a database already left half-created by defect 6. It holds no events, so it can be deleted.
- Replaying `skipped_lines`, and pruning backups or vanished events.
- The `os.umask` race (see Decisions).

## Deviations

- Cycle 5 (2d5fd34): the backup is taken after converting but before committing, not before converting. The second connection still sees version 1 until the commit. In the planned order, a migration that kept failing would leave another 32 MB backup on every tool call. A failure of the commit itself (such as a full disk) can still leave one per attempt.
- Cycle 5 (2d5fd34): the migration lives in a new `migrate.py` with its tests in `tests/test_migrate.py`, and the cycle 4 backup helper moved from `store.py` to `backup.py` to avoid an import cycle. The version 1 schema is frozen in `tests/schema_v1.sql`.
- Cycle 5 (2d5fd34): `test_tool_use_block_becomes_name_and_input_json` was also renamed, to `test_tool_use_block_becomes_name_and_labelled_input`.
- Cycle 11 (2cec9bb): events before the first timestamp in a file sort by the earliest timestamp in that file, not the first one. SQLite has no simple "first non-null" window function, and order within the file is the same either way.
- Cycle 8 (a1a8971): `test_file_truncated_below_stored_offset_is_reingested` was also renamed, adding `_and_keeps_its_history`.
- After the audit (469e0ef): cycle 10's file listing stopped on any `stat` error other than a missing file; such paths are now counted as unreadable.
- After the audit (6e99971): the migration leaves a row unchanged when its input is nested too deeply, and converts only JSON formatted exactly as version 1 wrote it.
- After the audit: the `sessions_query` description also lists `skipped_lines`, and guard tests cover searching fresh tool inputs and titles after a rewrite.

## Known limitations (accepted for now, from the audit)

- A transcript overwritten in place, at the same length, between being read and fingerprinted can miss its new events. The window is tiny.
- A bad line that moves when its file is rewritten is recorded in `skipped_lines` twice.
- Project suggestions miss real paths containing `.` or `_` when Claude Code encodes those characters differently.
- A folder with no permissions at all is skipped without being counted.
