---
id: TASK-8
title: >-
  Track more than one calibration CSV in one database (a project file plus
  generated files)
status: To Do
assignee: []
created_date: '2026-12-08T20:50:40Z'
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
- [ ] #1 A database can register several CSV files (e.g. caldb add-file / a list in _caldb_meta); sync reads all of them, each with its own hash and stale warning
- [ ] #2 Every parameter records its source file; a name present in two files is an error reported by sync
- [ ] #3 A file can be marked read-only (generated): sync --to-csv never writes to it, CLI edits of its parameters are refused with the name of the file
- [ ] #4 diff, log, show, tag and show --at work across all files; existing single-file databases keep working without migration steps by the user
- [ ] #5 Tests cover two files, a duplicate name, a read-only file and an old single-file database
<!-- AC:END -->
