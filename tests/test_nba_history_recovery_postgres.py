"""Pinned offline repair against disposable PostgreSQL, including real rollback.

All source bytes are synthetic and local. An explicitly configured disposable
test database must be reachable; this file never selects a production DB.
"""
import copy
from datetime import date, datetime, timezone
import hashlib
import json
import os
import uuid
from unittest.mock import MagicMock

import httpx
import pytest
import requests
import sqlalchemy as sa

from sportsbet.db.models import NBAPlayerGameLog
from sportsbet.ingestion import nba_espn
from sportsbet.ingestion import nba_history_recovery as recovery
from sportsbet.ingestion.provenance import stat_row_sha256


@pytest.fixture(autouse=True)
def prohibit_provider_calls(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('Provider access is forbidden in PostgreSQL recovery tests')
    monkeypatch.setattr(httpx.Client, 'send', forbidden)
    monkeypatch.setattr(requests.sessions.Session, 'request', forbidden)


@pytest.fixture
def recovery_pg_engine():
    engine = _open_test_engine()
    try:
        yield engine
    finally:
        engine.dispose()


def _open_test_engine():
    url = os.environ.get('SPORTSBET_TEST_DATABASE_URL')
    if not url:
        pytest.skip('SPORTSBET_TEST_DATABASE_URL not set')
    engine = None
    try:
        engine = sa.create_engine(url, connect_args={'connect_timeout': 3})
        with engine.connect():
            pass
    except Exception as exc:
        if engine is not None:
            engine.dispose()
        pytest.fail(f'Configured test PostgreSQL unavailable ({type(exc).__name__})', pytrace=False)
    return engine


def test_unconfigured_postgres_skips_without_selecting_another_database(monkeypatch):
    monkeypatch.delenv('SPORTSBET_TEST_DATABASE_URL', raising=False)
    factory = MagicMock(side_effect=AssertionError('No database may be selected'))
    monkeypatch.setattr(sa, 'create_engine', factory)
    with pytest.raises(pytest.skip.Exception, match='SPORTSBET_TEST_DATABASE_URL not set'):
        _open_test_engine()
    factory.assert_not_called()


def test_configured_unreachable_postgres_fails_instead_of_skipping(monkeypatch):
    monkeypatch.setenv('SPORTSBET_TEST_DATABASE_URL', 'postgresql+psycopg://test-only/recovery')
    engine = MagicMock()
    engine.connect.side_effect = RuntimeError('PRIVATE_CONNECTION_DETAILS')
    monkeypatch.setattr(sa, 'create_engine', MagicMock(return_value=engine))
    with pytest.raises(pytest.fail.Exception) as caught:
        _open_test_engine()
    assert str(caught.value) == 'Configured test PostgreSQL unavailable (RuntimeError)'
    engine.dispose.assert_called_once_with()


@pytest.fixture
def repair_case(recovery_pg_engine, tmp_path):
    pg_engine = recovery_pg_engine
    # Canonical, generated test identities do not collide with any retained rows.
    while True:
        game = f'00225{uuid.uuid4().int % 100000:05d}'
        with pg_engine.connect() as conn:
            exists = conn.execute(sa.text('SELECT count(*) FROM nba_player_gamelogs WHERE game_id=:game'),
                                  {'game': game}).scalar_one()
        if not exists:
            break
    event = str(uuid.uuid4().int % 10**15 + 1)
    base = 1_000_000_000 + uuid.uuid4().int % 100_000_000
    players = {str(i + 1): {'nba_player_id': str(base + i), 'nba_player_name': f'Recovery fixture {i}'}
               for i in range(10)}
    teams = {'13': {'nba_team_id': '1610612747', 'nba_team_abbreviation': 'LAL'},
             '2': {'nba_team_id': '1610612738', 'nba_team_abbreviation': 'BOS'}}
    identity = dict(espn_game_id=event, nba_game_id=game, game_date='2026-01-28',
                    home_espn_team_id='13', away_espn_team_id='2',
                    nba_home_team_id='1610612747', nba_away_team_id='1610612738')
    keys = ['minutes', 'points', 'rebounds', 'assists', 'steals', 'blocks',
            'threePointFieldGoalsMade-threePointFieldGoalsAttempted']
    boxes = []
    for offset, team in ((0, '13'), (5, '2')):
        athletes = [dict(athlete={'id': str(i + 1), 'displayName': f'Recovery fixture {i}'},
                         didNotPlay=False, stats=['28:30', '0', '6', '3', '0', '0', '0-1'])
                    for i in range(offset, offset + 5)]
        boxes.append(dict(team={'id': team}, statistics=[dict(keys=keys, athletes=athletes)]))
    summary = dict(header=dict(id=event, season={'year': 2026, 'type': 2}, competitions=[dict(
        date='2026-01-29T00:00Z', status={'type': {'completed': True}},
        competitors=[{'id': '13', 'homeAway': 'home'}, {'id': '2', 'homeAway': 'away'}])]),
        boxscore={'players': boxes})
    bodies = {
        'schedule': ('season,espn_game_id,nba_game_id,game_date,home_espn_team_id,away_espn_team_id,'
                     'nba_home_team_id,nba_away_team_id,match_method,match_confidence\n'
                     f'2026,{event},{game},2026-01-28,13,2,1610612747,1610612738,both,1\n'),
        'player': ('season,espn_athlete_id,nba_player_id,nba_player_name,match_method,match_confidence\n'
                   + ''.join(f"2026,{key},{row['nba_player_id']},{row['nba_player_name']},exact_name,1\n"
                             for key, row in players.items())),
        'team': ('season,espn_team_id,nba_team_id,nba_team_abbreviation,match_method,match_confidence\n'
                 '2026,13,1610612747,LAL,exact_name,1\n2026,2,1610612738,BOS,exact_name,1\n'),
    }
    observed = datetime(2026, 2, 1, tzinfo=timezone.utc)
    sources = []
    for kind, body in bodies.items():
        sources.append(dict(url=f'{nba_espn.CROSSWALKS}/nba_{kind}_crosswalk_2026.csv',
                            retrieved_at=observed.isoformat(), body=body,
                            sha256=hashlib.sha256(body.encode()).hexdigest()))
    body = json.dumps(summary)
    digest = hashlib.sha256(body.encode()).hexdigest()
    sources.append(dict(url=f'{nba_espn.ESPN}/summary?event={event}', retrieved_at=observed.isoformat(),
                        body=body, sha256=digest))
    package = tmp_path / 'sources.json'
    package.write_text(json.dumps({'sources': sources}), encoding='utf-8')
    rows = nba_espn.parse_game(copy.deepcopy(summary), 2025, identity, players, teams, digest, observed)
    kwargs = dict(season=2025, before=date(2026, 2, 1),
                  schedule_sha256=sources[0]['sha256'], missing_game_ids_sha256=recovery.game_ids_sha256([game]),
                  max_games=1, saved_sources=package, saved_sources_sha256=hashlib.sha256(package.read_bytes()).hexdigest(),
                  offline=True, apply=True,
                  archive_directory=tmp_path / 'archives')
    try:
        yield pg_engine, game, rows, kwargs
    finally:
        with pg_engine.begin() as conn:
            conn.execute(sa.text('DELETE FROM nba_participation_versions WHERE game_id=:game'), {'game': game})
            conn.execute(sa.text('DELETE FROM nba_player_gamelogs WHERE game_id=:game'), {'game': game})


def _counts(engine, game):
    with engine.connect() as conn:
        return tuple(conn.execute(sa.text(f'SELECT count(*) FROM {table} WHERE game_id=:game'),
                                  {'game': game}).scalar_one()
                     for table in ('nba_player_gamelogs', 'nba_participation_versions'))


def test_recovery_commits_complete_history_with_official_precedence_and_current_observation(repair_case):
    engine, game, rows, kwargs = repair_case
    official = rows[0] | dict(points=27, source_provider='nba', source_sha256='b' * 64)
    official['source_record_sha256'] = stat_row_sha256('nba', official)
    with engine.begin() as conn:
        conn.execute(sa.insert(NBAPlayerGameLog.__table__), official)
    started = datetime.now(timezone.utc)

    report = recovery.recover_history(engine, **kwargs)

    assert report['status'] == 'applied' and report['games'] == 1 and report['rows'] == 10
    assert report['full_refresh'] is False
    assert _counts(engine, game) == (10, 9)
    with engine.connect() as conn:
        current = conn.execute(sa.select(NBAPlayerGameLog.__table__).where(
            NBAPlayerGameLog.game_id == game)).mappings().all()
        retained = next(row for row in current if row['player_id'] == official['player_id'])
        assert (retained['points'], retained['source_provider'], retained['source_observed_at']) == (
            27, 'nba', official['source_observed_at'])
        assert all(row['source_observed_at'] >= started for row in current if row['source_provider'] == 'espn')
        assert game in recovery._known_games(conn, 2025)


def test_recovery_rejects_committed_membership_race_before_protected_writer(repair_case, monkeypatch):
    engine, game, rows, kwargs = repair_case
    original = nba_espn.parse_game
    concurrent = [row | dict(source_provider='nba', source_sha256='c' * 64) for row in rows]

    def another_refresh_commits(*args, **options):
        parsed = original(*args, **options)
        with engine.begin() as conn:
            conn.execute(sa.insert(NBAPlayerGameLog.__table__), concurrent)
        return parsed

    monkeypatch.setattr(nba_espn, 'parse_game', another_refresh_commits)
    writer = MagicMock(wraps=nba_espn.store_rows)
    monkeypatch.setattr(nba_espn, 'store_rows', writer)
    with pytest.raises(ValueError, match='history changed'):
        recovery.recover_history(engine, **kwargs)

    writer.assert_not_called()
    assert _counts(engine, game) == (10, 0)
    with engine.connect() as conn:
        assert conn.execute(sa.text('SELECT DISTINCT source_provider FROM nba_player_gamelogs '
                                    'WHERE game_id=:game'), {'game': game}).scalars().all() == ['nba']


def test_recovery_preserves_existing_participant_removal_guard(repair_case):
    engine, game, rows, kwargs = repair_case
    previous = rows[0] | dict(player_id=rows[-1]['player_id'] + 1)
    previous['source_record_sha256'] = stat_row_sha256('nba', previous)
    with engine.begin() as conn:
        conn.execute(sa.insert(NBAPlayerGameLog.__table__), previous)

    with pytest.raises(ValueError, match='reconciliation required'):
        recovery.recover_history(engine, **kwargs)

    assert _counts(engine, game) == (1, 0)
    with engine.connect() as conn:
        assert conn.execute(sa.text('SELECT player_id,source_record_sha256 FROM nba_player_gamelogs '
                                    'WHERE game_id=:game'), {'game': game}).one() == (
            previous['player_id'], previous['source_record_sha256'])


@pytest.mark.parametrize('failure', ['participation', 'coverage'])
def test_recovery_rolls_back_stats_and_versions_on_apply_failure(repair_case, monkeypatch, failure):
    engine, game, rows, kwargs = repair_case
    if failure == 'participation':
        original = nba_espn.store_participation

        def fail_after_versions(conn, prepared):
            original(conn, prepared)
            lock = conn.execute(sa.text("SELECT mode FROM pg_locks WHERE pid=pg_backend_pid() "
                                        "AND relation='nba_player_gamelogs'::regclass "
                                        "AND mode='ShareRowExclusiveLock' AND granted")).scalar_one()
            assert lock == 'ShareRowExclusiveLock'
            raise RuntimeError('Synthetic post-participation failure')

        monkeypatch.setattr(nba_espn, 'store_participation', fail_after_versions)
        error, message = RuntimeError, 'Synthetic post-participation'
    else:
        original = nba_espn.store_rows

        def incomplete_write(bound_engine, prepared):
            original(bound_engine, prepared)
            with bound_engine.begin() as conn:
                conn.execute(sa.text('DELETE FROM nba_player_gamelogs WHERE game_id=:game AND player_id=:player'),
                             {'game': game, 'player': rows[0]['player_id']})

        monkeypatch.setattr(nba_espn, 'store_rows', incomplete_write)
        error, message = ValueError, 'incomplete history'

    with pytest.raises(error, match=message):
        recovery.recover_history(engine, **kwargs)

    # The existing stat writer and participation writer must share the outer
    # transaction: neither table may retain a partial recovery after failure.
    assert _counts(engine, game) == (0, 0)
