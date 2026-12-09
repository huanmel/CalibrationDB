"""Several calibration CSV files in one database (TASK-8).

A rig keeps its tunable values in a project CSV, while some calibrations are
generated into their own CSV from another master and must not be copied into
the project file. Both files are registered with one database: sync reads all of
them, every parameter remembers its file, a name in two files is an error, and a
read-only (generated) file is never written and its parameters cannot be edited
through the CLI. Databases used with a single CSV keep working unchanged.
"""
import csv
import sqlite3

import pytest
from typer.testing import CliRunner

from calibrationdb.cal_db_cli import app
from calibrationdb.cal_db_util import (
    CalibrationDatabase, CalibrationParameter, DuplicateParameterError, ReadOnlyParameterError,
)

FIELDS = ['Name', 'Value', 'COMMENT', 'DataType', 'Unit', 'Size', 'Min', 'Max', 'Description']


def write_csv(path, rows):
    """rows: {name: value} or {name: (value, comment)}"""
    with open(path, 'w', newline='', encoding='utf-8') as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for name, v in rows.items():
            value, comment = v if isinstance(v, tuple) else (v, '')
            w.writerow({'Name': name, 'Value': value, 'COMMENT': comment})
    return path


def read_values(path):
    with open(path, newline='', encoding='utf-8') as f:
        return {r['Name']: r['Value'] for r in csv.DictReader(f)}


@pytest.fixture
def rig(tmp_path, monkeypatch):
    """project.csv (writable) + gen.csv (read-only) registered with project.db."""
    monkeypatch.chdir(tmp_path)
    project = write_csv(tmp_path / 'project.csv', {'A': '1', 'B': '[1 2]'})
    gen = write_csv(tmp_path / 'gen.csv', {'G1': '[10 20 30]', 'G2': '5'})
    db = CalibrationDatabase(str(tmp_path / 'project.db'))
    db.register_file(str(project))
    db.register_file(str(gen), read_only=True)
    yield db, project, gen
    db.close()


def file_of(db, name):
    return db.get_parameters(name)[0]['CsvFile']


def cli(*args, input=None):
    return CliRunner().invoke(app, list(args), input=input)


# ----------------------------------------------------------------------
# AC1/AC2: several files, each parameter records its file
# ----------------------------------------------------------------------

def test_sync_reads_all_files_and_records_source_file(rig):
    db, project, gen = rig
    added, changed, deleted, _ = db.sync_from_csv()

    assert sorted(added) == ['A', 'B', 'G1', 'G2']
    assert (changed, deleted) == ([], [])
    assert file_of(db, 'A') == 'project.csv'
    assert file_of(db, 'G1') == 'gen.csv'
    assert [f['path'] for f in db.list_files()] == ['project.csv', 'gen.csv']


def test_change_in_generated_file_shows_in_history(rig):
    db, project, gen = rig
    db.sync_from_csv()
    write_csv(gen, {'G1': '[10 25 30]', 'G2': '5'})

    added, changed, deleted, _ = db.sync_from_csv(sync_comment='regen')

    assert changed == ['G1'] and added == [] and deleted == []
    entry = db.get_parameter_log('G1', limit=1)[0]
    assert (entry['ChangeType'], entry['OldValue'], entry['NewValue'], entry['SyncComment']) == \
        ('update', '10 20 30', '10 25 30', 'regen')


def test_each_file_has_its_own_hash_and_stale_state(rig):
    db, project, gen = rig
    assert all(st['in_sync'] is None for st in db.get_file_statuses())   # never synced

    db.sync_from_csv()
    assert all(st['in_sync'] for st in db.get_file_statuses())

    write_csv(gen, {'G1': '[10 20 30]', 'G2': '6'})
    states = {st['path']: st['in_sync'] for st in db.get_file_statuses()}
    assert states == {'project.csv': True, 'gen.csv': False}


def test_cli_status_and_warning_name_the_stale_file(rig):
    db, project, gen = rig
    db.sync_from_csv()
    write_csv(gen, {'G1': '[10 20 30]', 'G2': '6'})

    r = cli('-d', 'project.db', 'status')
    assert r.exit_code == 1
    assert 'gen.csv' in r.output and 'changed since last sync' in r.output

    r = cli('-d', 'project.db', 'show', 'A')
    assert 'gen.csv has changed since last sync' in r.output


def test_parameter_moved_between_files_is_a_meta_change(rig):
    db, project, gen = rig
    db.sync_from_csv()
    write_csv(project, {'A': '1', 'B': '[1 2]', 'G2': '5'})
    write_csv(gen, {'G1': '[10 20 30]'})

    added, changed, deleted, meta = db.sync_from_csv()

    assert (added, changed, deleted, meta) == ([], [], [], ['G2'])
    assert file_of(db, 'G2') == 'project.csv'
    assert 'File: gen.csv -> project.csv' in db.get_parameter_log('G2', limit=1)[0]['NewValue']


def test_duplicate_name_in_two_files_is_an_error(rig):
    db, project, gen = rig
    write_csv(gen, {'G1': '[10 20 30]', 'A': '99'})

    with pytest.raises(DuplicateParameterError) as exc:
        db.sync_from_csv()

    assert exc.value.duplicates == {'A': ['project.csv', 'gen.csv']}
    assert 'A: project.csv, gen.csv' in str(exc.value)
    assert db.get_parameters() == []                 # nothing applied
    assert all(st['in_sync'] is None for st in db.get_file_statuses())


def test_cli_sync_reports_duplicate(rig):
    db, project, gen = rig
    write_csv(gen, {'A': '99'})

    r = cli('-d', 'project.db', 'sync')

    assert r.exit_code != 0
    assert isinstance(r.exception, DuplicateParameterError)


def test_unregistered_file_argument_is_rejected(rig, tmp_path):
    write_csv(tmp_path / 'other.csv', {'X': '1'})
    r = cli('-d', 'project.db', 'sync', '-f', 'other.csv')
    assert r.exit_code != 0
    assert 'not registered' in r.output


# ----------------------------------------------------------------------
# AC3: read-only (generated) files
# ----------------------------------------------------------------------

def test_cli_edits_of_read_only_parameters_are_refused(rig):
    db, project, gen = rig
    db.sync_from_csv()

    for edit in (
        lambda: db.update_parameter(CalibrationParameter(name='G2', value='7')),
        lambda: db.soft_delete('G2'),
        lambda: db.rename_parameter('G2', 'G2new'),
        lambda: db.restore_parameter('G2', '7'),
    ):
        with pytest.raises(ReadOnlyParameterError) as exc:
            edit()
        assert exc.value.file == 'gen.csv'
        assert "read-only file 'gen.csv'" in str(exc.value)

    assert db.get_parameters('G2')[0]['Value'] == '5'
    assert db.get_db_changed_time() is None
    # parameters of the project file can still be edited
    assert db.update_parameter(CalibrationParameter(name='A', value='2'))


def test_cli_update_command_refused_with_file_name(rig):
    db, project, gen = rig
    db.sync_from_csv()
    r = cli('-d', 'project.db', 'update', '-n', 'G2', '-v', '7')
    assert r.exit_code != 0
    assert isinstance(r.exception, ReadOnlyParameterError)
    assert r.exception.file == 'gen.csv'


def test_sync_to_csv_never_writes_read_only_file(rig):
    db, project, gen = rig
    db.sync_from_csv()
    gen_before = gen.read_bytes()
    db.update_parameter(CalibrationParameter(name='A', value='2'))
    db.add_parameter('CAL-', CalibrationParameter(name='NewP', value='3'))
    assert file_of(db, 'NewP') == 'project.csv'        # CLI adds go to the project file
    db.close()

    r = cli('-d', 'project.db', 'sync', input='a\n')   # auto-detected DB -> CSV

    assert r.exit_code == 0, r.output
    assert 'Skipping read-only file: gen.csv' in r.output
    assert gen.read_bytes() == gen_before
    assert read_values(project) == {'A': '2', 'B': '[1 2]', 'NewP': '3'}

    db2 = CalibrationDatabase(str(project.with_suffix('.db')))
    assert db2.get_db_changed_time() is None
    assert all(st['in_sync'] for st in db2.get_file_statuses())
    db2.close()


def test_generated_file_changes_still_sync_into_db(rig):
    db, project, gen = rig
    db.sync_from_csv()
    write_csv(gen, {'G1': '[10 20 30]', 'G2': '5', 'G3': '1'})
    added, _, _, _ = db.sync_from_csv()
    assert added == ['G3'] and file_of(db, 'G3') == 'gen.csv'


# ----------------------------------------------------------------------
# AC4: diff, log, show, tag and show --at across files
# ----------------------------------------------------------------------

def test_tag_show_at_diff_and_log_across_files(rig):
    db, project, gen = rig
    db.sync_from_csv()
    db.tag_snapshot('t1')
    write_csv(project, {'A': '2', 'B': '[1 2]'})
    write_csv(gen, {'G1': '[10 20 99]', 'G2': '5'})
    db.sync_from_csv()
    db.close()

    r = cli('-d', 'project.db', 'show', '--at', 't1', '-c')
    assert r.exit_code == 0, r.output
    assert 'A=1' in r.output and 'G1=10 20 30' in r.output

    r = cli('-d', 'project.db', 'show')
    assert 'File' in r.output and 'gen.csv' in r.output

    r = cli('-d', 'project.db', 'diff', '--from', 't1')
    assert r.exit_code == 0, r.output
    assert 'A' in r.output and 'G1' in r.output and '2 value conflicts' in r.output

    r = cli('-d', 'project.db', 'log', '-c', '-v')
    assert 'G1' in r.output and 'A' in r.output

    write_csv(gen, {'G1': '[10 20 99]', 'G2': '6'})
    r = cli('-d', 'project.db', 'diff')                  # CSV files vs DB
    assert r.exit_code == 0, r.output
    assert 'G2' in r.output and '1 value conflicts' in r.output


# ----------------------------------------------------------------------
# AC4: an old single-file database keeps working
# ----------------------------------------------------------------------

def test_single_file_database_unchanged(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    project = write_csv(tmp_path / 'project.csv', {'A': '1'})

    r = cli('sync', '-f', 'project.csv')
    assert r.exit_code == 0, r.output
    write_csv(project, {'A': '2'})
    r = cli('status')
    assert r.exit_code == 1 and 'CSV changed since last sync' in r.output
    r = cli('sync')
    assert r.exit_code == 0 and '1 changed' in r.output

    db = CalibrationDatabase(str(tmp_path / 'project.db'))
    assert not db.is_multi_file()
    assert db.get_parameters('A')[0]['CsvFile'] is None
    db.close()


def test_old_database_without_new_schema_is_upgraded_in_place(tmp_path, monkeypatch):
    """A DB created before CsvFile/_caldb_files existed opens and syncs as before."""
    monkeypatch.chdir(tmp_path)
    write_csv(tmp_path / 'project.csv', {'A': '1'})
    con = sqlite3.connect(tmp_path / 'project.db')
    con.execute('''CREATE TABLE calibration (MID TEXT PRIMARY KEY, UID TEXT UNIQUE, Name TEXT,
                   Value TEXT, COMMENT TEXT, DataType TEXT, Unit TEXT, Size TEXT, Min REAL,
                   Max REAL, Description TEXT, ALIASES TEXT, ModifiedDateTime TEXT,
                   ModificationComment TEXT, PreviousValues TEXT)''')
    con.commit()
    con.close()

    r = cli('sync')
    assert r.exit_code == 0, r.output
    assert '1 added' in r.output


def test_registering_second_file_adopts_existing_single_file_db(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    project = write_csv(tmp_path / 'project.csv', {'A': '1', 'B': '2'})
    write_csv(tmp_path / 'gen.csv', {'G1': '3'})
    assert cli('sync', '-f', 'project.csv').exit_code == 0

    r = cli('file', 'add', 'gen.csv', '--read-only')

    assert r.exit_code == 0, r.output
    assert 'Registered existing project file: project.csv  (2 parameter(s))' in r.output
    db = CalibrationDatabase(str(tmp_path / 'project.db'))
    files = db.list_files()
    assert [(f['path'], f['read_only']) for f in files] == [('project.csv', False), ('gen.csv', True)]
    states = {st['path']: st['in_sync'] for st in db.get_file_statuses()}
    assert states == {'project.csv': True, 'gen.csv': None}   # old sync hash carried over
    assert file_of(db, 'A') == 'project.csv'

    added, changed, deleted, meta = db.sync_from_csv()
    assert (added, changed, deleted, meta) == (['G1'], [], [], [])   # no spurious changes
    db.close()

    r = cli('file', 'list')
    assert r.exit_code == 0
    assert 'project' in r.output and 'read-only' in r.output

    write_csv(project, {'A': '1', 'B': '2'})   # unchanged content -> still in sync
    assert cli('status').exit_code == 0


def test_file_remove_unregisters(rig):
    db, project, gen = rig
    db.sync_from_csv()
    db.close()
    r = cli('-d', 'project.db', 'file', 'remove', 'gen.csv')
    assert r.exit_code == 0
    assert '2 parameter(s) will be reported as deleted' in r.output
    db2 = CalibrationDatabase('project.db')
    assert [f['path'] for f in db2.list_files()] == ['project.csv']
    _, _, deleted, _ = db2.sync_from_csv(dry_run=True)
    assert sorted(deleted) == ['G1', 'G2']
    db2.close()
