---
id: TASK-8
title: >-
  Track more than one calibration CSV in one database (a project file plus
  generated files)
status: Done
assignee:
  - '@claude'
created_date: '2026-12-08T20:50:40Z'
updated_date: '2026-12-09T16:54:45Z'
labels:
  - feature
dependencies: []
priority: medium
ordinal: 7000
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
User request 2026-12-09 (dp193 test rig, dp193_mbse decision D89): the rig keeps its tunable values in one project CSV (ekl_dp193_trig_cal.csv), but some calibrations are generated into their own CSV from another master (the base command vectors of the mode state table, trigCtl_mode_basecmd_gen.csv) and must not be copied into the project file. Their changes should still show in the same per-parameter history, tags and diffs. Today a database follows one CSV (_caldb_meta csv_path, csv_hash).
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 A database can register several CSV files (e.g. caldb add-file / a list in _caldb_meta); sync reads all of them, each with its own hash and stale warning
- [x] #2 Every parameter records its source file; a name present in two files is an error reported by sync
- [x] #3 A file can be marked read-only (generated): sync --to-csv never writes to it, CLI edits of its parameters are refused with the name of the file
- [x] #4 diff, log, show, tag and show --at work across all files; existing single-file databases keep working without migration steps by the user
- [x] #5 Tests cover two files, a duplicate name, a read-only file and an old single-file database
<!-- AC:END -->

## Implementation Plan

<!-- SECTION:PLAN:BEGIN -->
Design (no auto-migration needed: a DB with no registered files behaves exactly as today):
1. Storage: new table _caldb_files (Path relative to the DB folder, ReadOnly flag, Ord, CsvHash, SyncTime); new column calibration.CsvFile = owning file (relative path). CalibrationParameter gets a `file` field; CsvFile is compared/recorded like the other metadata fields (a parameter moving between files is a 'meta' change). _parameters_as_of_time also returns CsvFile.
2. Multi-file mode = at least one registered file. compute_diff / sync_from_csv with csv_file=None read all registered files, tag each parameter with its file and raise DuplicateParameterError listing every name found in more than one file (sync applies nothing). Hash + sync time stored per file; get_file_statuses() reports each file.
3. CLI: new `caldb file add PATH [--read-only]`, `caldb file list`, `caldb file remove PATH`. Registering the first file on an existing single-file DB first registers its current CSV (from _caldb_meta csv_path / paired name), carries over its hash and assigns existing parameters to it.
4. Read-only files: update/rename/delete/restore raise ReadOnlyParameterError naming the file (CLI prints it, exit 1); sync --to-csv only writes writable files (each file gets the DB rows it owns; CLI-added rows go to the first writable file = project file); read-only files are still read by CSV->DB sync.
5. sync/status/diff/review/_warn_if_unsynced: in multi-file mode use all registered files; -f only selects the DB and must be a registered file. status/warnings name each stale file. show table gets a File column when parameters come from more than one file.
6. Tests (tests/test_multi_file.py): two files, duplicate name, read-only file (refused edits + to-csv skips it), old single-file DB keeps working and upgrades when a second file is registered; a few CliRunner checks.
7. README + CLAUDE.md: document the file commands and data model.
<!-- SECTION:PLAN:END -->

## Implementation Notes

<!-- SECTION:NOTES:BEGIN -->
Implemented as planned. CLI shape chosen: `caldb file add PATH [--read-only|--writable]`, `caldb file list`, `caldb file remove PATH` (a Typer sub-app; `add` is already the parameter command). Registry is a new table _caldb_files rather than a list in _caldb_meta, so each file has its own hash/sync time; paths are stored relative to the DB folder so the DB stays portable in git.
Verification: pytest 22 passed (17 new in tests/test_multi_file.py: two files + per-file hashes/stale warning, file move = meta change, duplicate name error (util + CLI), read-only edits refused (update/delete/rename/restore, CLI exit 1 with file name), sync --to-csv leaves the read-only file byte-identical and writes CLI adds to the project file, tag/show --at/diff --from/log/diff across files, single-file DB unchanged, pre-CsvFile schema DB upgraded in place, second-file registration adopts an existing single-file DB with its sync hash). Manual walkthrough via the real `caldb` entry point on example_cal.csv + a generated file confirmed the printed errors.
<!-- SECTION:NOTES:END -->

## Final Summary

<!-- SECTION:FINAL_SUMMARY:BEGIN -->
A database can now track several calibration CSV files: a project file plus generated, read-only files (dp193 rig: ekl_dp193_trig_cal.csv + trigCtl_mode_basecmd_gen.csv).

- `caldb file add|list|remove` registers files in a new `_caldb_files` table (relative path, read-only flag, per-file hash and sync time). Each parameter records its file in `calibration.CsvFile`.
- `sync`, `status`, `diff` and `review` read all registered files as one set. A name found in two files raises DuplicateParameterError, and nothing is applied. `status` and the stale-CSV warnings name each changed file. `--file` then only selects the DB and must be a registered file.
- Read-only files are synced into the DB but never written by `sync --to-csv`. `update`/`rename`/`delete`/`restore` of their parameters raise ReadOnlyParameterError naming the file (the CLI prints it and exits 1). CLI-added parameters go to the project file.
- History, tags, `show --at`, `diff --from` and `log` work across files because the DB is shared. `show` adds a File column when rows come from more than one file.
- Old databases need no migration: with no registered files everything behaves as before. Registering a second file first registers the DB's existing CSV as the project file and keeps its sync hash.
- README (new `file` section, auto-detection note) and CLAUDE.md updated. Tests: tests/test_multi_file.py (17 tests); the full suite passes (22).

Follow-ups (not done):
1. The pre-commit hook only syncs a staged CSV that has a same-named .db, so committing only a regenerated file does not trigger a sync.
2. Re-adding a parameter that was soft-deleted earlier still fails with "Skipped (conflict)". This bug was already there before this change.
<!-- SECTION:FINAL_SUMMARY:END -->
