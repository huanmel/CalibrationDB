---
id: TASK-9
title: 'Skip # comment lines in calibration CSVs'
status: Done
assignee:
  - '@claude'
created_date: '2026-12-09T17:01:07Z'
updated_date: '2026-12-09T17:02:44Z'
labels:
  - bug
dependencies: []
priority: high
ordinal: 8000
---

## Description

<!-- SECTION:DESCRIPTION:BEGIN -->
Reported from dp193 (TASK-DP193-69): trigCtl_mode_basecmd_gen.csv has a '# GENERATED from dp193_mbse ... - do not edit' line after the header. caldb parses it as a parameter row; the short row gives None for Min/Max and _parse_*_row crashes with AttributeError, so sync of the registered generated file fails. Follow-up of TASK-8.
<!-- SECTION:DESCRIPTION:END -->

## Acceptance Criteria
<!-- AC:BEGIN -->
- [x] #1 Lines whose first cell starts with # are ignored by every CSV reader (sync/diff/status/review, load, diff of two CSVs, to-csv)
- [x] #2 sync --to-csv keeps comment lines of a writable CSV in place
- [x] #3 Short rows (missing cells) no longer crash the parsers
- [x] #4 Tests cover a generated file with a comment line
<!-- AC:END -->

## Final Summary

<!-- SECTION:FINAL_SUMMARY:BEGIN -->
Calibration CSVs may now contain comment lines. This unblocks dp193 TASK-DP193-69, whose generated trigCtl_mode_basecmd_gen.csv has a '# GENERATED ... do not edit' marker on line 2.

- Every CSV reader (_load_csv_params, which sync/diff/status/review and CSV-vs-CSV diff use; compute_db_to_csv_diff; load_from_csv) goes through _csv_dict_reader, which skips lines starting with '#' (leading whitespace allowed), above or below the header.
- The parsers use _cell(), so a short row (missing cells, which DictReader returns as None) no longer crashes with AttributeError. That AttributeError was the actual crash.
- write_back_to_csv (sync --to-csv) keeps every comment line in its place. New rows go after the last original row, before a trailing comment.
- README: new "Comment lines" section under CSV formats.

Tests: tests/test_csv_comments.py adds 5 tests: single-column and multi-column skipping, a short row, the dp193 case end-to-end through the CLI (project file plus read-only generated file with the marker: sync and status), and comment positions kept by write-back. The full suite passes (27).

Limitation: a quoted multi-line cell whose continuation line starts with '#' would be read as a comment. Calibration files do not have such cells.
<!-- SECTION:FINAL_SUMMARY:END -->
