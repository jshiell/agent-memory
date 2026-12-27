# Manual checks

Checks only the user can do. Mark one verified only with evidence (date and what was seen).

## Upgrade the live index to schema version 2

- **From:** plan 2 (`docs/plans/2-ingest-correctness.md`), cycle 5
- **Status:** verified 2026-12-26
- **Evidence:**
  - The index is at version 2 and passes its integrity check: 592 sessions and 17,692 events, up from 591 and 17,442 in `index.db.v1.bak`.
  - Compared row by row with the backup: no events, files or titles missing, and no other text changed. All 5,636 tool calls have their original input.
  - `sessions_search` found two old tool calls by words that begin a line ("Consequences", "removals"). The backup's index does not find those calls.

Steps:

1. Before merging, quit every Claude Code session. In the repo, still on the old code, run `uv run agent-memory ingest` and note the counts.
2. With nothing running, copy the whole `~/.local/share/agent-memory/` directory somewhere safe.
3. Merge. If an agent session does the merge, quit it straight afterwards.
4. Run `uv run agent-memory ingest`.
5. Start a session and search for a word that begins a line in an old tool call.

Expected:

- Step 4 prints at least the counts from step 1, and `index.db.v1.bak` appears beside the index.
- Step 5 finds the tool call.

To undo: quit all sessions, check out the previous commit, remove `index.db`, `index.db-wal` and `index.db-shm`, then copy `index.db.v1.bak` to `index.db`. Events indexed since the upgrade come back only if their transcripts still exist.

## Upgrade the live index to schema version 3

- **From:** plan 3 (`docs/plans/3-opencode-sessions.md`), cycle 1
- **Status:** verified 2026-12-27
- **Evidence:**
  - The index is at version 3 and passes its integrity check: 623 files and 67,122 events, up from 601 and 65,163 in `index.db.v2.bak`.
  - Compared row by row with the backup: no events or files missing, no event changed, no title lost.
  - Every file from the backup has the source `claude-code`, and `sessions_list` shows the source.

Starting a server upgrades the index, so do steps 1 to 3 before any new session starts on the new code.

Steps:

1. Quit every Claude Code and OpenCode session.
2. Note the counts of the old index. This only reads it:
   `python3 -c "import sqlite3, pathlib; c = sqlite3.connect(pathlib.Path('~/.local/share/agent-memory/index.db').expanduser().as_uri() + '?mode=ro', uri=True); print(c.execute('select (select count(*) from files), (select count(*) from events)').fetchone(), c.execute('pragma user_version').fetchone())"`
3. Copy the whole `~/.local/share/agent-memory/` directory somewhere safe.
4. Run `uv run agent-memory ingest` in the repo.
5. Run the command from step 2 again.
6. Start a session and run `sessions_list`.

Expected:

- Step 2 prints version 2 and step 5 prints version 3, with counts at least as high.
- `index.db.v2.bak` appears beside the index.
- Step 6 shows a `source` for every session, `claude-code` for the old ones.

To undo: quit all sessions, check out the commit before the merge (0dcfa19), remove `index.db`, `index.db-wal` and `index.db-shm`, then copy `index.db.v2.bak` to `index.db`. Claude Code events indexed since the upgrade come back only if their transcripts still exist.

## Index real OpenCode sessions

- **From:** plan 3 (`docs/plans/3-opencode-sessions.md`), cycles 4 to 25
- **Status:** open
- **So far (2026-12-27):** five real OpenCode sessions are indexed, each with one user message, and no rows were skipped. None has a reply, tool call, subagent or revert, so the steps below are still to do. A server started inside the Claude Code sandbox could not read OpenCode's folder.

The tests use a made-up database built from OpenCode's source (v2.6.7), because its real one also holds credentials. Do this after the upgrade above. If the server runs in a sandbox, allow it to read `~/.local/share/opencode`; otherwise results carry `unreadable_files`.

Steps:

1. Add the server to OpenCode as the README describes.
2. In OpenCode, start a session that runs a tool, runs a shell command and starts a subagent. Ask something with a made-up word in it, such as `zanzibarquux`.
3. Send another message with a second made-up word. From Claude Code, use `sessions_search` for that word, so that it is indexed. Then revert the message in OpenCode and send something else.
4. In OpenCode, ask it to use `sessions_search` for the first word. Then ask it to search again.
5. From Claude Code, use `sessions_search` for both words, and `sessions_list`.

Expected:

- Step 4 finds the message from step 2. The second search does not return the first search or its results. Messages that contain the word themselves, such as your requests to search for it, are found.
- Step 5 finds both words with `source` `opencode`, the reverted one included.
- `sessions_list` shows the session once, with its OpenCode title and the project name of its folder. The subagent is not listed separately, and `sessions_read` flags its events `is_sidechain`.
- No result carries `skipped_lines` that were not there before, or `unreadable_files`.
