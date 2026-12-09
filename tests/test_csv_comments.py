"""'#' comment lines in calibration CSVs (TASK-9).

Generated files carry a marker such as
'# GENERATED from dp193_mbse ... - do not edit, written by mode_table.py'
right after the header. caldb used to read it as a parameter row and crash on
the short row; comment lines are now skipped, and write-back keeps them.
"""
from typer.testing import CliRunner

from calibrationdb.cal_db_cli import app
from calibrationdb.cal_db_util import CalibrationDatabase, CalibrationParameter, _load_csv_params

MARKER = '# GENERATED from dp193_mbse ... - do not edit, written by mode_table.py'


def test_comment_lines_are_skipped_single_column(tmp_path):
    path = tmp_path / 'gen.csv'
    path.write_text(
        '# header comment\n'
        'Name,Value,COMMENT,DataType,Min,Max\n'
        f'{MARKER}\n'
        'ModeBaseCmd_Idle,[0 0],gen,single,0,10\n'
        '  # indented comment, with, commas\n'
        'ModeBaseCmd_Run,[1 2],gen,single,0,10\n',
        encoding='utf-8')

    params = _load_csv_params(str(path))

    assert sorted(params) == ['ModeBaseCmd_Idle', 'ModeBaseCmd_Run']
    assert params['ModeBaseCmd_Run'].value == '1 2'
    assert params['ModeBaseCmd_Run'].max_val == 10.0


def test_comment_lines_are_skipped_multicol(tmp_path):
    path = tmp_path / 'gen.csv'
    path.write_text(
        'Name,Value_1,Value_2,COMMENT,Min,Max\n'
        f'{MARKER}\n'
        'Vec,3,4,,0,9\n',
        encoding='utf-8')
    assert _load_csv_params(str(path))['Vec'].value == '3 4'


def test_short_row_does_not_crash(tmp_path):
    path = tmp_path / 'cal.csv'
    path.write_text('Name,Value,COMMENT,Min,Max\nOnlyName\nA,1\n', encoding='utf-8')
    params = _load_csv_params(str(path))
    assert params['A'].value == '1' and params['A'].min_val is None
    assert params['OnlyName'].value is None


def test_registered_generated_file_with_marker_syncs(tmp_path, monkeypatch):
    """The dp193 case: project file + read-only generated file with a marker line."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'rig.csv').write_text('Name,Value,COMMENT\nA,1,\n', encoding='utf-8')
    gen = tmp_path / 'gen.csv'
    gen.write_text(f'Name,Value,COMMENT\n{MARKER}\nG1,[1 2 3],\n', encoding='utf-8')
    runner = CliRunner()
    assert runner.invoke(app, ['sync', '-f', 'rig.csv']).exit_code == 0
    assert runner.invoke(app, ['file', 'add', 'gen.csv', '--read-only']).exit_code == 0

    r = runner.invoke(app, ['sync'])

    assert r.exit_code == 0, r.output
    assert '1 added' in r.output and 'G1' in r.output
    assert runner.invoke(app, ['status']).exit_code == 0


def test_write_back_keeps_comment_lines_in_place(tmp_path):
    path = tmp_path / 'cal.csv'
    path.write_bytes((               # CRLF as Excel writes it; bytes so Windows text mode adds no \r
        '# top\r\n'
        'Name,Value,COMMENT\r\n'
        f'{MARKER}\r\n'
        'A,1,\r\n'
        '# between\r\n'
        'B,2,\r\n'
        '# end\r\n').encode('utf-8'))
    db = CalibrationDatabase(str(tmp_path / 'cal.db'))
    db.sync_from_csv(str(path))
    db.update_parameter(CalibrationParameter(name='B', value='5'))
    db.add_parameter('CAL-', CalibrationParameter(name='C', value='7'))

    db.write_back_to_csv(str(path), db.compute_db_to_csv_diff(str(path)))
    db.close()

    assert path.read_text(encoding='utf-8').splitlines() == [
        '# top',
        'Name,Value,COMMENT',
        MARKER,
        'A,1,',
        '# between',
        'B,5,',
        'C,7,',          # added rows go after the last row, before a trailing comment
        '# end',
    ]
