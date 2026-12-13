from datetime import datetime
import json
from unittest.mock import MagicMock, patch

import pandas as pd
import polars as pl
import pytest
from sqlalchemy.exc import OperationalError

from sportsbet.ingestion.player_stats import ingest_player_stats_seasons
from sportsbet.ingestion.provenance import stat_row_sha256


def test_nfl_ingestion_attaches_reproducible_source_and_record_evidence():
    data=pl.DataFrame([dict(player_id='gsis-1',player_display_name='Player',recent_team='BUF',
        season=2026,week=1,season_type='REG',passing_yards=251,rushing_yards=3,
        receiving_yards=18,receptions=2)])
    captured=[]
    def capture(frame,name,*args,**kwargs):
        captured.append(frame.copy())
    engine=MagicMock()
    with patch('sportsbet.ingestion.player_stats.nfl.load_player_stats',return_value=data), \
         patch.object(pd.DataFrame,'to_sql',capture):
        ingest_player_stats_seasons([2026],engine)
    frame,=captured;row=frame.iloc[0].to_dict()
    assert row['source_provider']=='nflverse'
    assert len(row['source_sha256'])==64
    assert row['source_record_sha256']==stat_row_sha256('nfl',row)
    observed=row['source_observed_at']
    assert isinstance(observed,datetime) and observed.tzinfo is not None and observed.utcoffset() is not None


def test_nfl_ingestion_preserves_unavailable_tracked_stat_as_null():
    data=pl.DataFrame([dict(player_id='gsis-1',player_display_name='Player',team='BUF',
        season=2026,week=1,season_type='REG',passing_yards=251)])
    captured=[]
    engine=MagicMock()
    with patch('sportsbet.ingestion.player_stats.nfl.load_player_stats',return_value=data), \
         patch.object(pd.DataFrame,'to_sql',lambda frame,*args,**kwargs: captured.append(frame.copy())):
        ingest_player_stats_seasons([2026],engine)
    row=captured[0].iloc[0].to_dict()
    assert pd.isna(row['rushing_yards']) and pd.isna(row['receiving_yards'])
    assert pd.isna(row['receptions'])
    assert row['source_record_sha256']==stat_row_sha256('nfl',row)


@pytest.mark.parametrize('failure_point,expected_stage,failed_events',[
    ('source','source',['source']),
    ('begin','transaction',['source','begin']),
    ('enter','transaction',['source','begin','enter']),
    ('write','write',['source','begin','enter','write','rollback']),
    ('schedule_context','schedule_context',
     ['source','begin','enter','write','schedule_context','rollback']),
    ('commit','commit',['source','begin','enter','write','schedule_context','commit']),
])
def test_nfl_ingestion_failure_is_redacted_without_retry_or_undoing_prior_season(
        monkeypatch,capsys,failure_point,expected_stage,failed_events):
    from sportsbet.ingestion import player_stats as module

    cause=RuntimeError('postgresql://worker:private-player-key@private-player.invalid/data')
    cause.sqlstate='57014'
    failure=OperationalError('SELECT PRIVATE_PLAYER_SQL',{'private_parameter':'private-player-key'},cause)
    events=[]
    rolled_back=[]
    seasons=iter([2025,2026,2027])

    def record(point,season):
        events.append((season,point))
        if season==2026 and point==failure_point:
            raise failure

    class Transaction:
        def __init__(self,season):
            self.season=season

        def __enter__(self):
            record('enter',self.season)
            return self

        def execute(self,statement,parameters):
            assert parameters=={'season':self.season}
            record('schedule_context',self.season)

        def __exit__(self,error_type,error,traceback):
            if error is not None:
                rolled_back.append(error)
                record('rollback',self.season)
            else:
                record('commit',self.season)
                record('committed',self.season)
            return False

    class Engine:
        def begin(self):
            season=next(seasons)
            record('begin',season)
            return Transaction(season)

    def source(requested_seasons):
        season,=requested_seasons
        record('source',season)
        return pl.DataFrame([dict(player_id='test-player',team='BUF',season=season,
            week=1,season_type='REG',passing_yards=251,rushing_yards=3,
            receiving_yards=18,receptions=2)])

    def write(frame,name,connection,**options):
        assert name=='player_stats'
        assert options['if_exists']=='append' and options['index'] is False
        assert list(frame['season'])==[connection.season]
        assert callable(options['method'])
        record('write',connection.season)

    monkeypatch.setattr(module.nfl,'load_player_stats',source)
    monkeypatch.setattr(pd.DataFrame,'to_sql',write)
    with pytest.raises(OperationalError) as caught:
        module.ingest_player_stats_seasons([2025,2026,2027],Engine())

    assert caught.value is failure
    assert [point for season,point in events if season==2025]==[
        'source','begin','enter','write','schedule_context','commit','committed']
    assert [point for season,point in events if season==2026]==failed_events
    assert not any(season==2027 for season,_ in events)
    assert rolled_back==([failure] if failure_point in ('write','schedule_context') else [])
    output=capsys.readouterr()
    assert json.loads(output.err)=={
        'schema_version':1,'diagnostic_kind':'operation_failure',
        'operation':'nfl_player_stats','stage':expected_stage,
        'error_type':'OperationalError','sqlstate':'57014'}
    for secret in ('PRIVATE_PLAYER_SQL','private_parameter','private-player-key','private-player.invalid'):
        assert secret not in output.out+output.err


def test_nfl_ingestion_diagnostic_emitter_failure_preserves_original_exception(monkeypatch):
    from sportsbet.ingestion import player_stats as module

    data=pl.DataFrame([dict(player_id='test-player',team='BUF',season=2026,week=1)])
    failure=RuntimeError('synthetic-write-failure')
    engine=MagicMock()
    engine.begin.side_effect=failure
    monkeypatch.setattr(module.nfl,'load_player_stats',lambda seasons:data)
    # The production emitter is best effort even when its output stream fails.
    monkeypatch.setattr('sportsbet.diagnostics.sys.stderr.write',
        MagicMock(side_effect=OSError('synthetic-unavailable-stderr')))
    with pytest.raises(RuntimeError) as caught:
        module.ingest_player_stats_seasons([2026],engine)
    assert caught.value is failure
    engine.begin.assert_called_once()
