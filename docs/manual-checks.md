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
