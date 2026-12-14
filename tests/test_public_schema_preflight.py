"""The public schema gate must stay strict and redact connection failures."""

import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

from alembic.util.exc import DatabaseNotAtHead
import psycopg
import pytest
import sqlalchemy as sa
from sqlalchemy.exc import OperationalError


REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO_ROOT / 'ops' / 'verify_public_schema.py'
FAILED_LINE = 'Public hosted schema preflight failed'


@pytest.fixture
def preflight(monkeypatch):
    def forbidden_database(*args, **kwargs):
        pytest.fail('Schema unit tests must not create or connect to a database')

    monkeypatch.setattr(sa, 'create_engine', forbidden_database)
    monkeypatch.setattr(sa, 'engine_from_config', forbidden_database)
    monkeypatch.setattr(sa.engine.Engine, 'connect', forbidden_database)
    monkeypatch.setattr(psycopg, 'connect', forbidden_database)
    application_connection = sys.modules.get('sportsbet.db.connection')
    if application_connection is not None:
        monkeypatch.setattr(application_connection, 'get_sync_engine', forbidden_database)

    spec = importlib.util.spec_from_file_location('public_schema_preflight_test', MODULE_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    config = object()
    factory = Mock(return_value=config)
    current = Mock()
    monkeypatch.setattr(module, 'Config', factory)
    monkeypatch.setattr(module.command, 'current', current)
    return SimpleNamespace(module=module, config=config, factory=factory, current=current)


def failure_record(error_type, stage='current_heads', sqlstate=None):
    record = dict(schema_version=1, diagnostic_kind='operation_failure',
                  operation='public_schema_preflight', stage=stage, error_type=error_type)
    if sqlstate is not None:
        record['sqlstate'] = sqlstate
    return record


def assert_cli_failure(preflight, capsys, expected):
    assert preflight.module.main() == 1
    output = capsys.readouterr()
    assert output.out == ''
    lines = output.err.splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0]) == expected
    assert lines[1] == FAILED_LINE
    return output.err


@pytest.mark.parametrize('entrypoint', ['verify_schema', 'main'])
def test_success_uses_repo_config_and_exact_strict_head_check(preflight, capsys, entrypoint):
    events = []
    preflight.factory.side_effect = lambda path: events.append(('config', path)) or preflight.config
    preflight.current.side_effect = lambda *args, **kwargs: events.append(('current', args, kwargs))

    result = getattr(preflight.module, entrypoint)()

    assert result == (0 if entrypoint == 'main' else None)
    assert events == [('config', str(REPO_ROOT / 'alembic.ini')),
                      ('current', (preflight.config,), {'check_heads': True})]
    preflight.factory.assert_called_once_with(str(REPO_ROOT / 'alembic.ini'))
    preflight.current.assert_called_once_with(preflight.config, check_heads=True)
    output = capsys.readouterr()
    assert output.out == output.err == ''


def test_database_not_at_heads_is_never_accepted(preflight, capsys):
    error = DatabaseNotAtHead('private-schema-revision-detail')
    preflight.current.side_effect = error
    with pytest.raises(DatabaseNotAtHead) as caught:
        preflight.module.verify_schema()
    assert caught.value is error
    output = capsys.readouterr()
    expected = failure_record('DatabaseNotAtHead')
    assert output.out == '' and json.loads(output.err) == expected
    cli_output = assert_cli_failure(preflight, capsys, expected)
    assert 'private-schema-revision-detail' not in output.err + cli_output
    assert preflight.current.call_count == 2  # One attempt per explicit entrypoint call.
    assert all(call.kwargs == {'check_heads': True} for call in preflight.current.call_args_list)


@pytest.mark.parametrize('sqlstate', ['57014', '08006'])
def test_wrapped_database_failure_keeps_identity_and_redacts_all_payloads(preflight, capsys, sqlstate):
    cause = RuntimeError('postgresql://worker:private-schema-password@private-schema.invalid/db')
    cause.sqlstate = sqlstate
    error = OperationalError('SELECT PRIVATE_SCHEMA_SQL', {'token': 'private-schema-parameter'}, cause)
    error.add_note('private-schema-note')
    preflight.current.side_effect = error

    with pytest.raises(OperationalError) as caught:
        preflight.module.verify_schema()
    assert caught.value is error
    output = capsys.readouterr()
    expected = failure_record('OperationalError', sqlstate=sqlstate)
    assert output.out == '' and json.loads(output.err) == expected
    cli_output = assert_cli_failure(preflight, capsys, expected)
    for secret in ('PRIVATE_SCHEMA_SQL', 'private-schema-password', 'private-schema.invalid',
                   'private-schema-parameter', 'private-schema-note', 'Traceback'):
        assert secret not in output.out + output.err + cli_output
    assert preflight.current.call_count == 2
    assert all(call.args == (preflight.config,) and call.kwargs == {'check_heads': True}
               for call in preflight.current.call_args_list)


def test_config_failure_is_redacted_and_never_reaches_head_check(preflight, capsys):
    error = RuntimeError('private-config-value postgresql://private-config-credential')
    preflight.factory.side_effect = error
    with pytest.raises(RuntimeError) as caught:
        preflight.module.verify_schema()
    assert caught.value is error
    output = capsys.readouterr()
    expected = failure_record('RuntimeError', stage='config')
    assert output.out == '' and json.loads(output.err) == expected
    cli_output = assert_cli_failure(preflight, capsys, expected)
    assert 'private-config' not in output.err + cli_output
    preflight.current.assert_not_called()
    assert preflight.factory.call_count == 2


@pytest.mark.parametrize('entrypoint', ['verify_schema', 'main'])
def test_broken_stderr_never_replaces_original_failure_or_passes_gate(preflight, monkeypatch, entrypoint):
    from sportsbet import diagnostics

    class BrokenStream:
        def write(self, value):
            raise OSError('synthetic-unavailable-stderr')

        def flush(self):
            pass

    error = RuntimeError('synthetic-schema-failure')
    preflight.current.side_effect = error
    with monkeypatch.context() as context:
        context.setattr(diagnostics.sys, 'stderr', BrokenStream())
        if entrypoint == 'verify_schema':
            with pytest.raises(RuntimeError) as caught:
                preflight.module.verify_schema()
            assert caught.value is error
        else:
            assert preflight.module.main() == 1
    preflight.current.assert_called_once_with(preflight.config, check_heads=True)
