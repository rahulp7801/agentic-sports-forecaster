"""Pinned historical recovery must validate the whole gap before publishing rows."""
import copy
import builtins
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
import requests
from psycopg.errors import QueryCanceled
from sqlalchemy.exc import OperationalError

from sportsbet.ingestion import nba_espn
from sportsbet.ingestion import nba_history_recovery as recovery


HTTPX_CLIENT = httpx.Client
SEASON = 2026
BEFORE = date(2026, 10, 22)
MISSING = '0022600001'
KNOWN = '0022600002'
OUTSIDE = '0022600003'
CROSSWALK_URLS = [f'{nba_espn.CROSSWALKS}/nba_{kind}_crosswalk_2027.csv'
                  for kind in ('schedule', 'player', 'team')]
SUMMARY_URL = f'{nba_espn.ESPN}/summary?event=123'


@pytest.fixture(autouse=True)
def prohibit_external_io(monkeypatch):
    def unavailable(*args, **kwargs):
        raise AssertionError('External I/O is forbidden in history-recovery regressions')

    # MockTransport remains usable; the real transports can never reach a network.
    monkeypatch.setattr(httpx.HTTPTransport, 'handle_request', unavailable)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, 'handle_async_request', unavailable)
    monkeypatch.setattr(requests.sessions.Session, 'request', unavailable)
    monkeypatch.setattr(recovery.time, 'sleep', lambda _: None)


def digest(body):
    return hashlib.sha256(body.encode('utf-8')).hexdigest()


def final_summary(event='123', day='2026-10-20'):
    keys = ['minutes', 'points', 'rebounds', 'assists', 'steals', 'blocks',
            'threePointFieldGoalsMade-threePointFieldGoalsAttempted']
    boxes = []
    for team in (1, 2):
        athletes = [dict(athlete={'id': str(i), 'displayName': f'Player {i}'},
                          didNotPlay=False, stats=['28:30', '0', '6', '3', '0', '0', '0-1'])
                    for i in range((team - 1) * 5, team * 5)]
        athletes.append(dict(athlete={'id': 'unmapped'}, didNotPlay=True, stats=[]))
        boxes.append(dict(team={'id': str(team)},
                          statistics=[dict(keys=keys.copy(), athletes=athletes)]))
    start = date.fromisoformat(day) + timedelta(days=1)
    return dict(header=dict(id=event, season={'year': 2027, 'type': 2}, competitions=[dict(
        date=f'{start.isoformat()}T00:00Z', status={'type': {'completed': True}},
        competitors=[{'id': '1', 'homeAway': 'home'}, {'id': '2', 'homeAway': 'away'}])]),
        boxscore={'players': boxes})


@pytest.fixture
def source_bodies():
    schedule = ('season,espn_game_id,nba_game_id,game_date,home_espn_team_id,away_espn_team_id,'
                'nba_home_team_id,nba_away_team_id,match_method,match_confidence\n'
                f'2027,123,{MISSING},2026-10-20,1,2,101,102,both,1.0\n'
                f'2027,124,{KNOWN},2026-10-21,1,2,101,102,both,1.0\n'
                f'2027,125,{OUTSIDE},2026-10-22,1,2,101,102,both,1.0\n')
    player = ('season,espn_athlete_id,nba_player_id,nba_player_name,match_method,match_confidence\n'
              + ''.join(f'2027,{i},{1000+i},Player {i},exact_name,1.0\n' for i in range(10)))
    team = ('season,espn_team_id,nba_team_id,nba_team_abbreviation,match_method,match_confidence\n'
            '2027,1,101,LAL,exact_name,1.0\n2027,2,102,BOS,exact_name,1.0\n')
    return dict(zip(CROSSWALK_URLS, (schedule, player, team))) | {
        SUMMARY_URL: json.dumps(final_summary()),
        f'{nba_espn.ESPN}/summary?event=124': json.dumps(final_summary('124', '2026-10-21')),
        f'{nba_espn.ESPN}/summary?event=125': json.dumps(final_summary('125', '2026-10-22')),
    }


def install_sources(monkeypatch, bodies):
    calls = []

    def handler(request):
        url = str(request.url)
        calls.append(url)
        assert request.method == 'GET'
        assert url in bodies, f'Unplanned source request: {url}'
        return httpx.Response(200, content=bodies[url].encode('utf-8'))

    monkeypatch.setattr(recovery.httpx, 'Client',
                        lambda **kwargs: HTTPX_CLIENT(transport=httpx.MockTransport(handler), **kwargs))
    return calls


class Result:
    def __init__(self, values=()):
        self.values = list(values)

    def scalars(self):
        return self.values

    def all(self):
        return self.values


class RecordingEngine:
    """Small transaction double; production SQL remains in the exercised writer."""

    def __init__(self, known=(KNOWN,), *, known_on_lock=None, previous=(),
                 fail_participation=False, suppress_new_coverage=False, dialect='postgresql'):
        self.dialect = SimpleNamespace(name=dialect)
        self.known = set(known)
        self.known_on_lock = known_on_lock
        self.previous = list(previous)
        self.fail_participation = fail_participation
        self.suppress_new_coverage = suppress_new_coverage
        self.events = []
        self.stat_rows = []
        self.participation_rows = []
        self.begin_count = 0
        self.commits = 0
        self.rollbacks = 0

    @contextmanager
    def connect(self):
        self.events.append(('connect',))
        yield self

    @contextmanager
    def begin(self):
        self.begin_count += 1
        snapshot = (set(self.known), list(self.stat_rows), list(self.participation_rows))
        self.events.append(('begin',))
        try:
            yield self
        except Exception:
            self.known, self.stat_rows, self.participation_rows = snapshot
            self.rollbacks += 1
            self.events.append(('rollback',))
            raise
        else:
            self.commits += 1
            self.events.append(('commit',))

    def exec_driver_sql(self, sql, *args, **kwargs):
        self.events.append(('driver', sql))
        if 'LOCK TABLE' in sql and self.known_on_lock is not None:
            self.known = set(self.known_on_lock)
        return Result()

    def execute(self, statement, parameters=None):
        sql = str(statement)
        self.events.append(('sql', sql))
        if 'GROUP BY game_id' in sql and 'HAVING count(*)>=10' in sql:
            assert parameters == {'season': SEASON}
            self.events.append(('coverage', tuple(sorted(self.known))))
            return Result(sorted(self.known))
        if 'SELECT DISTINCT player_id,player_name' in sql:
            return Result([(1000+i, f'Player {i}') for i in range(10)])
        if sql.startswith('SELECT nba_player_gamelogs.player_id'):
            return Result(self.previous)
        if sql.startswith('INSERT INTO nba_player_gamelogs'):
            self.stat_rows.extend(copy.deepcopy(parameters))
            if not self.suppress_new_coverage:
                for game_id in {row['game_id'] for row in parameters}:
                    rows = [row for row in parameters if row['game_id'] == game_id]
                    if len(rows) >= 10 and len({row['team_abbreviation'] for row in rows}) == 2:
                        self.known.add(game_id)
            return Result()
        if 'INSERT INTO public.nba_participation_versions' in sql:
            if self.fail_participation:
                raise RuntimeError('fixture participation failure')
            self.participation_rows.extend(copy.deepcopy(parameters))
            return Result()
        raise AssertionError(f'Unexpected database operation: {sql}')


def arguments(tmp_path, bodies, **changes):
    result = dict(season=SEASON, before=BEFORE,
                  schedule_sha256=digest(bodies[CROSSWALK_URLS[0]]),
                  missing_game_ids_sha256=recovery.game_ids_sha256([MISSING]),
                  max_games=1, archive_directory=tmp_path / 'archives')
    result |= changes
    if result.get('saved_sources') is not None and 'saved_sources_sha256' not in changes:
        result['saved_sources_sha256'] = hashlib.sha256(Path(result['saved_sources']).read_bytes()).hexdigest()
    return result


def saved_bundle(tmp_path, bodies, *, include_summary=True):
    urls = CROSSWALK_URLS + ([SUMMARY_URL] if include_summary else [])
    sources = [dict(url=url, retrieved_at='2026-10-23T12:00:00+00:00',
                    sha256=digest(bodies[url]), body=bodies[url]) for url in urls]
    path = tmp_path / 'saved-sources.json'
    path.write_text(json.dumps({'sources': sources}), encoding='utf-8')
    return path


def test_fingerprint_commits_unique_sorted_membership():
    ids = [KNOWN, MISSING, KNOWN]
    expected = hashlib.sha256(json.dumps(sorted(set(ids)), ensure_ascii=True,
                                        separators=(',', ':')).encode('utf-8')).hexdigest()
    assert recovery.game_ids_sha256(ids) == expected
    assert recovery.game_ids_sha256(reversed(ids)) == expected
    assert recovery.game_ids_sha256([]) == hashlib.sha256(b'[]').hexdigest()
    assert recovery.game_ids_sha256([MISSING]) != recovery.game_ids_sha256([KNOWN])


@pytest.mark.parametrize('failure', ['schedule_pin', 'membership_pin', 'game_cap',
                                      'unadmitted', 'invalid_date'])
def test_rejects_unreviewed_scope_before_summary_or_archive(tmp_path, monkeypatch, source_bodies, failure):
    bodies = dict(source_bodies)
    engine = RecordingEngine()
    changes = {}
    if failure == 'schedule_pin':
        changes['schedule_sha256'] = '0' * 64
    elif failure == 'membership_pin':
        changes['missing_game_ids_sha256'] = recovery.game_ids_sha256([KNOWN])
    elif failure == 'game_cap':
        engine.known = set()
        changes['missing_game_ids_sha256'] = recovery.game_ids_sha256([MISSING, KNOWN])
    elif failure == 'unadmitted':
        bodies[CROSSWALK_URLS[0]] = bodies[CROSSWALK_URLS[0]].replace(
            f'{MISSING},2026-10-20,1,2,101,102,both,1.0',
            f'{MISSING},2026-10-20,1,2,101,102,date_only,1.0')
    elif failure == 'invalid_date':
        bodies[CROSSWALK_URLS[0]] = bodies[CROSSWALK_URLS[0]].replace('2026-10-20', '0000-13-99')
    calls = install_sources(monkeypatch, bodies)
    with pytest.raises(ValueError):
        recovery.recover_history(engine, **arguments(tmp_path, bodies, apply=True, **changes))
    assert calls and set(calls) <= set(CROSSWALK_URLS)
    assert engine.begin_count == 0 and not engine.stat_rows and not engine.participation_rows
    assert not list((tmp_path / 'archives').glob('*.json'))


def test_default_plan_does_not_fetch_summaries_or_write_an_archive(tmp_path, monkeypatch, source_bodies):
    calls = install_sources(monkeypatch, source_bodies)
    engine = RecordingEngine()
    report = recovery.recover_history(engine, **arguments(tmp_path, source_bodies))
    assert calls == CROSSWALK_URLS
    assert all('/scoreboard' not in url for url in calls)
    assert report['status'] == 'planned' and report['applied'] is False
    assert report['games'] == 1 and report['rows'] == 0 and report['full_refresh'] is False
    assert report['season'] == SEASON and report['before'] == BEFORE.isoformat()
    assert engine.begin_count == 0 and not engine.stat_rows and not engine.participation_rows
    assert report['archive'] is None
    assert not list((tmp_path / 'archives').glob('*.json'))


def test_offline_saved_sources_are_reparsed_without_backdating(tmp_path, source_bodies):
    saved = saved_bundle(tmp_path, source_bodies)
    engine = RecordingEngine()
    started = datetime.now(timezone.utc)
    report = recovery.recover_history(engine, **arguments(
        tmp_path, source_bodies, saved_sources=saved, offline=True, apply=True))
    finished = datetime.now(timezone.utc)
    archive = json.loads(Path(report['archive']).read_text(encoding='utf-8'))
    assert report['status'] == 'applied' and report['games'] == 1
    assert Path(report['archive']) == saved
    assert not list((tmp_path / 'archives').glob('*.json'))
    assert engine.begin_count == engine.commits == 1
    assert len(engine.stat_rows) == 10
    assert all(source['retrieved_at'] == '2026-10-23T12:00:00+00:00'
               for source in archive['sources'])
    for row in engine.stat_rows:
        observed = row['source_observed_at']
        assert started <= observed <= finished
        assert row['source_provider'] == 'espn'
        assert row['source_sha256'] == digest(source_bodies[SUMMARY_URL])
        assert observed > datetime(2026, 10, 23, 12, tzinfo=timezone.utc)


@pytest.mark.parametrize('damage', ['missing_summary', 'body_hash', 'naive_time', 'future_time', 'unknown_url'])
def test_unusable_saved_sources_never_write_or_fall_back_to_network(tmp_path, source_bodies, damage):
    saved = saved_bundle(tmp_path, source_bodies, include_summary=damage != 'missing_summary')
    bundle = json.loads(saved.read_text(encoding='utf-8'))
    if damage == 'body_hash':
        bundle['sources'][0]['sha256'] = '0' * 64
    elif damage == 'naive_time':
        bundle['sources'][0]['retrieved_at'] = '2026-10-23T12:00:00'
    elif damage == 'future_time':
        bundle['sources'][0]['retrieved_at'] = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    elif damage == 'unknown_url':
        bundle['sources'][0]['url'] = f'{nba_espn.ESPN}/scoreboard?dates=20261020'
    saved.write_text(json.dumps(bundle), encoding='utf-8')
    engine = RecordingEngine()
    with pytest.raises(ValueError):
        recovery.recover_history(engine, **arguments(
            tmp_path, source_bodies, saved_sources=saved, offline=True, apply=True))
    assert engine.begin_count == 0 and not engine.stat_rows and not engine.participation_rows
    assert not list((tmp_path / 'archives').glob('*.json'))


def test_nonfinal_summary_cannot_be_archived_as_validated_or_applied(tmp_path, monkeypatch, source_bodies):
    bodies = dict(source_bodies)
    summary = json.loads(bodies[SUMMARY_URL])
    summary['header']['competitions'][0]['status']['type']['completed'] = False
    bodies[SUMMARY_URL] = json.dumps(summary)
    calls = install_sources(monkeypatch, bodies)
    engine = RecordingEngine()
    with pytest.raises(ValueError, match='final box score'):
        recovery.recover_history(engine, **arguments(tmp_path, bodies, apply=True))
    assert calls == CROSSWALK_URLS + [SUMMARY_URL]
    assert engine.begin_count == 0 and not engine.stat_rows
    assert not list((tmp_path / 'archives').glob('*.json'))


def test_apply_rechecks_membership_under_lock_before_calling_writer(tmp_path, monkeypatch, source_bodies):
    install_sources(monkeypatch, source_bodies)
    store = MagicMock()
    monkeypatch.setattr(recovery.nba_espn, 'store_rows', store)
    engine = RecordingEngine(known_on_lock=(KNOWN, MISSING))
    with pytest.raises(ValueError):
        recovery.recover_history(engine, **arguments(tmp_path, source_bodies, apply=True))
    store.assert_not_called()
    assert engine.begin_count == 1 and engine.rollbacks == 1 and engine.commits == 0
    assert any(event[0] == 'driver' and 'LOCK TABLE' in event[1] for event in engine.events)


def test_apply_uses_existing_stat_and_participation_writer_and_verifies_before_commit(
        tmp_path, monkeypatch, source_bodies):
    calls = install_sources(monkeypatch, source_bodies)
    engine = RecordingEngine()
    report = recovery.recover_history(engine, **arguments(tmp_path, source_bodies, apply=True))
    assert report['status'] == 'applied' and report['applied'] is True
    assert calls == CROSSWALK_URLS + [SUMMARY_URL]
    assert all('/scoreboard' not in url for url in calls)
    assert report['games'] == 1 and report['rows'] == 10 and report['full_refresh'] is False
    assert engine.begin_count == engine.commits == 1 and engine.rollbacks == 0
    assert len(engine.stat_rows) == len(engine.participation_rows) == 10
    assert {row['game_id'] for row in engine.stat_rows} == {MISSING}
    assert engine.stat_rows[0]['points'] == 0
    assert engine.known == {KNOWN, MISSING}
    archive = json.loads(Path(report['archive']).read_text(encoding='utf-8'))
    assert [source['url'] for source in archive['sources']] == calls
    assert all(source['sha256'] == digest(source['body']) for source in archive['sources'])
    assert archive['report']['status'] == 'validated'
    events = engine.events
    lock = next(i for i, event in enumerate(events) if event[0] == 'driver' and 'LOCK TABLE' in event[1])
    insert = next(i for i, event in enumerate(events)
                  if event[0] == 'sql' and event[1].startswith('INSERT INTO nba_player_gamelogs'))
    participation = next(i for i, event in enumerate(events)
                         if event[0] == 'sql' and 'INSERT INTO public.nba_participation_versions' in event[1])
    final_coverage = max(i for i, event in enumerate(events) if event[0] == 'coverage')
    commit = events.index(('commit',))
    assert lock < insert < participation < final_coverage < commit


@pytest.mark.parametrize('failure', ['participant_removed', 'participation_write', 'still_incomplete'])
def test_apply_rolls_back_the_whole_batch_when_existing_guards_fail(
        tmp_path, monkeypatch, source_bodies, failure):
    install_sources(monkeypatch, source_bodies)
    engine = RecordingEngine(
        previous=[(9999, MISSING)] if failure == 'participant_removed' else (),
        fail_participation=failure == 'participation_write',
        suppress_new_coverage=failure == 'still_incomplete')
    expected = RuntimeError if failure == 'participation_write' else ValueError
    with pytest.raises(expected):
        recovery.recover_history(engine, **arguments(tmp_path, source_bodies, apply=True))
    assert engine.begin_count == engine.rollbacks == 1 and engine.commits == 0
    assert engine.known == {KNOWN} and engine.stat_rows == engine.participation_rows == []
    inserts = [event for event in engine.events
               if event[0] == 'sql' and event[1].startswith('INSERT INTO nba_player_gamelogs')]
    assert bool(inserts) is (failure != 'participant_removed')


def test_apply_rejects_non_postgresql_database_without_mutation(tmp_path, source_bodies):
    saved = saved_bundle(tmp_path, source_bodies)
    engine = RecordingEngine(dialect='sqlite')
    with pytest.raises(ValueError):
        recovery.recover_history(engine, **arguments(
            tmp_path, source_bodies, saved_sources=saved, offline=True, apply=True))
    assert engine.begin_count == 0 and not engine.stat_rows and not engine.participation_rows


@pytest.mark.parametrize('bad_cap', [0, 501, True])
def test_invalid_absolute_game_cap_is_rejected_before_source_or_database_access(
        tmp_path, monkeypatch, source_bodies, bad_cap):
    calls = install_sources(monkeypatch, source_bodies)
    engine = RecordingEngine()
    with pytest.raises(ValueError):
        recovery.recover_history(engine, **arguments(tmp_path, source_bodies, max_games=bad_cap))
    assert calls == [] and engine.events == []


def test_streamed_source_byte_limit_stops_before_database_access(tmp_path, monkeypatch, source_bodies):
    calls = install_sources(monkeypatch, source_bodies)
    monkeypatch.setattr(recovery, 'MAX_SOURCE_BYTES', len(source_bodies[CROSSWALK_URLS[0]].encode()) - 1)
    engine = RecordingEngine()
    with pytest.raises(ValueError, match='byte limit'):
        recovery.recover_history(engine, **arguments(tmp_path, source_bodies))
    assert calls == CROSSWALK_URLS[:1] and engine.events == []
    assert not list((tmp_path / 'archives').glob('*.json'))


def test_total_byte_limit_admits_the_maximum_reviewed_game_count():
    # Measured 2026-12-20: 410 real summaries were 180.2 MiB; the package adds 14%.
    assert recovery.MAX_GAMES * (180.3 / 410) * 1.14 * 1024 * 1024 < recovery.MAX_TOTAL_BYTES


def test_total_source_byte_limit_is_enforced_between_crosswalks(tmp_path, monkeypatch, source_bodies):
    calls = install_sources(monkeypatch, source_bodies)
    cap = sum(len(source_bodies[url].encode()) for url in CROSSWALK_URLS[:2]) - 1
    monkeypatch.setattr(recovery, 'MAX_TOTAL_BYTES', cap)
    engine = RecordingEngine()
    with pytest.raises(ValueError, match='byte limit'):
        recovery.recover_history(engine, **arguments(tmp_path, source_bodies))
    assert calls == CROSSWALK_URLS[:2] and engine.events == []


def test_elapsed_source_limit_prevents_a_request_after_deadline(tmp_path, monkeypatch, source_bodies):
    calls = install_sources(monkeypatch, source_bodies)
    clock_calls = []

    def elapsed():
        clock_calls.append(None)
        return 0 if len(clock_calls) == 1 else 1201

    monkeypatch.setattr(recovery.time, 'monotonic', elapsed)
    engine = RecordingEngine()
    with pytest.raises(ValueError, match='time limit'):
        recovery.recover_history(engine, **arguments(tmp_path, source_bodies))
    assert calls == [] and engine.events == []


def test_redirect_cannot_move_a_source_to_an_unapproved_host(tmp_path, monkeypatch, source_bodies):
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(302, headers={'location': 'https://unapproved.invalid/source.csv'})

    monkeypatch.setattr(recovery.httpx, 'Client',
                        lambda **kwargs: HTTPX_CLIENT(transport=httpx.MockTransport(handler), **kwargs))
    engine = RecordingEngine()
    with pytest.raises(ValueError, match='destination rejected'):
        recovery.recover_history(engine, **arguments(tmp_path, source_bodies))
    assert calls == CROSSWALK_URLS[:1] and engine.events == []


def test_second_invalid_final_prevents_publication_of_first_valid_game(tmp_path, monkeypatch, source_bodies):
    bodies = dict(source_bodies)
    second_url = f'{nba_espn.ESPN}/summary?event=124'
    summary = json.loads(bodies[second_url])
    summary['header']['competitions'][0]['status']['type']['completed'] = False
    bodies[second_url] = json.dumps(summary)
    calls = install_sources(monkeypatch, bodies)
    engine = RecordingEngine(known=())
    with pytest.raises(ValueError, match='final box score'):
        recovery.recover_history(engine, **arguments(
            tmp_path, bodies, apply=True, max_games=2,
            missing_game_ids_sha256=recovery.game_ids_sha256([MISSING, KNOWN])))
    assert calls == CROSSWALK_URLS + [SUMMARY_URL, second_url]
    assert engine.begin_count == 0 and not engine.stat_rows and not engine.participation_rows
    assert not list((tmp_path / 'archives').glob('*.json'))


def test_empty_membership_plan_does_not_claim_refresh_success(tmp_path, monkeypatch, source_bodies):
    calls = install_sources(monkeypatch, source_bodies)
    engine = RecordingEngine(known=(KNOWN, MISSING))
    report = recovery.recover_history(engine, **arguments(
        tmp_path, source_bodies, missing_game_ids_sha256=recovery.game_ids_sha256([])))
    assert report['status'] == 'planned' and report['applied'] is False
    assert report['games'] == report['rows'] == 0
    assert report['full_refresh'] is False and report['archive'] is None
    assert calls == CROSSWALK_URLS and engine.begin_count == 0


@pytest.mark.parametrize('invalid_pin', ['missing', 'mismatch', 'offline_without_package', 'pin_without_package'])
def test_saved_package_requires_its_exact_companion_pin_before_any_io(
        tmp_path, monkeypatch, source_bodies, invalid_pin):
    calls = install_sources(monkeypatch, source_bodies)
    engine = RecordingEngine()
    changes = dict(offline=True, apply=True)
    if invalid_pin in ('missing', 'mismatch'):
        changes['saved_sources'] = saved_bundle(tmp_path, source_bodies)
        changes['saved_sources_sha256'] = None if invalid_pin == 'missing' else '0' * 64
    elif invalid_pin == 'pin_without_package':
        changes['offline'] = False
        changes['saved_sources_sha256'] = '0' * 64
    with pytest.raises(ValueError):
        recovery.recover_history(engine, **arguments(tmp_path, source_bodies, **changes))
    assert calls == [] and engine.events == []
    assert not list((tmp_path / 'archives').glob('*.json'))


def test_supplied_source_package_cannot_implicitly_fetch_a_missing_final(
        tmp_path, monkeypatch, source_bodies):
    saved = saved_bundle(tmp_path, source_bodies, include_summary=False)
    calls = install_sources(monkeypatch, source_bodies)
    engine = RecordingEngine()
    with pytest.raises(ValueError):
        recovery.recover_history(engine, **arguments(
            tmp_path, source_bodies, saved_sources=saved, offline=False, apply=True))
    assert calls == [] and engine.begin_count == 0
    assert not engine.stat_rows and not engine.participation_rows
    assert not list((tmp_path / 'archives').glob('*.json'))


@pytest.mark.parametrize('invalid_argument', ['invalid_before', 'offline_without_package'])
def test_cli_rejects_invalid_arguments_without_echoing_input_or_importing_database_config(
        monkeypatch, capsys, invalid_argument):
    marker = 'PRIVATE_CLI_MARKER:https://example.invalid/token=fixture'
    argv = ['nba-history-recovery', '--season', str(SEASON), '--before', BEFORE.isoformat(),
            '--schedule-sha256', 'a' * 64, '--missing-game-ids-sha256', 'b' * 64,
            '--max-games', '1']
    if invalid_argument == 'invalid_before':
        argv[argv.index('--before') + 1] = marker
    else:
        argv.append('--offline')
    monkeypatch.setattr(sys, 'argv', argv)
    original_import = builtins.__import__
    database_imports = []

    def prohibit_database_import(name, *args, **kwargs):
        if name == 'sportsbet.db.connection':
            database_imports.append(name)
            raise AssertionError('Invalid CLI arguments must not import database configuration')
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, '__import__', prohibit_database_import)
    with pytest.raises(SystemExit) as raised:
        recovery.main()
    assert str(raised.value) == 'NBA history recovery failed (ValueError)'
    assert raised.value.__suppress_context__ is True
    captured = capsys.readouterr()
    assert captured.out == ''
    assert json.loads(captured.err) == {
        'schema_version': 1, 'diagnostic_kind': 'operation_failure',
        'operation': 'nba_history_recovery',
        'stage': 'arguments' if invalid_argument == 'invalid_before' else 'scope',
        'error_type': 'ValueError',
    }
    assert marker not in captured.err
    assert marker not in str(raised.value)
    assert 'Traceback' not in str(raised.value)
    assert database_imports == []


def test_deadline_is_checked_between_tiny_transport_chunks(tmp_path, monkeypatch, source_bodies):
    clock = {'now': 0}
    consumed = []
    closed = []
    calls = []

    class SlowChunks(httpx.SyncByteStream):
        def __iter__(self):
            consumed.append('first')
            yield b'x'
            clock['now'] = 1201
            consumed.append('second')
            yield b'y'
            raise AssertionError('Deadline must stop the stream before another chunk is requested')

        def close(self):
            closed.append(True)

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, stream=SlowChunks())

    monkeypatch.setattr(recovery.time, 'monotonic', lambda: clock['now'])
    monkeypatch.setattr(recovery.httpx, 'Client',
                        lambda **kwargs: HTTPX_CLIENT(transport=httpx.MockTransport(handler), **kwargs))
    engine = RecordingEngine()
    with pytest.raises(ValueError, match='time limit'):
        recovery.recover_history(engine, **arguments(tmp_path, source_bodies))
    assert consumed == ['first', 'second'] and closed
    assert calls == CROSSWALK_URLS[:1] and engine.events == []
    assert not list((tmp_path / 'archives').glob('*.json'))


def test_saved_package_must_be_a_regular_file(tmp_path, monkeypatch, source_bodies):
    directory = tmp_path / 'source-directory'
    directory.mkdir()
    calls = install_sources(monkeypatch, source_bodies)
    engine = RecordingEngine()
    with pytest.raises(ValueError):
        recovery.recover_history(engine, **arguments(
            tmp_path, source_bodies, saved_sources=directory, saved_sources_sha256='0' * 64,
            offline=True, apply=True))
    assert calls == [] and engine.events == []


def test_oversized_saved_package_is_rejected_from_stat_before_reading_it(
        tmp_path, monkeypatch, source_bodies):
    saved = saved_bundle(tmp_path, source_bodies)
    args = arguments(tmp_path, source_bodies, saved_sources=saved, offline=True, apply=True)
    monkeypatch.setattr(recovery, 'MAX_TOTAL_BYTES', saved.stat().st_size - 1)
    original_open = Path.open

    def prohibit_package_read(path, *args, **kwargs):
        if path == saved:
            raise AssertionError('An oversized package must be rejected before reading its contents')
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'open', prohibit_package_read)
    calls = install_sources(monkeypatch, source_bodies)
    engine = RecordingEngine()
    with pytest.raises(ValueError):
        recovery.recover_history(engine, **args)
    assert calls == [] and engine.events == []


def private_database_failure():
    error = OperationalError('SELECT PRIVATE_SQL', {'token': 'PRIVATE_PARAMETER'},
                             QueryCanceled('postgres://PRIVATE_CREDENTIAL/source?PRIVATE_BODY'))
    error.add_note('PRIVATE_NOTE')
    return error


def assert_safe_recovery_failure(captured, stage):
    assert captured.out == ''
    assert json.loads(captured.err) == {
        'schema_version': 1, 'diagnostic_kind': 'operation_failure',
        'operation': 'nba_history_recovery', 'stage': stage,
        'error_type': 'OperationalError', 'sqlstate': '57014',
    }
    assert 'PRIVATE_' not in captured.err and 'Traceback' not in captured.err


@pytest.mark.parametrize('phase', ['history_read', 'transaction_open', 'transaction_settings',
                                  'history_lock', 'membership_recheck', 'history_write',
                                  'closure_check', 'commit'])
def test_database_failure_reports_exact_phase_without_retries_or_private_text(
        tmp_path, monkeypatch, source_bodies, capsys, phase):
    failure = private_database_failure()

    class FailingEngine(RecordingEngine):
        coverage_reads = 0

        @contextmanager
        def connect(self):
            if phase == 'history_read':
                raise failure
            with super().connect() as conn:
                yield conn

        @contextmanager
        def begin(self):
            if phase == 'transaction_open':
                raise failure
            with super().begin() as conn:
                yield conn
            if phase == 'commit':
                # A lost acknowledgement can surface after storage committed.
                raise failure

        def exec_driver_sql(self, sql, *args, **kwargs):
            if (phase == 'transaction_settings' and sql.startswith('SET LOCAL')
                    or phase == 'history_lock' and sql.startswith('LOCK TABLE')):
                raise failure
            return super().exec_driver_sql(sql, *args, **kwargs)

        def execute(self, statement, parameters=None):
            sql = str(statement)
            if 'GROUP BY game_id' in sql:
                self.coverage_reads += 1
                if (phase == 'membership_recheck' and self.coverage_reads == 2
                        or phase == 'closure_check' and self.coverage_reads == 3):
                    raise failure
            if phase == 'history_write' and sql.startswith('INSERT INTO nba_player_gamelogs'):
                raise failure
            return super().execute(statement, parameters)

    calls = install_sources(monkeypatch, source_bodies)
    saved = saved_bundle(tmp_path, source_bodies)
    engine = FailingEngine()
    with pytest.raises(OperationalError) as raised:
        recovery.recover_history(engine, **arguments(
            tmp_path, source_bodies, saved_sources=saved, offline=True, apply=True))
    assert raised.value is failure
    assert_safe_recovery_failure(capsys.readouterr(), phase)
    assert calls == [] and engine.begin_count <= 1
    if phase == 'commit':
        assert engine.commits == 1 and len(engine.stat_rows) == 10
    else:
        assert engine.commits == 0


def test_postcommit_source_cleanup_failure_cannot_return_a_success_report(
        tmp_path, monkeypatch, source_bodies, capsys):
    failure = private_database_failure()
    closed = []
    original_close = recovery._Sources.close

    def fail_close(sources):
        closed.append(True)
        original_close(sources)
        raise failure

    monkeypatch.setattr(recovery._Sources, 'close', fail_close)
    calls = install_sources(monkeypatch, source_bodies)
    saved = saved_bundle(tmp_path, source_bodies)
    engine = RecordingEngine()
    with pytest.raises(OperationalError) as raised:
        recovery.recover_history(engine, **arguments(
            tmp_path, source_bodies, saved_sources=saved, offline=True, apply=True))
    assert raised.value is failure
    assert closed == [True] and calls == []
    assert engine.commits == 1 and len(engine.stat_rows) == 10
    assert_safe_recovery_failure(capsys.readouterr(), 'source_close')


def test_cli_postcommit_engine_cleanup_keeps_original_result_and_fails_safely(
        tmp_path, monkeypatch, source_bodies, capsys):
    failure = private_database_failure()
    engine = RecordingEngine()
    engine.dispose = MagicMock(side_effect=failure)
    monkeypatch.setitem(sys.modules, 'sportsbet.db.connection',
                        SimpleNamespace(get_sync_engine=lambda: engine))
    saved = saved_bundle(tmp_path, source_bodies)
    args = arguments(tmp_path, source_bodies, saved_sources=saved, offline=True, apply=True)
    monkeypatch.setattr(sys, 'argv', ['nba-history-recovery', '--season', str(SEASON),
        '--before', BEFORE.isoformat(), '--schedule-sha256', args['schedule_sha256'],
        '--missing-game-ids-sha256', args['missing_game_ids_sha256'], '--max-games', '1',
        '--saved-sources', str(saved), '--saved-sources-sha256', args['saved_sources_sha256'],
        '--offline', '--apply'])
    calls = install_sources(monkeypatch, source_bodies)
    with pytest.raises(SystemExit) as raised:
        recovery.main()
    assert str(raised.value) == 'NBA history recovery cleanup failed (OperationalError)'
    assert raised.value.__suppress_context__ is True
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report['applied'] is True and report['rows'] == 10
    assert engine.commits == 1 and calls == []
    engine.dispose.assert_called_once_with()
    assert_safe_recovery_failure(SimpleNamespace(out='', err=captured.err), 'engine_close')
    assert 'PRIVATE_' not in captured.out + str(raised.value)
