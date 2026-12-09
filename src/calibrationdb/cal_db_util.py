import os
import sqlite3
import hashlib
import json
import csv
import fnmatch
from datetime import datetime
from collections import namedtuple

# file: the registered CSV the parameter comes from (path relative to the DB's
# folder, see CalibrationDatabase.register_file); None for single-file databases.
CalibrationParameter = namedtuple('CalibrationParameter', [
    'name', 'value', 'comment', 'datatype', 'unit', 'size',
    'min_val', 'max_val', 'description', 'aliases', 'mod_comment',
    'who', 'users', 'source', 'file'
], defaults=(None,) * 15)


class CalDbError(Exception):
    """A user-facing error (the CLI prints the message and exits with 1)."""


class DuplicateParameterError(CalDbError):
    """The same parameter name appears in more than one registered CSV file."""

    def __init__(self, duplicates):
        self.duplicates = duplicates   # {name: [file, file, ...]}
        lines = [f"  {n}: {', '.join(files)}" for n, files in sorted(duplicates.items())]
        super().__init__(
            f"{len(duplicates)} parameter name(s) found in more than one file "
            f"(nothing was synced):\n" + '\n'.join(lines)
        )


class ReadOnlyParameterError(CalDbError):
    """A CLI edit of a parameter that belongs to a read-only (generated) CSV file."""

    def __init__(self, name, file):
        self.name = name
        self.file = file
        super().__init__(
            f"'{name}' belongs to the read-only file '{file}' -- "
            f"change it in that file's source and run 'caldb sync'."
        )


def _file_differs(new_file, old_file):
    """True if a parameter moved between two registered files.

    None on either side means 'no file recorded' (single-file database, or a
    parameter not yet assigned) -- that is not a change.
    """
    return new_file is not None and old_file is not None and new_file != old_file

def _is_comment(line):
    """A CSV line starting with '#' is a comment (e.g. a 'GENERATED - do not edit'
    marker in a generated file), not a parameter row."""
    return line.lstrip().startswith('#')


def _csv_dict_reader(f, delimiter=','):
    """csv.DictReader over f that skips '#' comment lines (before or after the header)."""
    return csv.DictReader((line for line in f if not _is_comment(line)), delimiter=delimiter)


def _cell(row, key):
    """Stripped cell text; '' when the column is missing or the row is short
    (DictReader fills missing cells with None)."""
    return (row.get(key) or '').strip()


def _value_cols(fieldnames):
    """Value_1..Value_N columns of a multi-column CSV, in N order (N = longest vector)."""
    return sorted((c for c in fieldnames if c and c.startswith('Value_') and c[6:].isdigit()),
                  key=lambda c: int(c[6:]))


def _split_to_value_cols(row, value_cols, canonical, name):
    """Write a canonical space-separated value into the row's Value_N cells."""
    parts = canonical.split()
    if len(parts) > len(value_cols):
        raise ValueError(f"{name}: {len(parts)} values but the CSV has only "
                         f"Value_1..Value_{len(value_cols)}")
    for col in value_cols:
        row[col] = ''
    for col, part in zip(value_cols, parts):
        row[col] = part


def _canonicalise_value(v):
    """Normalise array value to a canonical space-separated form.

    Handles both bracket notation ([0, 1, 2] or [0 1 2]) and plain
    space/comma-separated strings so that both CSV formats compare equal.
    """
    if v is None:
        return ''
    s = str(v).strip().strip('[]')   # remove surrounding brackets
    s = s.replace(',', ' ')          # commas → spaces
    return ' '.join(s.split())       # collapse whitespace


def _normalise_value(v):
    """Alias used for comparisons — same as _canonicalise_value."""
    return _canonicalise_value(v)


_INT_TYPES = {
    'boolean', 'bool',
    'uint8', 'uint16', 'uint32', 'uint64',
    'int8',  'int16',  'int32',  'int64',
}
_NUMERIC_TYPES = _INT_TYPES | {'single', 'double', 'float', 'float32', 'float64'}

# Hard limits imposed by the data type itself (independent of Min/Max fields)
_TYPE_RANGES = {
    'boolean': (0, 1),    'bool':   (0, 1),
    'uint8':   (0, 255),  'uint16': (0, 65535),
    'uint32':  (0, 4294967295),
    'uint64':  (0, 18446744073709551615),
    'int8':    (-128, 127),         'int16': (-32768, 32767),
    'int32':   (-2147483648, 2147483647),
    'int64':   (-9223372036854775808, 9223372036854775807),
}


def _validate_value(value, min_val=None, max_val=None, datatype=None, size=None):
    """Check value against constraints. Returns list of warning strings."""
    issues = []
    if not value:
        return issues
    elements = _canonicalise_value(value).split()

    if size:
        try:
            if len(elements) != int(size):
                issues.append(f"size: expected {int(size)} element(s), got {len(elements)}")
        except (ValueError, TypeError):
            pass

    dt = (datatype or '').lower().strip()
    is_int     = dt in _INT_TYPES
    is_numeric = dt in _NUMERIC_TYPES
    type_range = _TYPE_RANGES.get(dt)      # (hard_min, hard_max) or None
    is_bool    = dt in ('boolean', 'bool')

    for elem in elements:
        try:
            num = float(elem)
        except (ValueError, TypeError):
            if is_numeric:
                issues.append(f"non-numeric value '{elem}' for type {datatype}")
            continue

        # Fractional value in an integer type
        if is_int and num != int(num):
            issues.append(f"non-integer {num} for type {datatype}")
            continue  # skip range checks — value is already malformed

        # Boolean: only 0 or 1 allowed
        if is_bool and int(num) not in (0, 1):
            issues.append(f"{int(num)} is not a valid boolean (must be 0 or 1)")

        # Type-inherent hard limits (e.g. uint8 must be 0-255)
        elif type_range is not None:
            tmin, tmax = type_range
            if num < tmin:
                issues.append(f"{elem} below {datatype} minimum ({tmin})")
            elif num > tmax:
                issues.append(f"{elem} exceeds {datatype} maximum ({tmax})")

        # Explicit parameter Min/Max (may be narrower than the type range)
        if min_val is not None and num < float(min_val):
            issues.append(f"{elem} < Min ({min_val})")
        if max_val is not None and num > float(max_val):
            issues.append(f"{elem} > Max ({max_val})")

    return issues


_META_FIELDS = [
    ('DataType', 'datatype'), ('Unit', 'unit'), ('Size', 'size'),
    ('Min', 'min_val'), ('Max', 'max_val'), ('Description', 'description'),
    ('Who', 'who'), ('Source', 'source'),
]


def _format_meta_diff(new_obj, old_obj):
    """Return a human-readable summary of which metadata fields changed.

    new_obj / old_obj: CalibrationParameter or DB row dict (either shape,
    normalized internally) -- new_obj is the incoming/latest side.
    """
    b = _normalize_record(new_obj)
    a = _normalize_record(old_obj)
    def _s(v): return '' if v is None else str(v)
    parts = [
        f"{lbl}: {_s(a[key])} -> {_s(b[key])}"
        for lbl, key in _META_FIELDS if _s(a[key]) != _s(b[key])
    ]
    if _file_differs(b['file'], a['file']):
        parts.append(f"File: {a['file']} -> {b['file']}")
    return ' | '.join(parts)


def _parse_multicol_row(row):
    """Parse a row from the multi-column CSV format (Value_1 .. Value_N)."""
    parts = [(row.get(c) or '').strip() for c in _value_cols(row)]
    value = ' '.join(p for p in parts if p) or None
    min_val = float(row['Min']) if _cell(row, 'Min') else None
    max_val = float(row['Max']) if _cell(row, 'Max') else None
    param = CalibrationParameter(
        name=_cell(row, 'Name') or None,
        value=value,
        comment=_cell(row, 'COMMENT') or None,
        datatype=_cell(row, 'DataType') or None,
        unit=_cell(row, 'Unit') or None,
        size=_cell(row, 'Size') or None,
        min_val=min_val,
        max_val=max_val,
        description=_cell(row, 'Description') or None,
        aliases=None,
        mod_comment=None,
        who=_cell(row, 'Who') or None,
        users=_cell(row, 'Users') or None,
        source=_cell(row, 'Source') or None,
    )
    return param


def _parse_standard_row(row):
    """Parse a row from the original single-Value-column CSV format."""
    min_val = float(row['Min']) if _cell(row, 'Min') else None
    max_val = float(row['Max']) if _cell(row, 'Max') else None
    raw_value = _cell(row, 'Value')
    return CalibrationParameter(
        name=_cell(row, 'Name') or None,
        value=_canonicalise_value(raw_value) or None,
        comment=_cell(row, 'COMMENT') or None,
        datatype=_cell(row, 'DataType') or None,
        unit=_cell(row, 'Unit') or None,
        size=_cell(row, 'Size') or None,
        min_val=min_val,
        max_val=max_val,
        description=_cell(row, 'Description') or None,
        aliases=_cell(row, 'ALIASES') or None,
        mod_comment=_cell(row, 'ModificationComment') or None,
        who=None,
        users=None,
        source=None,
    )


def _load_csv_params(csv_file):
    """Parse a calibration CSV (either format) into {name: CalibrationParameter}."""
    params = {}
    with open(csv_file, 'r', encoding='utf-8-sig') as f:
        reader = _csv_dict_reader(f)
        fieldnames = reader.fieldnames or []
        multicol_format = 'Value_1' in fieldnames
        for row in reader:
            parse = _parse_multicol_row if multicol_format else _parse_standard_row
            p = parse(row)
            if p.name:
                params[p.name] = p
    return params


def _normalize_record(obj):
    """Return a uniform dict view of a CalibrationParameter or a DB row dict."""
    if isinstance(obj, CalibrationParameter):
        return {
            'value': obj.value, 'comment': obj.comment, 'datatype': obj.datatype,
            'unit': obj.unit, 'size': obj.size, 'min_val': obj.min_val, 'max_val': obj.max_val,
            'description': obj.description, 'who': obj.who, 'users': obj.users,
            'source': obj.source, 'file': obj.file,
        }
    return {
        'value': obj.get('Value'), 'comment': obj.get('COMMENT'), 'datatype': obj.get('DataType'),
        'unit': obj.get('Unit'), 'size': obj.get('Size'),
        'min_val': obj.get('Min'), 'max_val': obj.get('Max'),
        'description': obj.get('Description'), 'who': obj.get('Who'),
        'users': obj.get('Users'), 'source': obj.get('Source'),
        'file': obj.get('CsvFile'),
    }


class CalibrationDatabase:
    def __init__(self, db_file='data/calibration.db', test_mode=False):
        self.db_file = db_file
        self.conn = sqlite3.connect(db_file)
        self.create_table()
        self.test_mode = test_mode
        if test_mode:
            self.conn.isolation_level = None

    def create_table(self):
        cur = self.conn.cursor()
        cur.execute('''
            CREATE TABLE IF NOT EXISTS calibration (
                MID TEXT PRIMARY KEY,
                UID TEXT UNIQUE,
                Name TEXT,
                Value TEXT,
                COMMENT TEXT,
                DataType TEXT,
                Unit TEXT,
                Size TEXT,
                Min REAL,
                Max REAL,
                Description TEXT,
                ALIASES TEXT,
                ModifiedDateTime TEXT,
                ModificationComment TEXT,
                PreviousValues TEXT
            )
        ''')
        # Add columns that may not exist in older databases
        for col_def in [
            'Deleted INTEGER DEFAULT 0',
            'Who TEXT',
            'Users TEXT',
            'Source TEXT',
            'CsvFile TEXT',   # registered file the parameter comes from (multi-file DBs)
        ]:
            try:
                cur.execute(f'ALTER TABLE calibration ADD COLUMN {col_def}')
            except sqlite3.OperationalError:
                pass  # column already exists

        cur.execute('''
            CREATE TABLE IF NOT EXISTS calibration_history (
                id             INTEGER PRIMARY KEY AUTOINCREMENT,
                Name           TEXT,
                ChangeType     TEXT,
                OldValue       TEXT,
                NewValue       TEXT,
                OldComment     TEXT,
                NewComment     TEXT,
                ChangeDateTime TEXT,
                SyncComment    TEXT
            )
        ''')
        cur.execute('''
            CREATE TABLE IF NOT EXISTS _caldb_meta (
                key   TEXT PRIMARY KEY,
                value TEXT
            )
        ''')
        cur.execute('''
            CREATE TABLE IF NOT EXISTS _caldb_tags (
                name          TEXT PRIMARY KEY,
                ChangeDateTime TEXT,
                comment        TEXT
            )
        ''')
        # CSV files of a multi-file database (empty = classic single-file DB,
        # whose one CSV is tracked by csv_hash/csv_path in _caldb_meta).
        # Path is relative to the DB's folder, '/'-separated.
        cur.execute('''
            CREATE TABLE IF NOT EXISTS _caldb_files (
                Path     TEXT PRIMARY KEY,
                ReadOnly INTEGER DEFAULT 0,
                Ord      INTEGER,
                CsvHash  TEXT,
                SyncTime TEXT
            )
        ''')
        self.conn.commit()

    # ------------------------------------------------------------------
    # Registered CSV files (multi-file databases)
    # ------------------------------------------------------------------

    @property
    def db_dir(self):
        return os.path.dirname(os.path.abspath(self.db_file))

    def _rel_path(self, path):
        """Path as stored in _caldb_files: relative to the DB's folder, '/'-separated
        (absolute when it is on another drive)."""
        abs_path = os.path.abspath(path)
        try:
            rel = os.path.relpath(abs_path, self.db_dir)
        except ValueError:   # different drive on Windows
            rel = abs_path
        return rel.replace(os.sep, '/')

    def _abs_path(self, rel):
        return os.path.normpath(os.path.join(self.db_dir, rel))

    def list_files(self):
        """Registered CSV files in registration order (empty for a single-file DB).

        Returns [{'path', 'abs_path', 'read_only', 'hash', 'sync_time'}, ...].
        """
        cur = self.conn.cursor()
        cur.execute('SELECT Path, ReadOnly, CsvHash, SyncTime FROM _caldb_files ORDER BY Ord, Path')
        return [
            {'path': p, 'abs_path': self._abs_path(p), 'read_only': bool(ro),
             'hash': h, 'sync_time': t}
            for p, ro, h, t in cur.fetchall()
        ]

    def is_multi_file(self):
        return bool(self.list_files())

    def find_file(self, path):
        """The registered file entry for path (any spelling of it), or None."""
        target = os.path.normcase(os.path.abspath(path))
        for f in self.list_files():
            if os.path.normcase(f['abs_path']) == target:
                return f
        return None

    def primary_file(self):
        """The project file: first registered file that is not read-only, or None.
        CLI-added parameters (and parameters without a file) belong to it."""
        return next((f for f in self.list_files() if not f['read_only']), None)

    def _legacy_csv(self):
        """The CSV a single-file database was synced with, if it can be found."""
        candidates = [os.path.splitext(self.db_file)[0] + '.csv']
        cur = self.conn.cursor()
        cur.execute("SELECT value FROM _caldb_meta WHERE key = 'csv_path'")
        row = cur.fetchone()
        if row and row[0]:
            candidates += [row[0], os.path.join(self.db_dir, row[0])]
        return next((c for c in candidates if os.path.isfile(c)), None)

    def register_file(self, path, read_only=False):
        """Register a CSV file with this database (or change its read-only flag).

        Registering the first file of a database that was used single-file
        (it has parameters, or a recorded sync) first registers that
        database's own CSV, carries over its sync hash, and assigns all
        existing parameters to it -- so old databases need no manual migration.

        Returns (entry, legacy_entry) -- legacy_entry is the auto-registered
        old CSV, or None.
        """
        if not os.path.isfile(path):
            raise CalDbError(f"File not found: {path}")
        cur = self.conn.cursor()
        existing = self.find_file(path)
        if existing:
            cur.execute('UPDATE _caldb_files SET ReadOnly = ? WHERE Path = ?',
                        (int(read_only), existing['path']))
            self.conn.commit()
            return self.find_file(path), None

        legacy_entry = None
        if not self.list_files():
            cur.execute('SELECT COUNT(*) FROM calibration')
            has_params = cur.fetchone()[0] > 0
            cur.execute("SELECT key, value FROM _caldb_meta WHERE key IN ('csv_hash', 'csv_sync_time')")
            meta = dict(cur.fetchall())
            legacy = self._legacy_csv() if (has_params or meta) else None
            if legacy:
                legacy_rel = self._rel_path(legacy)
                is_same = legacy_rel == self._rel_path(path)
                cur.execute(
                    'INSERT INTO _caldb_files (Path, ReadOnly, Ord, CsvHash, SyncTime) '
                    'VALUES (?, ?, 0, ?, ?)',
                    (legacy_rel, int(read_only) if is_same else 0,
                     meta.get('csv_hash'), meta.get('csv_sync_time')),
                )
                cur.execute('UPDATE calibration SET CsvFile = ? WHERE CsvFile IS NULL',
                            (legacy_rel,))
                self.conn.commit()
                if is_same:
                    return self.find_file(path), None
                legacy_entry = self.find_file(legacy)

        cur.execute('SELECT COALESCE(MAX(Ord), -1) + 1 FROM _caldb_files')
        ord_ = cur.fetchone()[0]
        cur.execute('INSERT INTO _caldb_files (Path, ReadOnly, Ord) VALUES (?, ?, ?)',
                    (self._rel_path(path), int(read_only), ord_))
        self.conn.commit()
        return self.find_file(path), legacy_entry

    def unregister_file(self, path):
        """Remove a file from the registry. Its parameters stay in the DB (the
        next sync reports them as deleted, unless another file has them).
        Returns the removed entry, or None if path was not registered."""
        entry = self.find_file(path)
        if entry:
            self.conn.execute('DELETE FROM _caldb_files WHERE Path = ?', (entry['path'],))
            self.conn.commit()
        return entry

    def file_param_counts(self):
        """{file path: number of active parameters} (None key = no file recorded)."""
        cur = self.conn.cursor()
        cur.execute('SELECT CsvFile, COUNT(*) FROM calibration '
                    'WHERE Deleted = 0 OR Deleted IS NULL GROUP BY CsvFile')
        return dict(cur.fetchall())

    def load_registered_params(self):
        """Read every registered CSV into one {name: CalibrationParameter} (each
        tagged with its file). Raises DuplicateParameterError if a name is in more
        than one file, CalDbError if a registered file is missing."""
        params, owner, dups = {}, {}, {}
        for f in self.list_files():
            if not os.path.isfile(f['abs_path']):
                raise CalDbError(f"Registered file not found: {f['path']} ({f['abs_path']})")
            for name, p in _load_csv_params(f['abs_path']).items():
                if name in params:
                    dups.setdefault(name, [owner[name]]).append(f['path'])
                    continue
                params[name] = p._replace(file=f['path'])
                owner[name] = f['path']
        if dups:
            raise DuplicateParameterError(dups)
        return params

    def get_file_statuses(self):
        """Per registered file: in_sync True (unchanged since last sync), False
        (changed), or None (never synced, or file missing).

        Returns [{'path', 'abs_path', 'read_only', 'in_sync', 'exists', 'sync_time'}, ...].
        """
        out = []
        for f in self.list_files():
            exists = os.path.isfile(f['abs_path'])
            in_sync = None
            if exists and f['hash']:
                in_sync = self._csv_hash(f['abs_path']) == f['hash']
            out.append({**f, 'in_sync': in_sync, 'exists': exists})
        return out

    def store_file_hashes(self, paths=None):
        """Record the current hash of registered files (all when paths is None) as
        their synced state, and clear the 'DB changed via CLI' marker."""
        cur = self.conn.cursor()
        now = datetime.now().isoformat()
        for f in self.list_files():
            if paths is not None and f['path'] not in paths:
                continue
            cur.execute('UPDATE _caldb_files SET CsvHash = ?, SyncTime = ? WHERE Path = ?',
                        (self._csv_hash(f['abs_path']), now, f['path']))
        cur.execute("DELETE FROM _caldb_meta WHERE key = 'db_changed'")
        self.conn.commit()

    def _check_writable(self, cur, name):
        """Raise ReadOnlyParameterError if the parameter belongs to a read-only file."""
        cur.execute('''
            SELECT f.Path FROM calibration c JOIN _caldb_files f ON f.Path = c.CsvFile
            WHERE c.Name = ? AND f.ReadOnly = 1
        ''', (name,))
        row = cur.fetchone()
        if row:
            raise ReadOnlyParameterError(name, row[0])

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _set_db_changed(self, cur):
        """Record that the DB was modified via CLI since last sync."""
        cur.execute(
            "INSERT OR REPLACE INTO _caldb_meta (key, value) VALUES ('db_changed', ?)",
            (datetime.now().isoformat(),),
        )

    def _insert_history(self, cur, name, change_type,
                        old_value=None, new_value=None,
                        old_comment=None, new_comment=None,
                        sync_comment=None):
        cur.execute('''
            INSERT INTO calibration_history
                (Name, ChangeType, OldValue, NewValue, OldComment, NewComment, ChangeDateTime, SyncComment)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (name, change_type, old_value, new_value,
              old_comment, new_comment,
              datetime.now().isoformat(), sync_comment))

    # ------------------------------------------------------------------
    # Restore
    # ------------------------------------------------------------------

    def restore_parameter(self, name, to_value, to_comment=None, restore_comment=''):
        """Set a parameter's value to to_value and record a 'restore' history entry.

        to_comment  - the comment to store on the parameter row; if None the
                      existing comment is kept unchanged.
        Returns True if the value was changed, False if it was already equal.
        """
        cur = self.conn.cursor()
        cur.execute(
            'SELECT Value, COMMENT FROM calibration'
            ' WHERE Name = ? AND (Deleted = 0 OR Deleted IS NULL)',
            (name,),
        )
        row = cur.fetchone()
        if not row:
            print(f"  '{name}': not found or deleted.")
            return False
        self._check_writable(cur, name)
        old_value, old_comment = row
        if _normalise_value(old_value) == _normalise_value(to_value):
            return False
        new_comment = to_comment if to_comment is not None else old_comment
        self._insert_history(cur, name, 'restore',
                             old_value=old_value, new_value=to_value,
                             old_comment=old_comment, new_comment=new_comment,
                             sync_comment=restore_comment)
        cur.execute('''
            UPDATE calibration
            SET Value = ?, COMMENT = ?, ModifiedDateTime = ?, ModificationComment = ?
            WHERE Name = ?
        ''', (to_value, new_comment, datetime.now().isoformat(), restore_comment, name))
        self._set_db_changed(cur)
        self.conn.commit()
        return True

    def restore_to_previous(self, name, restore_comment=''):
        """Restore a parameter to the value it had before its last change.

        Returns True if restored, False if no previous value exists.
        """
        cur = self.conn.cursor()
        cur.execute('''
            SELECT OldValue, OldComment FROM calibration_history
            WHERE Name = ? AND OldValue IS NOT NULL
            ORDER BY id DESC LIMIT 1
        ''', (name,))
        row = cur.fetchone()
        if not row:
            print(f"  '{name}': no previous value found.")
            return False
        return self.restore_parameter(name, row[0], row[1], restore_comment)

    def compute_restore_diff(self, tag_name, pattern=None):
        """Return parameters that differ between current DB state and a tag.

        Returns (tag_time_str, diff_list) or (None, None) if the tag doesn't exist.
        diff_list entries: {'name', 'current', 'target', 'target_comment'}
        Parameters deleted since the tag are skipped.
        """
        tag_time, tag_rows = self.get_parameters_at_tag(tag_name, pattern=pattern)
        if tag_time is None or tag_rows is None:
            return None, None
        current = {r['Name']: r for r in self.get_parameters(pattern)}
        diff = []
        for row in tag_rows:
            name = row['Name']
            if name not in current:
                continue  # deleted since the tag; skip
            if _normalise_value(current[name]['Value']) != _normalise_value(row['Value']):
                diff.append({
                    'name': name,
                    'current': current[name]['Value'],
                    'target': row['Value'],
                    'target_comment': row.get('COMMENT'),
                })
        return tag_time, diff

    def validate_parameters(self, pattern=None):
        """Validate active parameters against their Min/Max/DataType/Size constraints.

        Returns list of {name, value, warnings} for parameters with violations.
        """
        results = []
        for r in self.get_parameters(pattern):
            issues = _validate_value(
                r['Value'],
                min_val=r.get('Min'),
                max_val=r.get('Max'),
                datatype=r.get('DataType'),
                size=r.get('Size'),
            )
            if issues:
                results.append({'name': r['Name'], 'value': r['Value'], 'warnings': issues})
        return results

    def get_parameters(self, pattern=None):
        """Return a list of active parameter row dicts.

        pattern  None  -> all parameters
                 str   -> exact name match, or glob-style wildcard (* -> SQL %)
        """
        cur = self.conn.cursor()
        base = '''
            SELECT MID, UID, Name, Value, COMMENT, DataType, Unit, Size,
                   Min, Max, Description, ALIASES, ModifiedDateTime,
                   ModificationComment, Who, Users, Source, CsvFile
            FROM calibration
            WHERE (Deleted = 0 OR Deleted IS NULL)
        '''
        if pattern is None:
            cur.execute(base + ' ORDER BY Name')
        elif '*' in pattern or '?' in pattern:
            sql_pattern = pattern.replace('*', '%').replace('?', '_')
            cur.execute(base + ' AND Name LIKE ? ORDER BY Name', (sql_pattern,))
        else:
            cur.execute(base + ' AND Name = ?', (pattern,))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def search_parameters(self, name=None, description=None,
                          datatype=None, unit=None, source=None):
        """Search active parameters across multiple fields (all filters are AND-ed).
        Omit all filters to return every active parameter (sorted by Name).

        name is exact-match unless it contains a glob wildcard (* or ?), matching
        get_parameters()'s semantics. The other fields are substring matches unless
        they contain a wildcard, since fuzzy matching is what you want when you
        don't know the exact Description/DataType/Unit/Source text.
        """
        cur = self.conn.cursor()
        clauses = ['(Deleted = 0 OR Deleted IS NULL)']
        args = []

        def _add_contains(col, val):
            if val is None:
                return
            if '*' in val or '?' in val:
                pat = val.replace('*', '%').replace('?', '_')
            else:
                pat = f'%{val}%'
            clauses.append(f'{col} LIKE ?')
            args.append(pat)

        if name is not None:
            if '*' in name or '?' in name:
                clauses.append('Name LIKE ?')
                args.append(name.replace('*', '%').replace('?', '_'))
            else:
                clauses.append('Name = ?')
                args.append(name)

        _add_contains('Description', description)
        _add_contains('DataType',    datatype)
        _add_contains('Unit',        unit)
        _add_contains('Source',      source)

        sql = '''
            SELECT MID, UID, Name, Value, COMMENT, DataType, Unit, Size,
                   Min, Max, Description, ALIASES, ModifiedDateTime,
                   ModificationComment, Who, Users, Source, CsvFile
            FROM calibration
            WHERE ''' + ' AND '.join(clauses) + ' ORDER BY Name'
        cur.execute(sql, args)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def _get_all_active(self):
        """Return {name: row_dict} for all non-deleted parameters."""
        cur = self.conn.cursor()
        cur.execute('''
            SELECT MID, UID, Name, Value, COMMENT, DataType, Unit, Size,
                   Min, Max, Description, ALIASES, ModifiedDateTime,
                   ModificationComment, PreviousValues, Who, Users, Source, CsvFile
            FROM calibration WHERE Deleted = 0 OR Deleted IS NULL
        ''')
        cols = [d[0] for d in cur.description]
        return {row[2]: dict(zip(cols, row)) for row in cur.fetchall()}

    # ------------------------------------------------------------------
    # CRUD operations
    # ------------------------------------------------------------------

    def add_parameter(self, prefix, param):
        if not param.name:
            print("Error: Parameter name is required.")
            return False
        if param.file is None and self.is_multi_file():
            # CLI-added parameters go to the project file (first writable one)
            primary = self.primary_file()
            if primary is None:
                raise CalDbError("All registered files are read-only -- nowhere to add "
                                 f"'{param.name}'. Register a writable file with 'caldb file add'.")
            param = param._replace(file=primary['path'])
        uid = prefix + param.name
        mid = hashlib.md5(uid.encode()).hexdigest()
        cur = self.conn.cursor()

        cur.execute('''
            SELECT * FROM calibration
            WHERE Name = ? OR ALIASES LIKE ? OR ALIASES LIKE ? OR ALIASES LIKE ?
        ''', (param.name, param.name, f'%;{param.name}', f'{param.name};%'))
        if cur.fetchone():
            print(f"Warning: Parameter '{param.name}' already exists. Use update to modify.")
            return False

        for w in _validate_value(param.value, param.min_val, param.max_val,
                                  param.datatype, param.size):
            print(f"Warning: {param.name}: {w}")

        try:
            cur.execute('''
                INSERT INTO calibration
                    (MID, UID, Name, Value, COMMENT, DataType, Unit, Size,
                     Min, Max, Description, ALIASES, ModifiedDateTime,
                     ModificationComment, PreviousValues, Deleted, Who, Users, Source, CsvFile)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
            ''', (mid, uid, param.name, param.value, param.comment,
                  param.datatype, param.unit, param.size,
                  param.min_val, param.max_val, param.description,
                  param.aliases, datetime.now().isoformat(),
                  param.mod_comment, '',
                  param.who, param.users, param.source, param.file))
            self._insert_history(cur, param.name, 'add',
                                 new_value=param.value, new_comment=param.comment,
                                 sync_comment=param.mod_comment)
            self._set_db_changed(cur)
            if self.test_mode:
                self.conn.rollback()
            else:
                self.conn.commit()
            print(f"Added: {param.name}")
            return True
        except sqlite3.IntegrityError:
            print(f"Parameter with MID {mid} or UID {uid} already exists.")
            return False

    def update_parameter(self, param):
        if not param.name:
            print("Error: Parameter name is required.")
            return False
        cur = self.conn.cursor()
        cur.execute('SELECT * FROM calibration WHERE Name = ?', (param.name,))
        existing = cur.fetchone()
        if not existing:
            print(f"Parameter '{param.name}' not found. Use add to create.")
            return False
        cols = [d[0] for d in cur.description]
        self._check_writable(cur, param.name)

        row = dict(zip(cols, existing))
        old_value = row['Value']
        old_prev = row['PreviousValues'] or ''

        mod_comment = param.mod_comment or ''
        if param.value is not None and _normalise_value(old_value) != _normalise_value(param.value):
            change_str = f"Value: {old_value} -> {param.value}"
            mod_comment = f"{mod_comment} | {change_str}" if mod_comment else change_str

        prev_values = f"{old_prev};{old_value}" if old_prev else old_value or ''
        value = param.value if param.value is not None else old_value

        if param.value is not None:
            for w in _validate_value(value, row.get('Min'), row.get('Max'),
                                     row.get('DataType'), row.get('Size')):
                print(f"Warning: {param.name}: {w}")

        cur.execute('''
            UPDATE calibration
            SET Value = ?, ModifiedDateTime = ?, ModificationComment = ?, PreviousValues = ?
            WHERE MID = ?
        ''', (value, datetime.now().isoformat(), mod_comment, prev_values, row['MID']))
        self._insert_history(cur, param.name, 'update',
                             old_value=old_value, new_value=value,
                             sync_comment=param.mod_comment)
        self._set_db_changed(cur)

        if self.test_mode:
            self.conn.rollback()
        else:
            self.conn.commit()
        print(f"Updated: {param.name}")
        return True

    def rename_parameter(self, identifier, new_name, mod_comment=''):
        if not new_name:
            print("Error: New name is required.")
            return False
        cur = self.conn.cursor()
        cur.execute('''
            SELECT * FROM calibration WHERE MID = ? OR UID = ? OR Name = ?
        ''', (identifier, identifier, identifier))
        row = cur.fetchone()
        if row is None:
            print("Parameter not found.")
            return False
        cols = [d[0] for d in cur.description]
        r = dict(zip(cols, row))
        self._check_writable(cur, r['Name'])
        old_name = r['Name']
        aliases = r['ALIASES']
        aliases = f"{aliases};{old_name}" if aliases else old_name
        note = f"Name: {old_name} -> {new_name}"
        mod_comment = f"{mod_comment} | {note}" if mod_comment else note
        cur.execute('''
            UPDATE calibration
            SET Name = ?, ALIASES = ?, ModifiedDateTime = ?, ModificationComment = ?
            WHERE MID = ?
        ''', (new_name, aliases, datetime.now().isoformat(), mod_comment, r['MID']))
        self._set_db_changed(cur)
        if self.test_mode:
            self.conn.rollback()
        else:
            self.conn.commit()
        print(f"Renamed: {old_name} -> {new_name}")
        return True

    def soft_delete(self, name, sync_comment=''):
        cur = self.conn.cursor()
        cur.execute('SELECT Value, COMMENT FROM calibration WHERE Name = ?', (name,))
        row = cur.fetchone()
        if row is None:
            print(f"Parameter '{name}' not found.")
            return False
        self._check_writable(cur, name)
        old_value, old_comment = row
        self._insert_history(cur, name, 'delete',
                             old_value=old_value, old_comment=old_comment,
                             sync_comment=sync_comment)
        cur.execute('''
            UPDATE calibration SET Deleted = 1, ModifiedDateTime = ? WHERE Name = ?
        ''', (datetime.now().isoformat(), name))
        self._set_db_changed(cur)
        if self.test_mode:
            self.conn.rollback()
        else:
            self.conn.commit()
        print(f"Deleted: {name}")
        return True

    # ------------------------------------------------------------------
    # Sync
    # ------------------------------------------------------------------

    def compute_diff(self, csv_file=None):
        """Compute the diff between a CSV and the current DB state.

        csv_file None -> all registered files of a multi-file database, read as
        one set (see load_registered_params; raises DuplicateParameterError).

        Returns a dict:
          csv_params: {name: CalibrationParameter}  (all rows from CSV)
          db_params:  {name: row_dict}               (all active DB rows)
          added:   [CalibrationParameter, ...]
          changed: [{'name', 'old_value', 'new_value',
                     'old_comment', 'new_comment', 'param'}, ...]
          deleted: [{'name', 'old_value', 'old_comment'}, ...]
        """
        if csv_file is None:
            csv_params = self.load_registered_params()
        else:
            csv_params = _load_csv_params(csv_file)
        db_params = self._get_all_active()

        added = [csv_params[n] for n in csv_params if n not in db_params]

        def _meta_differs(p, db_row):
            """True if any metadata field in the CSV differs from the DB."""
            def _f(v): return '' if v is None else str(v)
            def _fn(v): return None if (v is None or v == '') else float(v)
            return (
                _f(p.datatype)    != _f(db_row.get('DataType'))    or
                _f(p.unit)        != _f(db_row.get('Unit'))        or
                _f(p.size)        != _f(db_row.get('Size'))        or
                _fn(p.min_val)    != _fn(db_row.get('Min'))        or
                _fn(p.max_val)    != _fn(db_row.get('Max'))        or
                _f(p.description) != _f(db_row.get('Description')) or
                _f(p.who)         != _f(db_row.get('Who'))         or
                _f(p.users)       != _f(db_row.get('Users'))       or
                _f(p.source)      != _f(db_row.get('Source'))      or
                _file_differs(p.file, db_row.get('CsvFile'))
            )

        changed = []
        meta_only = []
        for name, p in csv_params.items():
            if name in db_params:
                db_row = db_params[name]
                v_changed = _normalise_value(p.value) != _normalise_value(db_row.get('Value'))
                c_changed = (p.comment or '') != (db_row.get('COMMENT') or '')
                if v_changed or c_changed:
                    changed.append({
                        'name': name,
                        'old_value': db_row.get('Value'),
                        'new_value': p.value,
                        'old_comment': db_row.get('COMMENT'),
                        'new_comment': p.comment,
                        'param': p,
                    })
                elif _meta_differs(p, db_row):
                    meta_only.append({'name': name, 'param': p, 'db_row': db_row})

        deleted = [
            {'name': n,
             'old_value': db_params[n].get('Value'),
             'old_comment': db_params[n].get('COMMENT')}
            for n in db_params if n not in csv_params
        ]

        return {
            'csv_params': csv_params,
            'db_params': db_params,
            'added': added,
            'changed': changed,
            'meta_only': meta_only,
            'deleted': deleted,
        }

    @staticmethod
    def compute_snapshot_diff(old_params, new_params):
        """Compute a diff between two arbitrary parameter snapshots.

        old_params / new_params: {name: CalibrationParameter-or-row_dict}, e.g. from
        _load_csv_params, _get_all_active, or get_parameters_at_ref.

        Returns a dict with the same shape as compute_diff's added/changed/
        meta_only/deleted (added/deleted entries are normalized dicts here,
        not the original CalibrationParameter/row_dict).
        """
        def _meta_differs(a, b):
            def _f(v): return '' if v is None else str(v)
            def _fn(v): return None if (v is None or v == '') else float(v)
            return (
                _f(a['datatype'])    != _f(b['datatype'])    or
                _f(a['unit'])        != _f(b['unit'])        or
                _f(a['size'])        != _f(b['size'])        or
                _fn(a['min_val'])    != _fn(b['min_val'])    or
                _fn(a['max_val'])    != _fn(b['max_val'])    or
                _f(a['description']) != _f(b['description']) or
                _f(a['who'])         != _f(b['who'])         or
                _f(a['users'])       != _f(b['users'])       or
                _f(a['source'])      != _f(b['source'])      or
                _file_differs(b['file'], a['file'])
            )

        added = [
            {'name': n, **_normalize_record(new_params[n])}
            for n in new_params if n not in old_params
        ]

        changed = []
        meta_only = []
        for name, new_obj in new_params.items():
            if name in old_params:
                a = _normalize_record(old_params[name])
                b = _normalize_record(new_obj)
                v_changed = _normalise_value(b['value']) != _normalise_value(a['value'])
                c_changed = (b['comment'] or '') != (a['comment'] or '')
                if v_changed or c_changed:
                    changed.append({
                        'name': name,
                        'old_value': a['value'],
                        'new_value': b['value'],
                        'old_comment': a['comment'],
                        'new_comment': b['comment'],
                    })
                elif _meta_differs(a, b):
                    meta_only.append({'name': name, 'detail': _format_meta_diff(new_obj, old_params[name])})

        deleted = [
            {'name': n, **_normalize_record(old_params[n])}
            for n in old_params if n not in new_params
        ]
        for d in deleted:
            d['old_value'] = d.pop('value')
            d['old_comment'] = d.pop('comment')

        return {
            'added': added,
            'changed': changed,
            'meta_only': meta_only,
            'deleted': deleted,
        }

    def apply_changes(self, diff, prefix='CAL-', sync_comment='',
                      per_comments=None, only=None):
        """Apply a diff produced by compute_diff.

        per_comments: {name: str}  per-parameter comment, overrides sync_comment
        only:         set of names to process; None means apply everything
        Returns (added, changed, deleted) name lists of what was actually applied.
        """
        per_comments = per_comments or {}
        db_params  = diff['db_params']
        cur = self.conn.cursor()

        def _comment(name):
            return per_comments.get(name, sync_comment)

        applied_added, applied_changed, applied_deleted, applied_meta = [], [], [], []

        for p in diff['added']:
            if only is not None and p.name not in only:
                continue
            for w in _validate_value(p.value, p.min_val, p.max_val, p.datatype, p.size):
                print(f"Warning: {p.name}: {w}")
            comment = _comment(p.name)
            uid = prefix + p.name
            mid = hashlib.md5(uid.encode()).hexdigest()
            try:
                cur.execute('''
                    INSERT INTO calibration
                        (MID, UID, Name, Value, COMMENT, DataType, Unit, Size,
                         Min, Max, Description, ALIASES, ModifiedDateTime,
                         ModificationComment, PreviousValues, Deleted, Who, Users, Source, CsvFile)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?)
                ''', (mid, uid, p.name, p.value, p.comment,
                      p.datatype, p.unit, p.size,
                      p.min_val, p.max_val, p.description,
                      None, datetime.now().isoformat(), comment, '',
                      p.who, p.users, p.source, p.file))
                self._insert_history(cur, p.name, 'add',
                                     new_value=p.value, new_comment=p.comment,
                                     sync_comment=comment)
                applied_added.append(p.name)
            except sqlite3.IntegrityError:
                print(f"  Skipped (conflict): {p.name}")

        for ch in diff['changed']:
            name = ch['name']
            if only is not None and name not in only:
                continue
            p = ch['param']
            for w in _validate_value(p.value, p.min_val, p.max_val, p.datatype, p.size):
                print(f"Warning: {name}: {w}")
            comment = _comment(name)
            db_row = db_params[name]
            old_value = ch['old_value']
            old_prev = db_row.get('PreviousValues') or ''
            prev_values = f"{old_prev};{old_value}" if old_prev else (old_value or '')
            self._insert_history(cur, name, 'update',
                                 old_value=old_value, new_value=p.value,
                                 old_comment=ch['old_comment'], new_comment=p.comment,
                                 sync_comment=comment)
            cur.execute('''
                UPDATE calibration
                SET Value = ?, COMMENT = ?, DataType = ?, Unit = ?, Size = ?,
                    Min = ?, Max = ?, Description = ?,
                    ModifiedDateTime = ?, ModificationComment = ?, PreviousValues = ?,
                    Who = ?, Users = ?, Source = ?, CsvFile = COALESCE(?, CsvFile)
                WHERE Name = ?
            ''', (p.value, p.comment, p.datatype, p.unit, p.size,
                  p.min_val, p.max_val, p.description,
                  datetime.now().isoformat(), comment, prev_values,
                  p.who, p.users, p.source, p.file, name))
            applied_changed.append(name)

        # Metadata-only changes (value/comment unchanged) — update + record
        for m in diff.get('meta_only', []):
            name, p, db_row = m['name'], m['param'], m['db_row']
            if only is not None and name not in only:
                continue
            cur.execute('''
                UPDATE calibration
                SET DataType = ?, Unit = ?, Size = ?, Min = ?, Max = ?,
                    Description = ?, Who = ?, Users = ?, Source = ?,
                    CsvFile = COALESCE(?, CsvFile)
                WHERE Name = ?
            ''', (p.datatype, p.unit, p.size, p.min_val, p.max_val,
                  p.description, p.who, p.users, p.source, p.file, name))
            diff_str = _format_meta_diff(p, db_row)
            self._insert_history(cur, name, 'meta', new_value=diff_str,
                                 sync_comment=sync_comment)
            applied_meta.append(name)

        for d in diff['deleted']:
            name = d['name']
            if only is not None and name not in only:
                continue
            comment = _comment(name)
            self._insert_history(cur, name, 'delete',
                                 old_value=d['old_value'], old_comment=d['old_comment'],
                                 sync_comment=comment)
            cur.execute('''
                UPDATE calibration SET Deleted = 1, ModifiedDateTime = ? WHERE Name = ?
            ''', (datetime.now().isoformat(), name))
            applied_deleted.append(name)

        # Parameters without a recorded file (single-file DB just turned
        # multi-file, or a CLI add) take the file they were found in -- not a
        # change worth a history row.
        for name, p in diff['csv_params'].items():
            if p.file is not None and name in db_params and db_params[name].get('CsvFile') is None:
                cur.execute('UPDATE calibration SET CsvFile = ? WHERE Name = ? AND CsvFile IS NULL',
                            (p.file, name))

        self.conn.commit()
        return applied_added, applied_changed, applied_deleted, applied_meta

    def sync_from_csv(self, csv_file=None, prefix='CAL-', sync_comment='', dry_run=False):
        """Diff CSV against DB and record all changes.

        csv_file None -> all registered files of a multi-file database.
        Returns (added, changed, deleted, meta_updated) lists of names.
        """
        diff = self.compute_diff(csv_file)
        added        = [p.name for p in diff['added']]
        changed      = [c['name'] for c in diff['changed']]
        deleted      = [d['name'] for d in diff['deleted']]
        meta_updated = [m['name'] for m in diff.get('meta_only', [])]
        if dry_run:
            return added, changed, deleted, meta_updated
        _, _, _, applied_meta = self.apply_changes(
            diff, prefix=prefix, sync_comment=sync_comment)
        if csv_file is None:
            self.store_file_hashes()
        else:
            self.store_csv_hash(csv_file)
        return added, changed, deleted, applied_meta

    @staticmethod
    def _csv_hash(csv_path):
        h = hashlib.sha256()
        with open(csv_path, 'rb') as f:
            for chunk in iter(lambda: f.read(65536), b''):
                h.update(chunk)
        return h.hexdigest()

    def store_csv_hash(self, csv_path):
        """Store a SHA-256 fingerprint of csv_path so sync state can be checked later."""
        digest = self._csv_hash(csv_path)
        cur = self.conn.cursor()
        for key, val in [
            ('csv_hash',      digest),
            ('csv_path',      str(csv_path)),
            ('csv_sync_time', datetime.now().isoformat()),
        ]:
            cur.execute(
                'INSERT OR REPLACE INTO _caldb_meta (key, value) VALUES (?, ?)',
                (key, val),
            )
        cur.execute("DELETE FROM _caldb_meta WHERE key = 'db_changed'")
        self.conn.commit()

    def get_db_changed_time(self):
        """Return ISO timestamp of last CLI write since sync, or None if in sync."""
        cur = self.conn.cursor()
        cur.execute("SELECT value FROM _caldb_meta WHERE key = 'db_changed'")
        row = cur.fetchone()
        return row[0] if row else None

    # ------------------------------------------------------------------
    # Tags
    # ------------------------------------------------------------------

    def tag_snapshot(self, name, comment='', at=None):
        """Create a named tag at a point in time.

        at -- ISO datetime string to backdate the tag; defaults to now.
        Returns False (and prints a warning) if the tag name already exists.
        """
        cur = self.conn.cursor()
        cur.execute("SELECT name FROM _caldb_tags WHERE name = ?", (name,))
        if cur.fetchone():
            print(f"Tag '{name}' already exists.")
            return False
        dt = at if at else datetime.now().isoformat()
        cur.execute(
            "INSERT INTO _caldb_tags (name, ChangeDateTime, comment) VALUES (?, ?, ?)",
            (name, dt, comment),
        )
        self.conn.commit()
        backdated = '  (backdated)' if at else ''
        print(f"Tagged: {name}  ({dt[:19].replace('T', ' ')}){backdated}")
        return True

    def list_tags(self):
        """Return all tags as a list of dicts, oldest first."""
        cur = self.conn.cursor()
        cur.execute(
            "SELECT name, ChangeDateTime, comment FROM _caldb_tags ORDER BY ChangeDateTime"
        )
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def _parameters_as_of_time(self, timestamp, pattern=None):
        """Return [row_dict, ...] for parameters as of a given ChangeDateTime.

        Value and Comment are taken from the latest add/update/restore entry at
        or before the timestamp -- 'meta' entries are skipped for this purpose
        since their NewValue holds a human-readable field-diff summary, not an
        actual parameter value (see _format_meta_diff / apply_changes).
        DataType, Unit, Size, Min, Max, Description, Source come from the
        current calibration table (these fields are not tracked in history).
        Parameters whose latest entry (of any type) at or before the timestamp
        is a delete are excluded.
        """
        cur = self.conn.cursor()
        cur.execute('''
            SELECT hv.Name, hv.Value, hv.COMMENT,
                   c.DataType, c.Unit, c.Size, c.Min, c.Max,
                   c.Description, c.Who, c.Source, c.CsvFile
            FROM (
                SELECT h.Name, h.NewValue AS Value, h.NewComment AS COMMENT
                FROM calibration_history h
                WHERE h.id IN (
                    SELECT MAX(id) FROM calibration_history
                    WHERE ChangeDateTime <= ? AND ChangeType IN ('add', 'update', 'restore')
                    GROUP BY Name
                )
            ) hv
            LEFT JOIN calibration c ON c.Name = hv.Name
            WHERE hv.Name NOT IN (
                SELECT Name FROM calibration_history
                WHERE id IN (
                    SELECT MAX(id) FROM calibration_history
                    WHERE ChangeDateTime <= ?
                    GROUP BY Name
                )
                AND ChangeType = 'delete'
            )
            ORDER BY hv.Name
        ''', (timestamp, timestamp))
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]

        if pattern:
            if '*' in pattern or '?' in pattern:
                rows = [r for r in rows if fnmatch.fnmatch(r['Name'], pattern)]
            else:
                rows = [r for r in rows if r['Name'] == pattern]

        return rows

    def get_parameters_at_tag(self, tag_name, pattern=None):
        """Return (tag_datetime_str, [row_dict, ...]) for parameters at a tag.

        Returns (None, None) if the tag does not exist.
        """
        cur = self.conn.cursor()
        cur.execute(
            "SELECT ChangeDateTime FROM _caldb_tags WHERE name = ?", (tag_name,)
        )
        row = cur.fetchone()
        if row is None:
            return None, None
        tag_time = row[0]
        return tag_time, self._parameters_as_of_time(tag_time, pattern=pattern)

    def resolve_snapshot_ref(self, ref):
        """Resolve a tag name / ISO date / sync comment to a ChangeDateTime.

        Resolution order:
          1. exact match against a tag name
          2. looks like a date (`ref[:4]` digits and contains '-') -> used as-is
          3. otherwise -> earliest ChangeDateTime with that SyncComment

        Returns None if nothing resolves.
        """
        cur = self.conn.cursor()
        cur.execute("SELECT ChangeDateTime FROM _caldb_tags WHERE name = ?", (ref,))
        row = cur.fetchone()
        if row is not None:
            return row[0]

        if ref[:4].isdigit() and '-' in ref:
            return ref

        cur.execute(
            "SELECT MIN(ChangeDateTime) FROM calibration_history WHERE SyncComment = ?",
            (ref,),
        )
        row = cur.fetchone()
        return row[0] if row and row[0] else None

    def get_parameters_at_ref(self, ref, pattern=None):
        """Like get_parameters_at_tag but ref may be a tag, date, or sync comment.

        Returns (resolved_timestamp, [row_dict, ...]), or (None, None) if ref
        does not resolve to anything.
        """
        timestamp = self.resolve_snapshot_ref(ref)
        if timestamp is None:
            return None, None
        return timestamp, self._parameters_as_of_time(timestamp, pattern=pattern)

    def get_meta_changes_between(self, since, until=None):
        """Return the latest metadata-only change per Name in (since, until].

        until=None means through the present. Metadata fields (DataType, Unit,
        Min, Max, Description, Who, Source) aren't versioned in the calibration
        table snapshot the way Value is (_parameters_as_of_time always reflects
        the *current* metadata), so tag/date-vs-tag/date diff can't detect a
        metadata change by comparing two reconstructed snapshots -- both sides
        would show today's metadata. Instead this reads the 'meta' history rows
        directly; each already carries a human-readable diff summary in
        NewValue, written by apply_changes/_format_meta_diff at change time.

        Returns [{'name', 'detail'}, ...].
        """
        cur = self.conn.cursor()
        params = [since]
        time_clause = 'ChangeDateTime > ?'
        if until:
            time_clause += ' AND ChangeDateTime <= ?'
            params.append(until)
        cur.execute(f'''
            SELECT Name, NewValue FROM calibration_history
            WHERE ChangeType = 'meta' AND {time_clause}
            AND id IN (
                SELECT MAX(id) FROM calibration_history
                WHERE ChangeType = 'meta' AND {time_clause}
                GROUP BY Name
            )
            ORDER BY Name
        ''', params + params)
        return [{'name': n, 'detail': v} for n, v in cur.fetchall()]

    def get_sync_status(self, csv_path):
        """Compare csv_path's current content against the stored hash.

        Returns (in_sync, last_sync_time):
          in_sync        True  = matches last sync
                         False = CSV has changed since last sync
                         None  = no sync recorded yet, or CSV not found
          last_sync_time ISO string of last sync, or None if never synced
        """
        cur = self.conn.cursor()
        cur.execute("SELECT value FROM _caldb_meta WHERE key = 'csv_hash'")
        row = cur.fetchone()
        if not row:
            return None, None
        stored_hash = row[0]
        cur.execute("SELECT value FROM _caldb_meta WHERE key = 'csv_sync_time'")
        time_row = cur.fetchone()
        last_sync_time = time_row[0] if time_row else None
        try:
            current_hash = self._csv_hash(csv_path)
        except OSError:
            return None, last_sync_time
        return current_hash == stored_hash, last_sync_time

    def compute_db_to_csv_diff(self, csv_path, file=None):
        """Compute changes needed to bring the CSV in sync with the current DB.

        file  registered file path (multi-file DB): only the DB parameters that
              belong to that file are compared -- parameters without a file
              (CLI-added) belong to the project file (primary_file); parameters
              of an unregistered file belong to none.

        Returns:
          fieldnames:  list of CSV column headers (preserves format)
          multicol:    True if multi-column format was detected
          changed:     [{'name', 'csv_value', 'db_value',
                          'csv_comment', 'db_comment', 'db_row'}, ...]
          to_add:      [db_row_dict, ...]  (active in DB, absent from CSV)
          to_delete:   [name, ...]          (in CSV, absent from active DB)
        """
        fieldnames = []
        multicol = False
        csv_params = {}
        with open(csv_path, 'r', encoding='utf-8-sig') as f:
            reader = _csv_dict_reader(f)
            fieldnames = list(reader.fieldnames or [])
            multicol = 'Value_1' in fieldnames
            for row in reader:
                parse = _parse_multicol_row if multicol else _parse_standard_row
                p = parse(row)
                if p.name:
                    csv_params[p.name] = p

        db_params = self._get_all_active()
        if file is not None:
            primary = self.primary_file()
            primary_path = primary['path'] if primary else None
            db_params = {
                n: r for n, r in db_params.items()
                if (r.get('CsvFile') or primary_path) == file
            }

        changed = []
        for name, p in csv_params.items():
            if name in db_params:
                db_row = db_params[name]
                v_diff = _normalise_value(db_row.get('Value')) != _normalise_value(p.value)
                c_diff = (db_row.get('COMMENT') or '') != (p.comment or '')
                if v_diff or c_diff:
                    changed.append({
                        'name': name,
                        'csv_value': p.value,
                        'db_value': db_row.get('Value'),
                        'csv_comment': p.comment,
                        'db_comment': db_row.get('COMMENT'),
                        'db_row': db_row,
                    })

        to_add = [db_params[n] for n in db_params if n not in csv_params]
        to_delete = [n for n in csv_params if n not in db_params]

        return {
            'fieldnames': fieldnames,
            'multicol': multicol,
            'changed': changed,
            'to_add': to_add,
            'to_delete': to_delete,
        }

    def write_back_to_csv(self, csv_path, diff):
        """Rewrite csv_path to match the DB state described by diff.

        Updates values/comments for changed rows; appends rows for to_add.
        Rows in to_delete are left as-is (reported but not removed).
        Values are canonicalised on write.
        """
        fieldnames     = list(diff['fieldnames'])
        multicol       = diff['multicol']
        name_to_change = {ch['name']: ch for ch in diff['changed']}
        if multicol:
            # a vector longer than the CSV's Value_N columns adds columns after the last one
            values = [ch['db_value'] for ch in diff['changed']] + [r.get('Value') for r in diff['to_add']]
            n_need = max([len(_canonicalise_value(v or '').split()) for v in values], default=0)
            value_cols = _value_cols(fieldnames)
            if n_need > len(value_cols):
                at = fieldnames.index(value_cols[-1]) + 1
                fieldnames[at:at] = [f'Value_{i}' for i in range(len(value_cols) + 1, n_need + 1)]

        # '#' comment lines are kept where they were: each one is remembered with
        # the number of data rows before it (-1 = above the header).
        comments = []
        data_lines = []
        with open(csv_path, 'r', encoding='utf-8-sig', newline='') as f:
            for line in f:
                if _is_comment(line):
                    comments.append((sum(1 for l in data_lines if l.strip()) - 1,
                                     line if line.endswith('\n') else line + '\r\n'))
                else:
                    data_lines.append(line)
        rows = [dict(row) for row in csv.DictReader(data_lines)]

        for row in rows:
            name = _cell(row, 'Name')
            if name not in name_to_change:
                continue
            ch = name_to_change[name]
            canonical = _canonicalise_value(ch['db_value'])
            if multicol:
                _split_to_value_cols(row, _value_cols(fieldnames), canonical, name)
            else:
                elems = canonical.split()
                row['Value'] = ('[' + ' '.join(elems) + ']') if len(elems) > 1 else canonical
            if 'COMMENT' in row:
                row['COMMENT'] = ch['db_comment'] or ''

        for db_row in diff['to_add']:
            new_row = {f: '' for f in fieldnames}
            new_row['Name'] = db_row['Name']
            canonical = _canonicalise_value(db_row.get('Value') or '')
            if multicol:
                _split_to_value_cols(new_row, _value_cols(fieldnames), canonical, db_row['Name'])
            else:
                elems = canonical.split()
                new_row['Value'] = ('[' + ' '.join(elems) + ']') if len(elems) > 1 else canonical
            new_row['COMMENT']     = db_row.get('COMMENT') or ''
            new_row['DataType']    = db_row.get('DataType') or ''
            new_row['Unit']        = db_row.get('Unit') or ''
            new_row['Size']        = db_row.get('Size') or ''
            mn, mx = db_row.get('Min'), db_row.get('Max')
            new_row['Min'] = '' if mn is None else (str(int(mn)) if mn == int(mn) else str(mn))
            new_row['Max'] = '' if mx is None else (str(int(mx)) if mx == int(mx) else str(mx))
            new_row['Description'] = db_row.get('Description') or ''
            rows.append(new_row)

        def _emit_comments(pos):
            for p, line in comments:
                if p == pos:
                    f.write(line)

        n_original = sum(1 for l in data_lines if l.strip()) - 1
        with open(csv_path, 'w', encoding='utf-8', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames, extrasaction='ignore')
            _emit_comments(-1)
            writer.writeheader()
            for i, row in enumerate(rows):
                if i < n_original:
                    _emit_comments(i)
                writer.writerow(row)
            for p, line in comments:      # trailing comments (after the last original row)
                if p >= max(n_original, 0):
                    f.write(line)

    # ------------------------------------------------------------------
    # History log
    # ------------------------------------------------------------------

    def get_parameter_log(self, name, limit=20):
        """Return change history for a parameter, newest first."""
        cur = self.conn.cursor()
        cur.execute('''
            SELECT id, Name, ChangeType, OldValue, NewValue, OldComment, NewComment,
                   ChangeDateTime, SyncComment
            FROM calibration_history
            WHERE Name = ?
            ORDER BY id DESC
            LIMIT ?
        ''', (name, limit))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def get_recent_changes(self, limit=10, since=None, name=None):
        """Return recent changes, newest first.

        limit  0 = all entries
        since  ISO date string  e.g. '2026-06-01'  -> ChangeDateTime >= that date
               sync comment str e.g. 'sprint 4'    -> on or after that sync session
        name   exact parameter name, or glob pattern (* and ?) -> only matching
               parameters (omit for changes across all parameters)
        """
        cur = self.conn.cursor()
        since_dt = None
        if since:
            if since[:4].isdigit() and '-' in since:
                since_dt = since  # treat as date/datetime prefix
            else:
                cur.execute(
                    "SELECT MIN(ChangeDateTime) FROM calibration_history WHERE SyncComment = ?",
                    (since,),
                )
                row = cur.fetchone()
                since_dt = row[0] if row and row[0] else None

        base = '''
            SELECT id, Name, ChangeType, OldValue, NewValue, OldComment, NewComment,
                   ChangeDateTime, SyncComment
            FROM calibration_history
        '''
        conditions = []
        args = []
        if since_dt:
            conditions.append('ChangeDateTime >= ?')
            args.append(since_dt)
        if name:
            if '*' in name or '?' in name:
                conditions.append('Name LIKE ?')
                args.append(name.replace('*', '%').replace('?', '_'))
            else:
                conditions.append('Name = ?')
                args.append(name)
        where = ('WHERE ' + ' AND '.join(conditions)) if conditions else ''
        order = 'ORDER BY id DESC'
        limit_clause = '' if limit == 0 else f'LIMIT {int(limit)}'

        cur.execute(f'{base} {where} {order} {limit_clause}', args)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def annotate_changes(self, message, since=None, until=None, entry_id=None):
        """Update SyncComment on history rows.

        Exactly one selector must be provided:
          entry_id  -- update a single row by id
          since     -- update all rows with ChangeDateTime >= since
                       optionally combined with until (< until)

        since/until may use either 'T' or ' ' as the date-time separator;
        both are normalised to 'T' to match the stored ISO format.

        Returns the number of rows updated.
        """
        def _norm(dt):
            # Replace first space with T so "2026-06-08 14:10" matches stored ISO
            if dt and len(dt) > 10 and dt[10] == ' ':
                return dt[:10] + 'T' + dt[11:]
            return dt

        cur = self.conn.cursor()
        if entry_id is not None:
            cur.execute(
                'UPDATE calibration_history SET SyncComment=? WHERE id=?',
                (message, entry_id),
            )
        elif since is not None:
            since = _norm(since)
            if until is not None:
                cur.execute(
                    'UPDATE calibration_history SET SyncComment=? '
                    'WHERE ChangeDateTime >= ? AND ChangeDateTime < ?',
                    (message, since, _norm(until)),
                )
            else:
                cur.execute(
                    'UPDATE calibration_history SET SyncComment=? '
                    'WHERE ChangeDateTime >= ?',
                    (message, since),
                )
        else:
            raise ValueError("Provide entry_id or since.")
        self.conn.commit()
        return cur.rowcount

    def annotate_many(self, updates):
        """Apply a list of (id, new_comment) updates to calibration_history.

        updates  -- iterable of (entry_id, message) pairs
        Returns the number of rows updated.
        """
        cur = self.conn.cursor()
        count = 0
        for entry_id, message in updates:
            cur.execute(
                'UPDATE calibration_history SET SyncComment=? WHERE id=?',
                (message, entry_id),
            )
            count += cur.rowcount
        self.conn.commit()
        return count

    # ------------------------------------------------------------------
    # Import / Export (existing)
    # ------------------------------------------------------------------

    def load_from_csv(self, csv_file, prefix='CAL-', delimiter=','):
        with open(csv_file, 'r', encoding='utf-8-sig') as f:
            reader = _csv_dict_reader(f, delimiter=delimiter)
            fieldnames = reader.fieldnames or []
            multicol_format = 'Value_1' in fieldnames
            for row in reader:
                parse = _parse_multicol_row if multicol_format else _parse_standard_row
                p = parse(row)
                self.add_parameter(prefix, p)

    def load_from_json(self, json_file, prefix='CAL-'):
        with open(json_file, 'r', encoding='utf-8') as f:
            data = json.load(f)
            if not isinstance(data, list):
                data = [data]
            for item in data:
                min_val = float(item['Min']) if item.get('Min', '') else None
                max_val = float(item['Max']) if item.get('Max', '') else None
                param = CalibrationParameter(
                    name=item.get('Name'),
                    value=item.get('Value'),
                    comment=item.get('COMMENT'),
                    datatype=item.get('DataType'),
                    unit=item.get('Unit'),
                    size=item.get('Size'),
                    min_val=min_val,
                    max_val=max_val,
                    description=item.get('Description'),
                    aliases=item.get('ALIASES'),
                    mod_comment=item.get('ModificationComment'),
                    who=None, users=None, source=None,
                )
                self.add_parameter(prefix, param)

    def export_to_csv(self, csv_file, delimiter=','):
        cur = self.conn.cursor()
        cur.execute('SELECT * FROM calibration WHERE Deleted = 0 OR Deleted IS NULL')
        rows = cur.fetchall()
        columns = [d[0] for d in cur.description]
        with open(csv_file, 'w', encoding='utf-8', newline='') as f:
            writer = csv.writer(f, delimiter=delimiter)
            writer.writerow(columns)
            writer.writerows(rows)
        print(f"Exported to {csv_file}")

    def close(self):
        if self.test_mode:
            print("Test mode: rolling back.")
            self.conn.rollback()
        self.conn.close()
