from datetime import date
import json
import sys
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.exc import OperationalError

from sportsbet.refresh import refresh


@pytest.mark.parametrize('failed_marker', ['start', 'result'])
def test_refresh_marker_failure_keeps_exact_exception_and_does_not_retry(
        monkeypatch, capsys, failed_marker):
    from psycopg.errors import QueryCanceled
    from sportsbet import refresh as module

    failure = OperationalError('SELECT PRIVATE_SQL', {'token': 'PRIVATE_PARAMETER'},
                               QueryCanceled('postgres://PRIVATE_CREDENTIAL'))
    provider = MagicMock(return_value={'provider': 'fixture'})
    publications = []

    def publish(key, payload):
        publications.append((key, payload))
        if payload['status'] == ('running' if failed_marker == 'start' else 'complete'):
            raise failure

    monkeypatch.setattr(module, 'refresh', provider)
    monkeypatch.setattr(module, 'publish_snapshot', publish)
    with pytest.raises(OperationalError) as raised:
        module.refresh_history('nfl', date(2026, 9, 11))
    assert raised.value is failure
    assert provider.call_count == (0 if failed_marker == 'start' else 1)
    assert [payload['status'] for _, payload in publications] == (
        ['running'] if failed_marker == 'start' else ['running', 'complete'])
    output = capsys.readouterr()
    assert output.out == ''
    assert json.loads(output.err) == {
        'schema_version': 1, 'diagnostic_kind': 'operation_failure',
        'operation': 'history_refresh', 'stage': 'refresh_' + failed_marker + '_publish',
        'error_type': 'OperationalError', 'sqlstate': '57014',
    }
    assert 'PRIVATE_' not in output.err and 'Traceback' not in output.err


def test_manual_refresh_publishes_failure_then_recovery_without_error_text(monkeypatch,capsys):
    import sys
    import pytest
    from sportsbet import refresh as module
    stored=[]
    monkeypatch.setattr(module,'publish_snapshot',lambda key,value:stored.append((key,value)))
    monkeypatch.setattr(sys,'argv',['refresh','--sport','both'])
    def provider(sport,day,backfill):
        if sport=='nfl': raise RuntimeError('private-provider-credential')
        return {'provider':'espn','rows':0}
    monkeypatch.setattr(module,'refresh',provider)
    with pytest.raises(SystemExit) as exc: module.main()
    assert exc.value.code==1
    assert [(key,value['status']) for key,value in stored]==[
        ('refresh:nfl','running'),('refresh:nfl','failed'),('refresh:nba','running'),('refresh:nba','complete')]
    assert 'private-provider-credential' not in capsys.readouterr().out
    assert stored[1][1]['error_type']=='RuntimeError'
    assert stored[-1][1]['coverage']=={'provider':'espn','rows':0}
    monkeypatch.setattr(module,'refresh',lambda *args:{'provider':'nflverse'})
    assert module.refresh_history('nfl',date(2026,9,11))['status']=='complete'


@pytest.mark.parametrize('sqlstate,expected',[
    ('08006','08006'),('57014','57014'),
    ('08006 https://private-provider.invalid/?key=private-refresh-key',None),
])
def test_wrapped_database_failure_publishes_bounded_fields_and_cli_recovers(
        monkeypatch,capsys,sqlstate,expected):
    from sportsbet import refresh as module

    class ProviderError(Exception):
        pass

    private_sql='SELECT PRIVATE_REFRESH_SQL FROM private_table'
    private_url='postgresql://worker:private-refresh-password@private-db.invalid/database'
    cause=ProviderError('private-refresh-key '+private_url)
    cause.sqlstate=sqlstate
    failure=OperationalError(private_sql,{'private_parameter':'private-refresh-key'},cause)
    stored=[];calls=[]
    coverage={'provider':'nflverse','rows':12}
    monkeypatch.setattr(module,'publish_snapshot',lambda key,value:stored.append((key,value)))
    monkeypatch.setattr(sys,'argv',['refresh','--sport','nfl'])

    def unavailable(*args):
        calls.append(args)
        raise failure

    monkeypatch.setattr(module,'refresh',unavailable)
    with pytest.raises(SystemExit) as caught:
        module.main()

    assert caught.value.code==1 and len(calls)==1
    assert [(key,value['status']) for key,value in stored]==[
        ('refresh:nfl','running'),('refresh:nfl','failed')]
    failed=stored[-1][1]
    assert failed['error_type']=='OperationalError'
    assert set(failed)=={'status','finished_at','error_type'}|({'sqlstate'} if expected else set())
    assert failed.get('sqlstate')==expected
    output=capsys.readouterr()
    assert json.loads(output.out)=={'sport':'nfl',**failed}
    published_and_output=json.dumps(stored)+output.out+output.err
    for secret in ('PRIVATE_REFRESH_SQL','private-refresh-password','private-refresh-key',
                   'private-db.invalid','private-provider.invalid','private_parameter'):
        assert secret not in published_and_output

    def available(*args):
        calls.append(args)
        return coverage

    monkeypatch.setattr(module,'refresh',available)
    module.main()
    assert [(args[0],args[2]) for args in calls]==[('nfl',False),('nfl',False)]
    recovered=stored[-1][1]
    assert recovered['status']=='complete' and recovered['coverage']==coverage
    assert set(recovered)=={'status','finished_at','coverage'}
    assert json.loads(capsys.readouterr().out)=={'sport':'nfl',**recovered}
    assert [value['status'] for _,value in stored]==['running','failed','running','complete']


def test_opening_season_backfill_and_daily_refresh():
    engine = MagicMock()
    with patch('sportsbet.refresh.get_sync_engine', return_value=engine), \
         patch('sportsbet.refresh.ingest_games_seasons') as games, \
         patch('sportsbet.refresh.ingest_player_stats_seasons') as nfl, \
         patch('sportsbet.refresh.ingest_snap_counts_seasons') as snaps, \
         patch('sportsbet.refresh.ingest_ngs_seasons',return_value={'assets':[]}) as ngs, \
         patch('sportsbet.refresh.ingest_cfb_gamelogs_season',return_value={'rows':12}) as cfb, \
         patch('sportsbet.refresh.ingest_nba_gamelogs_season') as nba:
        refresh('nfl', date(2026,9,10), backfill=True)
        games.assert_called_once_with([2024,2025,2026], engine)
        nfl.assert_called_once_with([2024,2025,2026], engine)
        snaps.assert_called_once_with([2024,2025,2026], engine)
        ngs.assert_called_once_with([2024,2025,2026], engine)
        refresh('nba', date(2026,10,20), backfill=True)
        assert [call.args[0] for call in nba.call_args_list] == [2025,2026]
        nba.reset_mock()
        refresh('nba', date(2027,1,10))
        nba.assert_called_once_with(2026,engine)
        assert refresh('cfb',date(2026,9,10),backfill=True)=={
            'provider':'sportsdataverse_espn','seasons':[{'rows':12}]*3}
        assert [call.args[0] for call in cfb.call_args_list]==[2024,2025,2026]
        assert engine.dispose.call_count == 4


@pytest.mark.parametrize('failed_call,stage,completed_calls,unstarted_calls',[
    ('ingest_games_seasons','nfl_games',[],
     ['ingest_player_stats_seasons','ingest_snap_counts_seasons','ingest_ngs_seasons']),
    ('ingest_player_stats_seasons','nfl_player_stats',['ingest_games_seasons'],
     ['ingest_snap_counts_seasons','ingest_ngs_seasons']),
    ('ingest_snap_counts_seasons','nfl_snap_counts',
     ['ingest_games_seasons','ingest_player_stats_seasons'],['ingest_ngs_seasons']),
])
def test_nfl_history_stage_failure_is_redacted_and_preserves_failure_order(
        monkeypatch,capsys,failed_call,stage,completed_calls,unstarted_calls):
    from sportsbet import refresh as module

    engine=MagicMock()
    calls={name:MagicMock() for name in (
        'ingest_games_seasons','ingest_player_stats_seasons',
        'ingest_snap_counts_seasons','ingest_ngs_seasons')}
    cause=RuntimeError('postgresql://worker:private-stage-key@private-db.invalid/data')
    cause.sqlstate='57014'
    failure=OperationalError('SELECT PRIVATE_STAGE_SQL',{'private_parameter':'private-stage-key'},cause)
    calls[failed_call].side_effect=failure
    monkeypatch.setattr(module,'get_sync_engine',lambda:engine)
    for name,call in calls.items():
        monkeypatch.setattr(module,name,call)

    with pytest.raises(OperationalError) as caught:
        module.refresh('nfl',date(2026,12,12))

    assert caught.value is failure
    calls[failed_call].assert_called_once_with([2026],engine)
    for name in completed_calls:
        calls[name].assert_called_once_with([2026],engine)
    for name in unstarted_calls:
        calls[name].assert_not_called()
    engine.dispose.assert_called_once()
    output=capsys.readouterr()
    assert output.out==''
    assert json.loads(output.err)=={
        'schema_version':1,'diagnostic_kind':'operation_failure',
        'operation':'history_refresh','stage':stage,
        'error_type':'OperationalError','sqlstate':'57014'}
    for secret in ('PRIVATE_STAGE_SQL','private_parameter','private-stage-key','private-db.invalid'):
        assert secret not in output.err


def test_optional_nfl_ngs_failure_is_redacted_without_failing_base_history(monkeypatch,capsys):
    from sportsbet import refresh as module

    engine=MagicMock()
    monkeypatch.setattr(module,'get_sync_engine',lambda:engine)
    for name in ('ingest_games_seasons','ingest_player_stats_seasons','ingest_snap_counts_seasons'):
        monkeypatch.setattr(module,name,MagicMock())
    cause=RuntimeError('postgresql://worker:private-ngs-key@private-ngs.invalid/data')
    cause.sqlstate='57014'
    failure=OperationalError('SELECT PRIVATE_NGS_SQL',{'private_parameter':'private-ngs-key'},cause)
    ngs=MagicMock(side_effect=failure)
    monkeypatch.setattr(module,'ingest_ngs_seasons',ngs)

    assert module.refresh('nfl',date(2026,12,12))=={
        'provider':'nflverse','next_gen_stats':{'status':'failed','error_type':'OperationalError'}}
    ngs.assert_called_once_with([2025,2026],engine)
    engine.dispose.assert_called_once()
    output=capsys.readouterr()
    assert output.out==''
    assert json.loads(output.err)=={
        'schema_version':1,'diagnostic_kind':'operation_failure',
        'operation':'history_refresh','stage':'nfl_ngs',
        'error_type':'OperationalError','sqlstate':'57014'}
    for secret in ('PRIVATE_NGS_SQL','private_parameter','private-ngs-key','private-ngs.invalid'):
        assert secret not in output.err


@pytest.mark.parametrize('failed_season',[2024,2025,2026])
def test_cfb_history_failure_keeps_exception_and_completed_season_order(
        monkeypatch,capsys,failed_season):
    from sportsbet import refresh as module

    engine=MagicMock()
    cause=RuntimeError('postgresql://worker:private-cfb-key@private-cfb.invalid/data')
    cause.sqlstate='57014'
    failure=OperationalError('SELECT PRIVATE_CFB_SQL',{'private_parameter':'private-cfb-key'},cause)
    attempted=[]
    completed=[]

    def ingest(season,connection):
        assert connection is engine
        attempted.append(season)
        if season==failed_season:
            raise failure
        completed.append(season)
        return {'season':season,'rows':12}

    monkeypatch.setattr(module,'get_sync_engine',lambda:engine)
    monkeypatch.setattr(module,'ingest_cfb_gamelogs_season',ingest)
    with pytest.raises(OperationalError) as caught:
        module.refresh('cfb',date(2026,12,13),backfill=True)

    assert caught.value is failure
    assert attempted==list(range(2024,failed_season+1))
    assert completed==list(range(2024,failed_season))
    engine.dispose.assert_called_once()
    output=capsys.readouterr()
    assert output.out==''
    assert json.loads(output.err)=={
        'schema_version':1,'diagnostic_kind':'operation_failure',
        'operation':'history_refresh','stage':'cfb_gamelogs',
        'error_type':'OperationalError','sqlstate':'57014'}
    for secret in ('PRIVATE_CFB_SQL','private_parameter','private-cfb-key','private-cfb.invalid'):
        assert secret not in output.err


def test_nba_empty_current_season_retains_honest_coverage():
    engine=MagicMock()
    with patch('sportsbet.refresh.get_sync_engine',return_value=engine), \
         patch('sportsbet.refresh.ingest_nba_gamelogs_season',return_value=0) as ingest:
        result=refresh('nba',date(2026,10,1))
    assert result=={'provider':'nba','seasons':[{'season':2026,'rows':0,'status':'empty'}]}
    ingest.assert_called_once_with(2026,engine)
    engine.dispose.assert_called_once()


def test_nba_primary_parse_failure_uses_existing_bounded_fallback():
    from sportsbet.ingestion.nba_gamelogs import ingest_nba_gamelogs_season
    engine=MagicMock()
    with patch('sportsbet.refresh.get_sync_engine',return_value=engine), \
         patch('sportsbet.ingestion.nba_gamelogs.PlayerGameLogs',
               side_effect=ValueError('invalid provider body')), \
         patch('sportsbet.refresh.ingest_nba_gamelogs_season',
               side_effect=ingest_nba_gamelogs_season), \
         patch('sportsbet.ingestion.nba_espn.refresh_recent',
               return_value={'provider':'espn','games':0,'rows':0}) as fallback:
        assert refresh('nba',date(2026,10,1))=={'provider':'espn','games':0,'rows':0}
    fallback.assert_called_once_with(2026,date(2026,10,1),engine)
    engine.dispose.assert_called_once()
