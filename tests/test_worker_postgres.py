"""Execute the scan graph and repeatable ingestion against disposable PostgreSQL."""
import os
import uuid
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import asyncpg
import pandas as pd
import pytest
import sqlalchemy as sa
import polars as pl
from unittest.mock import patch

from sportsbet.ingestion.upsert import upsert_rows
from sportsbet.ingestion.provenance import stat_row_sha256
from sportsbet.ledger import Ledger
from sportsbet.live_settlement_ledger import Ledger as LiveSettlementLedger
from sportsbet.scan import evaluate_event, quotes_from_event
from sportsbet.settlement import settle_final_props

pytestmark = pytest.mark.skipif(
    not os.environ.get('SPORTSBET_TEST_DATABASE_URL'), reason='Disposable test database required'
)


@pytest.mark.parametrize(('home_name','home_abbr','stat_team','identity_version'),[
    ('Home','HOM','HOM',2),('Utah Jazz','UTAH','UTA',3),
    ('Golden State Warriors','GS','GSW',4),
])
def test_final_prop_settlement_uses_real_postgres_and_retains_provenance(
        home_name,home_abbr,stat_team,identity_version):
    url=os.environ['SPORTSBET_TEST_DATABASE_URL']
    ledger=LiveSettlementLedger(database_url=url)
    identity=uuid.uuid4().hex[:16];player_id=int(uuid.uuid4().int%900000000)+1
    now=datetime.now(timezone.utc);day=(now-timedelta(days=1)).date()
    payload=dict(game_id=identity,player='Settlement Fixture',player_id=str(player_id),sport='nba',
        game_date=day.isoformat(),home_team=home_name,away_team='Away',prop_type='points',direction='over',
        line=20.5,sportsbook='book',american_odds=100,model_probability=.6,
        captured_at=(now-timedelta(days=1,hours=3)).isoformat(),
        game_start_time=(now-timedelta(days=1,hours=2)).isoformat(),model_version=identity)
    engine=sa.create_engine(url)
    try:
        stat=dict(player_id=player_id,game_id=identity,game_date=day,team_abbreviation=stat_team,
            points=21,rebounds=0,assists=0)
        with engine.begin() as conn:
            conn.execute(sa.text("""INSERT INTO nba_player_gamelogs
                (player_id,player_name,game_id,game_date,season,team_abbreviation,points,rebounds,assists,
                 source_provider,source_sha256,source_record_sha256,source_observed_at)
                VALUES (:player,:name,:game,:day,2025,:team,21,0,0,'nba',:source,:record,:observed)"""),
                {'player':player_id,'name':payload['player'],'game':identity,'day':day,
                 'team':stat_team,'source':'a'*64,'record':stat_row_sha256('nba',stat),'observed':now})
        key=ledger.record(identity,payload)
        schedule=dict(status='complete',captured_at=now.isoformat(),games=[dict(
            provider_event_id='espn-'+identity,date=day.isoformat(),home_name=home_name,away_name='Away',
            home_abbr=home_abbr,away_abbr='AWY',
            completed=True,game_time=payload['game_start_time'])])
        assert settle_final_props(ledger,'nba',schedule)['settled']==1
        row=next(item for item in ledger.predictions() if item['prediction_id']==key)
        assert row['outcome'] is True and row['actual_value']==21
        assert row['outcome_source']=='observed_final_stats' and identity in row['outcome_ref']
        assert row['outcome_evidence']['stat_record_sha256']==stat_row_sha256('nba',stat)
        assert row['outcome_evidence']['schedule_identity_version']==identity_version
        assert row['outcome_evidence']['home_abbr']==home_abbr
        report=ledger.report(model_version=identity)
        assert report['settled_count']==1 and report['unverified_settlements']==0
        if identity_version in (3,4):
            # Exercise the PostgreSQL write guard with nonempty versioned fields.
            assert settle_final_props(ledger,'nba',schedule)['settled']==1
            corrected=stat|{'points':19}
            with engine.begin() as conn:
                conn.execute(sa.text('''UPDATE nba_player_gamelogs
                    SET points=19,source_record_sha256=:record WHERE game_id=:game'''),
                    {'record':stat_row_sha256('nba',corrected),'game':identity})
            assert settle_final_props(ledger,'nba',schedule)['settled']==1
            corrected_row=next(item for item in ledger.predictions() if item['prediction_id']==key)
            assert corrected_row['outcome'] is False and corrected_row['actual_value']==19
            assert corrected_row['outcome_evidence']['schedule_identity_version']==identity_version
            assert corrected_row['outcome_evidence']['home_abbr']==home_abbr
            assert ledger.report(model_version=identity)['unverified_settlements']==0
            frozen_report=Ledger(database_url=url).report(model_version=identity)
            assert frozen_report['settled_count']==0 and frozen_report['unverified_settlements']==1
            with ledger.connect() as db:
                retained=db.execute('SELECT outcome,outcome_source,outcome_ref,outcome_observed_at,'
                    'actual_value,outcome_evidence FROM predictions WHERE id=?',(key,)).fetchone()
            with pytest.raises(ValueError,match='Legacy settlement cannot replace retained evidence'):
                ledger.settle({key:True},source='manual')
            with ledger.connect() as db:
                assert db.execute('SELECT outcome,outcome_source,outcome_ref,outcome_observed_at,'
                    'actual_value,outcome_evidence FROM predictions WHERE id=?',(key,)).fetchone()==retained
    finally:
        with engine.begin() as conn:
            conn.execute(sa.text('DELETE FROM nba_player_gamelogs WHERE game_id=:id'),{'id':identity})
            conn.execute(sa.text('DELETE FROM analytics.predictions WHERE scan_id=:id'),{'id':identity})
            conn.execute(sa.text('DELETE FROM analytics.quotes WHERE identity=:id'),{'id':ledger.quote_identity(payload)})
        engine.dispose()



def test_postgres_settlement_writes_multiple_predictions_in_one_batch():
    url=os.environ['SPORTSBET_TEST_DATABASE_URL'];ledger=Ledger(database_url=url)
    scan_id=uuid.uuid4().hex[:16];now=datetime.now(timezone.utc)
    base=dict(game_id=scan_id,player='Batch Fixture',player_id='7',sport='nba',
        game_date=(now+timedelta(days=1)).date().isoformat(),home_team='Home',away_team='Away',
        prop_type='points',direction='over',sportsbook='book',american_odds=100,
        model_probability=.6,captured_at=now.isoformat(),
        game_start_time=(now+timedelta(days=1)).isoformat(),model_version=scan_id)
    payloads=[base|{'line':i+.5} for i in range(12)]
    engine=sa.create_engine(url)
    try:
        keys=ledger.record_many(scan_id,payloads)
        ledger.settle({key:True for key in keys},source='manual')
        rows={row['prediction_id']:row for row in ledger.predictions() if row['prediction_id'] in keys}
        assert len(rows)==12 and all(row['outcome'] is True for row in rows.values())
    finally:
        with engine.begin() as conn:
            conn.execute(sa.text('DELETE FROM analytics.predictions WHERE scan_id=:id'),{'id':scan_id})
            for payload in payloads:
                conn.execute(sa.text('DELETE FROM analytics.quotes WHERE identity=:identity'),
                    {'identity':ledger.quote_identity(payload)})
        engine.dispose()

def test_live_postgres_settlement_rejects_stale_batched_state_and_rolls_back(monkeypatch):
    from contextlib import contextmanager
    url=os.environ['SPORTSBET_TEST_DATABASE_URL'];ledger=LiveSettlementLedger(database_url=url)
    scan_id=uuid.uuid4().hex[:16];now=datetime.now(timezone.utc)
    base=dict(game_id=scan_id,player='Concurrent Batch Fixture',player_id='7',sport='nba',
        game_date=(now+timedelta(days=1)).date().isoformat(),home_team='Home',away_team='Away',
        prop_type='points',direction='over',sportsbook='book',american_odds=100,
        model_probability=.6,captured_at=now.isoformat(),
        game_start_time=(now+timedelta(days=1)).isoformat(),model_version=scan_id)
    values=[base|{'line':19.5},base|{'line':20.5}]
    engine=sa.create_engine(url);original_connect=ledger.connect;injected=False
    try:
        other,raced=ledger.record_many(scan_id,values)

        @contextmanager
        def connection():
            nonlocal injected
            with original_connect() as db:
                class Proxy:
                    def execute(self,sql,args=()):
                        nonlocal injected
                        cursor=db.execute(sql,args)
                        if sql.startswith('SELECT id,payload,outcome,outcome_source,outcome_ref,') and not injected:
                            retained=cursor.fetchall();injected=True
                            with original_connect() as concurrent:
                                concurrent.execute('''UPDATE predictions SET outcome=?,outcome_source=?,outcome_ref=?,
                                    outcome_observed_at=?,actual_value=? WHERE id=?''',
                                    ('false','manual','concurrent',now.isoformat(),17,raced))
                            class Snapshot:
                                def fetchall(self): return retained
                            return Snapshot()
                        return cursor
                yield Proxy()

        monkeypatch.setattr(ledger,'connect',connection)
        with pytest.raises(ValueError,match='prior state changed'):
            ledger.settle({other:True,raced:True},source='manual')
        with original_connect() as db:
            rows=dict((row[0],row[1:]) for row in db.execute('SELECT id,outcome,outcome_source,outcome_ref,'
                'outcome_observed_at,actual_value,outcome_evidence FROM predictions WHERE id IN (?,?)',
                (other,raced)).fetchall())
        assert injected and rows[other]==(None,)*6
        assert rows[raced]==('false','manual','concurrent',now,17,None)
    finally:
        with engine.begin() as conn:
            conn.execute(sa.text('DELETE FROM analytics.predictions WHERE scan_id=:id'),{'id':scan_id})
            for value in values:
                conn.execute(sa.text('DELETE FROM analytics.quotes WHERE identity=:identity'),
                    {'identity':ledger.quote_identity(value)})
        engine.dispose()


def test_nfl_receptions_settle_with_real_postgres_and_committed_stat():
    url=os.environ['SPORTSBET_TEST_DATABASE_URL'];ledger=Ledger(database_url=url)
    identity=uuid.uuid4().hex[:16];player_id='p-'+uuid.uuid4().hex[:12]
    now=datetime.now(timezone.utc);day=(now-timedelta(days=1)).date()
    payload=dict(game_id=identity,player='Reception Fixture',player_id=player_id,sport='nfl',
        game_date=day.isoformat(),home_team='Home',away_team='Away',prop_type='receptions',
        direction='over',line=4.5,sportsbook='book',american_odds=100,model_probability=.6,
        captured_at=(now-timedelta(days=1,hours=3)).isoformat(),
        game_start_time=(now-timedelta(days=1,hours=2)).isoformat(),model_version=identity)
    stat=dict(player_id=player_id,season=2026,week=1,team='HOM',passing_yards=0,
        rushing_yards=0,receiving_yards=62,receptions=5)
    engine=sa.create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(sa.text("""INSERT INTO games(game_id,season,week,home_team,away_team,game_date)
                VALUES (:id,2026,1,'HOM','AWY',:day)"""),{'id':identity,'day':day})
            conn.execute(sa.text("""INSERT INTO player_stats(player_id,player_name,season,week,team,
                passing_yards,rushing_yards,receiving_yards,receptions,source_provider,source_sha256,
                source_record_sha256,source_observed_at) VALUES (:player,'Reception Fixture',2026,1,'HOM',
                0,0,62,5,'nflverse',:source,:record,:observed)"""),
                {'player':player_id,'source':'b'*64,'record':stat_row_sha256('nfl',stat),'observed':now})
        key=ledger.record(identity,payload)
        schedule=dict(status='complete',captured_at=now.isoformat(),games=[dict(
            provider_event_id='espn-'+identity,date=day.isoformat(),home_name='Home',away_name='Away',
            home_abbr='HOM',away_abbr='AWY',
            completed=True,game_time=payload['game_start_time'])])
        assert settle_final_props(ledger,'nfl',schedule)['settled']==1
        row=next(item for item in ledger.predictions() if item['prediction_id']==key)
        assert row['outcome'] is True and row['actual_value']==5
        report=ledger.report(model_version=identity)
        assert report['settled_count']==1 and report['unverified_settlements']==0
    finally:
        with engine.begin() as conn:
            conn.execute(sa.text('DELETE FROM player_stats WHERE player_id=:id'),{'id':player_id})
            conn.execute(sa.text('DELETE FROM games WHERE game_id=:id'),{'id':identity})
            conn.execute(sa.text('DELETE FROM analytics.predictions WHERE scan_id=:id'),{'id':identity})
            conn.execute(sa.text('DELETE FROM analytics.quotes WHERE identity=:id'),{'id':ledger.quote_identity(payload)})
        engine.dispose()


def test_nba_fallback_protects_official_rows_and_applies_corrections_atomically():
    from sportsbet.ingestion.nba_espn import store_rows
    engine=sa.create_engine(os.environ['SPORTSBET_TEST_DATABASE_URL'])
    game=uuid.uuid4().hex[:18]
    now=datetime.now(timezone.utc)
    rows=[dict(player_id=i,game_id=game,player_name='Fallback fixture',game_date=now.date(),
        team_abbreviation='BOS',season=now.year if now.month>=7 else now.year-1,minutes=20,points=10,rebounds=0,assists=0,
        source_provider='espn',source_sha256='a'*64,source_observed_at=now) for i in (1,2)]
    for row in rows:row['source_record_sha256']=stat_row_sha256('nba',row)
    try:
        with engine.begin() as conn:
            official=rows[0]|dict(points=20,source_provider='nba',source_sha256='c'*64)
            official['source_record_sha256']=stat_row_sha256('nba',official)
            conn.execute(sa.text("""INSERT INTO nba_player_gamelogs(player_id,player_name,game_id,game_date,
                team_abbreviation,season,points,rebounds,assists,source_provider,source_sha256,
                source_record_sha256,source_observed_at) VALUES (:player_id,:player_name,:game_id,:game_date,
                :team_abbreviation,:season,:points,:rebounds,:assists,:source_provider,:source_sha256,
                :source_record_sha256,:source_observed_at)"""),official)
        store_rows(engine,rows)
        corrected=[r|{'points':11} for r in rows]
        for row in corrected:row['source_record_sha256']=stat_row_sha256('nba',row)
        store_rows(engine,corrected)
        with engine.connect() as conn:
            actual=conn.execute(sa.text('SELECT player_id,points,source_provider FROM nba_player_gamelogs WHERE game_id=:game ORDER BY player_id'),{'game':game}).all()
            assert [tuple(r) for r in actual]==[(1,20,'nba'),(2,11,'espn')]
        # Removing a participant cannot leave stale data while claiming refresh success.
        with pytest.raises(ValueError,match='reconciliation required'): store_rows(engine,rows[:1])
        # A later official correction takes priority, including resetting provenance.
        with engine.begin() as conn:
            official=rows[1]|dict(points=15,source_provider='nba',source_sha256='c'*64)
            official['source_record_sha256']=stat_row_sha256('nba',official)
            pd.DataFrame([official]).to_sql(
                'nba_player_gamelogs',conn,if_exists='append',index=False,method=upsert_rows(['player_id','game_id']))
        store_rows(engine,rows)
        with engine.connect() as conn:
            actual=conn.execute(sa.text('SELECT points,source_provider,source_sha256 FROM nba_player_gamelogs WHERE game_id=:game AND player_id=2'),{'game':game}).one()
            assert tuple(actual)==(15,'nba','c'*64)
        # Constraint failure rolls back the other rows in the same batch.
        with pytest.raises(ValueError): store_rows(engine,[rows[0]|dict(player_id=3),rows[1]|dict(player_id=4,source_provider='unknown')])
        with engine.connect() as conn:
            assert conn.execute(sa.text('SELECT count(*) FROM nba_player_gamelogs WHERE game_id=:game'),{'game':game}).scalar_one()==2
    finally:
        with engine.begin() as conn:
            conn.execute(sa.text('DELETE FROM nba_participation_versions WHERE game_id=:game'),{'game':game})
            conn.execute(sa.text('DELETE FROM nba_player_gamelogs WHERE game_id=:game'),{'game':game})
        engine.dispose()


def test_nba_official_refresh_preserves_first_unchanged_observation():
    """A repeat pull cannot erase when a row first became available."""
    engine=sa.create_engine(os.environ['SPORTSBET_TEST_DATABASE_URL'])
    game=uuid.uuid4().hex[:18];player=int(uuid.uuid4().int%900000000)+1
    now=datetime.now(timezone.utc);day=(now-timedelta(days=1)).date()
    row=dict(player_id=player,player_name='Refresh fixture',game_id=game,game_date=day,
        season=2025,team_abbreviation='BOS',points=10,rebounds=2,assists=3,
        minutes=21.0,source_provider='nba',source_sha256='a'*64,
        source_observed_at=now-timedelta(hours=3))
    row['source_record_sha256']=stat_row_sha256('nba',row)
    writer=upsert_rows(['player_id','game_id'],preserve_observation_on_unchanged=True)
    try:
        with engine.begin() as conn:
            pd.DataFrame([row]).to_sql('nba_player_gamelogs',conn,if_exists='append',
                index=False,method=writer)
            pd.DataFrame([row|dict(source_sha256='b'*64,
                source_observed_at=now-timedelta(hours=2))]).to_sql(
                    'nba_player_gamelogs',conn,if_exists='append',index=False,method=writer)
            observed=conn.execute(sa.text('SELECT source_observed_at FROM nba_player_gamelogs '
                'WHERE game_id=:game'),{'game':game}).scalar_one()
            assert observed==row['source_observed_at']
            digest=conn.execute(sa.text('SELECT source_sha256 FROM nba_player_gamelogs '
                'WHERE game_id=:game'),{'game':game}).scalar_one()
            assert digest=='a'*64
            # Minutes are outside the core settlement hash but must still
            # register as a changed source row.
            pd.DataFrame([row|dict(minutes=22.0,source_sha256='c'*64,
                source_observed_at=now-timedelta(hours=1))]).to_sql(
                    'nba_player_gamelogs',conn,if_exists='append',index=False,method=writer)
            observed=conn.execute(sa.text('SELECT source_observed_at FROM nba_player_gamelogs '
                'WHERE game_id=:game'),{'game':game}).scalar_one()
            assert observed==now-timedelta(hours=1)
            digest=conn.execute(sa.text('SELECT source_sha256 FROM nba_player_gamelogs '
                'WHERE game_id=:game'),{'game':game}).scalar_one()
            assert digest=='c'*64
    finally:
        with engine.begin() as conn:
            conn.execute(sa.text('DELETE FROM nba_player_gamelogs WHERE game_id=:game'),{'game':game})
        engine.dispose()


def test_cfb_refresh_preserves_entire_unchanged_source_receipt():
    from sportsbet.ingestion.provenance import row_sha256

    engine=sa.create_engine(os.environ['SPORTSBET_TEST_DATABASE_URL'])
    game=int(uuid.uuid4().int%900000000)+100000000
    game_key=str(game);athlete=int(uuid.uuid4().int%900000000)+1
    now=datetime.now(timezone.utc)
    row=dict(athlete_id=athlete,game_id=game,season=2026,week=3,
        game_date=(now-timedelta(days=1)).date(),player_name='Refresh fixture',
        team_id=10,team_name='Home University',team_abbreviation='HOM',
        opponent_id=20,opponent_name='Away State',opponent_abbreviation='AWY',
        is_home=True,passing_yards=None,rushing_yards=None,receiving_yards=82,
        receptions=6)
    row=row|dict(source_provider='sportsdataverse_espn',source_sha256='a'*64,
        source_player_sha256='b'*64,source_schedule_sha256='c'*64,
        source_record_sha256=row_sha256(row),source_observed_at=now-timedelta(hours=3))
    writer=upsert_rows(['athlete_id','game_id'],preserve_observation_on_unchanged=True)
    try:
        with engine.begin() as conn:
            pd.DataFrame([row]).to_sql('cfb_player_gamelogs',conn,if_exists='append',
                index=False,method=writer)
            pd.DataFrame([row|dict(source_sha256='d'*64,
                source_player_sha256='e'*64,source_schedule_sha256='f'*64,
                source_observed_at=now-timedelta(hours=2))]).to_sql(
                    'cfb_player_gamelogs',conn,if_exists='append',index=False,method=writer)
            actual=conn.execute(sa.text('''SELECT source_observed_at,source_sha256,
                source_player_sha256,source_schedule_sha256 FROM cfb_player_gamelogs
                WHERE game_id=:game'''),{'game':game_key}).one()
            assert tuple(actual)==(row['source_observed_at'],'a'*64,'b'*64,'c'*64)
            corrected=row|dict(receiving_yards=83,source_sha256='d'*64,
                source_player_sha256='e'*64,source_schedule_sha256='f'*64,
                source_observed_at=now-timedelta(hours=1))
            corrected['source_record_sha256']=stat_row_sha256('cfb',corrected)
            pd.DataFrame([corrected]).to_sql('cfb_player_gamelogs',conn,if_exists='append',
                index=False,method=writer)
            actual=conn.execute(sa.text('''SELECT receiving_yards,source_observed_at,
                source_sha256,source_player_sha256,source_schedule_sha256,
                source_record_sha256 FROM cfb_player_gamelogs WHERE game_id=:game'''),
                {'game':game_key}).one()
            # The revision trigger stamps a real correction at database write time.
            assert actual[1]>=corrected['source_observed_at']
            assert actual[1]>row['source_observed_at']
            assert (actual[0],*actual[2:])==(83,'d'*64,'e'*64,'f'*64,
                corrected['source_record_sha256'])
    finally:
        with engine.begin() as conn:
            conn.execute(sa.text('DELETE FROM cfb_player_gamelogs WHERE game_id=:game'),
                {'game':game_key})
        engine.dispose()


def test_dashboard_game_logs_expose_stats_and_reject_ambiguous_nfl_games():
    engine=sa.create_engine(os.environ['SPORTSBET_TEST_DATABASE_URL'])
    name='View '+uuid.uuid4().hex[:12]
    identity=uuid.uuid4().hex[:18]
    try:
        observed=datetime.now(timezone.utc);source='d'*64
        with engine.begin() as conn:
            conn.execute(sa.text("""INSERT INTO nba_player_gamelogs(player_id,player_name,game_id,game_date,
                season,points,source_provider,source_sha256,source_record_sha256,source_observed_at)
                VALUES (1,:name,:id,'2026-01-01',2025,0,'nba',:source,:source,:observed)"""),
                {'name':name,'id':identity,'source':source,'observed':observed})
            conn.execute(sa.text("""INSERT INTO player_stats(player_id,player_name,team,season,week,
                passing_yards,source_provider,source_sha256,source_record_sha256,source_observed_at)
                VALUES (:id,:name,'VV1',2026,1,210,'nflverse',:source,:source,:observed)"""),
                {'name':name,'id':identity,'source':source,'observed':observed})
            conn.execute(sa.text("INSERT INTO games(game_id,season,week,home_team,away_team,game_date) VALUES (:id,2026,1,'VV1','VV2','2026-09-10')"),{'id':identity})
            conn.execute(sa.text("""INSERT INTO cfb_player_gamelogs(
                athlete_id,game_id,season,week,game_date,player_name,team_id,team_name,
                team_abbreviation,opponent_id,opponent_name,opponent_abbreviation,is_home,
                passing_yards,source_provider,source_sha256,source_player_sha256,
                source_schedule_sha256,source_record_sha256,source_observed_at)
                VALUES (1,:id,2026,1,'2026-09-12',:name,10,'View University','VU',20,
                'Other State','OS',true,245,'sportsdataverse_espn',:source,:source,:source,:source,:observed)"""),
                {'name':name,'id':identity,'source':source,'observed':observed})
            rows=conn.execute(sa.text('SELECT sport,payload FROM dashboard_gamelogs WHERE player_name=:name'),{'name':name}).all()
            result=dict(rows)
            assert result['nba']['points']==0 and result['nba']['rebounds'] is None
            assert result['nfl']['pass_yds']==210 and result['nfl']['is_home'] is True
            assert result['nfl']['opponent']=='VV2'
            assert result['cfb']['pass_yds']==245 and result['cfb']['opponent']=='OS'
            assert result['nfl']['player_id']==identity
            assert result['nba']['player_id']==result['cfb']['player_id']=='1'
            for payload in result.values():
                assert not any(key.startswith('source_') for key in payload)
            conn.execute(sa.text("INSERT INTO games(game_id,season,week,home_team,away_team,game_date) VALUES (:id,2026,1,'VV1','VV3','2026-09-11')"),{'id':identity+'x'})
            assert conn.execute(sa.text("SELECT count(*) FROM dashboard_gamelogs WHERE sport='nfl' AND player_name=:name"),{'name':name}).scalar_one()==0
    finally:
        with engine.begin() as conn:
            conn.execute(sa.text('DELETE FROM cfb_player_gamelogs WHERE game_id=:id'),{'id':identity})
            conn.execute(sa.text('DELETE FROM nba_player_gamelogs WHERE game_id=:id'),{'id':identity})
            conn.execute(sa.text('DELETE FROM player_stats WHERE player_id=:id'),{'id':identity})
            conn.execute(sa.text('DELETE FROM games WHERE game_id IN (:id,:other)'),{'id':identity,'other':identity+'x'})
        engine.dispose()


def test_nfl_refresh_applies_schedule_corrections_and_clears_ambiguous_context():
    from sportsbet.ingestion.games import ingest_games_seasons
    from sportsbet.ingestion.player_stats import ingest_player_stats_seasons
    engine = sa.create_engine(os.environ['SPORTSBET_TEST_DATABASE_URL'])
    identity = uuid.uuid4().hex[:19]
    game = dict(game_id=identity,season=2026,week=1,home_team='ZZ1',away_team='ZZ2',gameday='2026-09-10')
    stat = dict(player_id=identity,player_display_name='Fixture',season=2026,week=1,team='ZZ1',passing_yards=200,passing_interceptions=2,season_type='REG')
    try:
        for corrected in (False, True):
            if corrected:
                game.update(home_team='ZZ2',away_team='ZZ1',gameday='2026-09-12')
                stat['passing_yards'] = 225
            with patch('sportsbet.ingestion.games.nfl.load_schedules',return_value=pl.DataFrame([game])), \
                 patch('sportsbet.ingestion.player_stats.nfl.load_player_stats',return_value=pl.DataFrame([stat, stat | dict(player_id=None,player_display_name=None)])):
                ingest_games_seasons([2026],engine)
                ingest_player_stats_seasons([2026],engine)
            with engine.connect() as conn:
                row = conn.execute(sa.text('SELECT passing_yards,opponent_team,home_away FROM player_stats WHERE player_id=:id'),{'id':identity}).one()
                assert tuple(row) == (225 if corrected else 200,'ZZ2','away' if corrected else 'home')
                assert conn.execute(sa.text('SELECT interceptions FROM player_stats WHERE player_id=:id'),{'id':identity}).scalar_one() == 2
                stored_date=conn.execute(sa.text('SELECT game_date FROM games WHERE game_id=:id'),{'id':identity}).scalar_one()
                assert stored_date.isoformat() == game['gameday']
        # Multiple schedule matches must not silently choose an opponent or retain obsolete context.
        duplicate = {**game,'game_id':identity+'x','away_team':'ZZ3','home_team':'ZZ1'}
        with patch('sportsbet.ingestion.games.nfl.load_schedules',return_value=pl.DataFrame([duplicate])), \
             patch('sportsbet.ingestion.player_stats.nfl.load_player_stats',return_value=pl.DataFrame([stat])):
            ingest_games_seasons([2026],engine)
            ingest_player_stats_seasons([2026],engine)
        with engine.connect() as conn:
            row=conn.execute(sa.text('SELECT opponent_team,home_away FROM player_stats WHERE player_id=:id'),{'id':identity}).one()
            assert tuple(row) == (None,None)
    finally:
        with engine.begin() as conn:
            conn.execute(sa.text('DELETE FROM player_stats WHERE player_id=:id'),{'id':identity})
            conn.execute(sa.text('DELETE FROM games WHERE game_id IN (:id,:duplicate)'),{'id':identity,'duplicate':identity+'x'})
        engine.dispose()


def test_repeatable_stat_refresh_applies_corrections():
    engine = sa.create_engine(os.environ['SPORTSBET_TEST_DATABASE_URL'])
    player = uuid.uuid4().hex[:20]
    try:
        with engine.connect() as conn:
            transaction = conn.begin()
            try:
                row = dict(player_id=player, season=2025, week=1, passing_yards=200,
                    source_provider='nflverse',source_sha256='e'*64,
                    source_record_sha256='f'*64,source_observed_at=datetime.now(timezone.utc))
                for yards in (200, 225):
                    row['passing_yards'] = yards
                    pd.DataFrame([row]).to_sql('player_stats', conn, if_exists='append', index=False,
                        method=upsert_rows(['player_id', 'season', 'week']))
                values = conn.execute(sa.text('SELECT passing_yards FROM player_stats WHERE player_id=:id'), {'id':player}).scalars().all()
                assert values == [225]
            finally:
                transaction.rollback()
    finally:
        engine.dispose()


def test_nfl_refresh_preserves_first_stat_and_snap_receipts_until_correction():
    from sportsbet.ingestion.player_stats import ingest_player_stats_seasons
    from sportsbet.ingestion.snap_counts import ingest_snap_counts_seasons

    engine=sa.create_engine(os.environ['SPORTSBET_TEST_DATABASE_URL'])
    identity=uuid.uuid4().hex[:19]
    neighbor=uuid.uuid4().hex[:19]
    game=uuid.uuid4().hex[:19]
    pfr=uuid.uuid4().hex[:18]
    stat=dict(player_id=identity,player_display_name='Receipt fixture',
        recent_team='HOM',season=2026,week=1,receiving_yards=25,receptions=3)
    other=stat|dict(player_id=neighbor,receiving_yards=10,receptions=1)
    snap=dict(game_id=game,season=2026,week=1,player='Receipt fixture',
        pfr_player_id=pfr,position='WR',team='HOM',opponent='AWY',
        offense_snaps=25,defense_snaps=0)
    extra=snap|dict(pfr_player_id=uuid.uuid4().hex[:18],player='Other fixture')

    def refresh(stats,snaps):
        with patch('sportsbet.ingestion.player_stats.nfl.load_player_stats',
                   return_value=pl.DataFrame(stats)), \
             patch('sportsbet.ingestion.snap_counts.nfl.load_snap_counts',
                   return_value=pl.DataFrame(snaps)):
            ingest_player_stats_seasons([2026],engine)
            ingest_snap_counts_seasons([2026],engine)

    def receipts():
        with engine.connect() as conn:
            player=conn.execute(sa.text('''SELECT receiving_yards,source_observed_at,
                source_sha256,source_record_sha256 FROM player_stats
                WHERE player_id=:id'''),{'id':identity}).one()
            participation=conn.execute(sa.text('''SELECT offense_snaps,source_observed_at,
                source_sha256,source_record_sha256 FROM nfl_snap_counts
                WHERE game_id=:game AND pfr_player_id=:pfr'''),{'game':game,'pfr':pfr}).one()
            return tuple(player),tuple(participation)

    try:
        refresh([stat],[snap])
        original_stat,original_snap=receipts()
        refresh([stat,other],[snap,extra])  # Unrelated players change both batch hashes.
        assert receipts()==(original_stat,original_snap)
        with engine.connect() as conn:
            assert conn.execute(sa.text('SELECT count(*) FROM public.nfl_primary_revisions '
                'WHERE player_id=:id'),{'id':identity}).scalar_one()==0
        refresh([stat|dict(receiving_yards=26),other],
            [snap|dict(offense_snaps=26),extra])
        changed_stat,changed_snap=receipts()
        assert changed_stat[0]==changed_snap[0]==26
        for before,after in ((original_stat,changed_stat),(original_snap,changed_snap)):
            assert after[1]>before[1]
            assert after[2]!=before[2] and after[3]!=before[3]
        with engine.connect() as conn:
            archived=conn.execute(sa.text('SELECT row_data,record_available_at,replaced_at '
                'FROM public.nfl_primary_revisions WHERE player_id=:id'),{'id':identity}).one()
            assert archived[0]['receiving_yards']==original_stat[0]
            assert archived[0]['source_sha256']==original_stat[2]
            assert archived[0]['source_record_sha256']==original_stat[3]
            assert stat_row_sha256('nfl',archived[0])==original_stat[3]
            assert archived[1]==original_stat[1] and archived[2]>=changed_stat[1]
    finally:
        with engine.begin() as conn:
            conn.execute(sa.text('DELETE FROM public.nfl_primary_revisions WHERE player_id IN (:a,:b)'),
                {'a':identity,'b':neighbor})
            conn.execute(sa.text('DELETE FROM player_stats WHERE player_id IN (:a,:b)'),
                {'a':identity,'b':neighbor})
            conn.execute(sa.text('DELETE FROM nfl_snap_counts WHERE game_id=:game'),
                {'game':game})
        engine.dispose()


@pytest.fixture
def nfl_player_stats_replay_case(monkeypatch):
    from sportsbet.ingestion import player_stats as module

    engine = sa.create_engine(os.environ['SPORTSBET_TEST_DATABASE_URL'])
    identity, neighbor, other = [uuid.uuid4().hex[:19] for _ in range(3)]
    game = uuid.uuid4().hex[:19]
    team, opponent, replacement = ['Z' + uuid.uuid4().hex[:2].upper(),
                                    'Y' + uuid.uuid4().hex[:2].upper(),
                                    'X' + uuid.uuid4().hex[:2].upper()]
    stat = dict(player_id=identity, player_display_name='Replay fixture', recent_team=team,
                season=2026, week=1, season_type='REG', passing_yards=200,
                rushing_yards=3, receiving_yards=25, receptions=3)

    class ObservationClock:
        current = datetime(2026, 10, 1, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz):
            return cls.current

    monkeypatch.setattr(module, 'datetime', ObservationClock)

    def refresh(rows, season=2026):
        with patch.object(module.nfl, 'load_player_stats', return_value=pl.DataFrame(rows)):
            module.ingest_player_stats_seasons([season], engine)

    try:
        with engine.begin() as conn:
            conn.execute(sa.text('''INSERT INTO games
                (game_id,season,week,game_date,home_team,away_team)
                VALUES (:id,2026,1,'2026-09-10',:team,:opponent)'''),
                {'id': game, 'team': team, 'opponent': opponent})
        yield dict(engine=engine, player=identity, neighbor=neighbor, other=other,
                   game=game, team=team, opponent=opponent, replacement=replacement,
                   stat=stat, clock=ObservationClock, refresh=refresh)
    finally:
        with engine.begin() as conn:
            args = {'a': identity, 'b': neighbor, 'c': other}
            conn.execute(sa.text('DELETE FROM public.nfl_primary_revisions '
                                 'WHERE player_id IN (:a,:b,:c)'), args)
            conn.execute(sa.text('DELETE FROM player_stats WHERE player_id IN (:a,:b,:c)'), args)
            conn.execute(sa.text('DELETE FROM games WHERE game_id IN (:id,:duplicate)'),
                         {'id': game, 'duplicate': game + 'x'})
        engine.dispose()


def _nfl_player_stats_snapshot(engine, player):
    with engine.connect() as conn:
        return dict(conn.execute(sa.text('''SELECT ctid::text AS tuple_id,
            xmin::text AS transaction_id,player_name,season,week,team,opponent_team,home_away,
            passing_yards,rushing_yards,receiving_yards,receptions,source_provider,
            source_observed_at,source_sha256,source_record_sha256
            FROM player_stats WHERE player_id=:id'''), {'id': player}).mappings().one())


def _nfl_player_stats_revision_count(engine, player):
    with engine.connect() as conn:
        return conn.execute(sa.text('SELECT count(*) FROM public.nfl_primary_revisions '
                                   'WHERE player_id=:id'), {'id': player}).scalar_one()


@pytest.mark.parametrize('field,value,core_hash_changes', [
    ('player_display_name', 'Corrected display name', False),
    ('receiving_yards', 26, True),
])
def test_nfl_identical_replay_keeps_tuple_and_receipts_but_real_corrections_write(
        nfl_player_stats_replay_case, field, value, core_hash_changes):
    case = nfl_player_stats_replay_case
    engine, stat = case['engine'], case['stat']
    case['refresh']([stat])
    original = _nfl_player_stats_snapshot(engine, case['player'])
    assert (original['opponent_team'], original['home_away']) == (case['opponent'], 'home')
    assert _nfl_player_stats_revision_count(engine, case['player']) == 0

    case['clock'].current += timedelta(days=1)
    neighbor = stat | dict(player_id=case['neighbor'], player_display_name='Other fixture',
                           receiving_yards=10, receptions=1)
    case['refresh']([stat, neighbor])  # A changed batch must not rewrite the retained row.
    assert _nfl_player_stats_snapshot(engine, case['player']) == original
    assert _nfl_player_stats_revision_count(engine, case['player']) == 0

    case['clock'].current += timedelta(days=1)
    case['refresh']([stat | {field: value}, neighbor])
    corrected = _nfl_player_stats_snapshot(engine, case['player'])
    assert corrected['tuple_id'] != original['tuple_id']
    assert corrected['transaction_id'] != original['transaction_id']
    assert corrected['source_observed_at'] == case['clock'].current
    assert corrected['source_observed_at'] > original['source_observed_at']
    assert (corrected['source_record_sha256'] != original['source_record_sha256']) is core_hash_changes
    assert corrected['player_name'] == (value if field == 'player_display_name' else stat['player_display_name'])
    assert corrected['receiving_yards'] == (value if field == 'receiving_yards' else stat['receiving_yards'])
    assert _nfl_player_stats_revision_count(engine, case['player']) == 1
    with engine.connect() as conn:
        archived = conn.execute(sa.text('''SELECT row_data,record_available_at,replaced_at
            FROM public.nfl_primary_revisions WHERE player_id=:id'''),
            {'id': case['player']}).one()
        assert archived[0]['player_name'] == original['player_name']
        assert archived[0]['source_sha256'] == original['source_sha256']
        assert archived[0]['source_record_sha256'] == original['source_record_sha256']
        assert archived[1] == original['source_observed_at']
        assert archived[2] >= corrected['source_observed_at']


@pytest.mark.parametrize('schedule_change', ['corrected', 'missing', 'ambiguous'])
def test_nfl_context_only_changes_preserve_receipts_and_other_seasons(
        nfl_player_stats_replay_case, schedule_change):
    case = nfl_player_stats_replay_case
    engine, stat = case['engine'], case['stat']
    case['refresh']([stat])
    original = _nfl_player_stats_snapshot(engine, case['player'])
    other = stat | dict(player_id=case['other'], season=2025)
    case['refresh']([other], season=2025)
    with engine.begin() as conn:
        conn.execute(sa.text("UPDATE player_stats SET opponent_team='OLD',home_away='away' "
                             'WHERE player_id=:id'), {'id': case['other']})
        if schedule_change == 'corrected':
            conn.execute(sa.text('UPDATE games SET away_team=:opponent WHERE game_id=:id'),
                         {'opponent': case['replacement'], 'id': case['game']})
        elif schedule_change == 'missing':
            conn.execute(sa.text('DELETE FROM games WHERE game_id=:id'), {'id': case['game']})
        else:
            conn.execute(sa.text('''INSERT INTO games
                (game_id,season,week,game_date,home_team,away_team)
                VALUES (:id,2026,1,'2026-09-11',:team,:opponent)'''),
                {'id': case['game'] + 'x', 'team': case['team'], 'opponent': case['replacement']})
    untouched = _nfl_player_stats_snapshot(engine, case['other'])

    case['clock'].current += timedelta(days=1)
    case['refresh']([stat])
    changed = _nfl_player_stats_snapshot(engine, case['player'])
    expected = (case['replacement'], 'home') if schedule_change == 'corrected' else (None, None)
    assert (changed['opponent_team'], changed['home_away']) == expected
    assert changed['tuple_id'] != original['tuple_id']
    for key in ('source_provider', 'source_observed_at', 'source_sha256', 'source_record_sha256'):
        assert changed[key] == original[key]
    assert _nfl_player_stats_revision_count(engine, case['player']) == 0
    assert _nfl_player_stats_snapshot(engine, case['other']) == untouched

    case['clock'].current += timedelta(days=1)
    case['refresh']([stat])
    assert _nfl_player_stats_snapshot(engine, case['player']) == changed
    assert _nfl_player_stats_snapshot(engine, case['other']) == untouched
    assert _nfl_player_stats_revision_count(engine, case['player']) == 0


def test_nfl_context_failure_rolls_back_actual_current_season_upserts_and_revisions(
        nfl_player_stats_replay_case):
    case = nfl_player_stats_replay_case
    engine, stat = case['engine'], case['stat']
    case['refresh']([stat])
    original = _nfl_player_stats_snapshot(engine, case['player'])
    in_flight = {}
    cause = RuntimeError('fixture cancellation')
    cause.sqlstate = '57014'
    failure = sa.exc.OperationalError('fixture context operation', {}, cause)

    def reject_context(conn, cursor, statement, parameters, context, executemany):
        if 'WITH team_games AS' not in statement or 'UPDATE player_stats p' not in statement:
            return
        in_flight['value'] = conn.execute(sa.text('SELECT receiving_yards FROM player_stats '
                                                'WHERE player_id=:id'),
                                         {'id': case['player']}).scalar_one()
        in_flight['new_rows'] = conn.execute(sa.text('SELECT count(*) FROM player_stats '
                                                   'WHERE player_id=:id'),
                                            {'id': case['neighbor']}).scalar_one()
        in_flight['archives'] = conn.execute(sa.text('SELECT count(*) FROM public.nfl_primary_revisions '
                                                   'WHERE player_id=:id'),
                                            {'id': case['player']}).scalar_one()
        raise failure

    case['clock'].current += timedelta(days=1)
    neighbor = stat | dict(player_id=case['neighbor'], player_display_name='Rollback fixture')
    sa.event.listen(engine, 'before_cursor_execute', reject_context)
    try:
        with pytest.raises(sa.exc.OperationalError) as caught:
            case['refresh']([stat | dict(receiving_yards=26), neighbor])
        assert caught.value is failure
    finally:
        sa.event.remove(engine, 'before_cursor_execute', reject_context)
    assert in_flight == {'value': 26, 'new_rows': 1, 'archives': 1}
    assert _nfl_player_stats_snapshot(engine, case['player']) == original
    assert _nfl_player_stats_revision_count(engine, case['player']) == 0
    with engine.connect() as conn:
        assert conn.execute(sa.text('SELECT count(*) FROM player_stats WHERE player_id=:id'),
                            {'id': case['neighbor']}).scalar_one() == 0


@pytest.mark.parametrize('sport', ['nba', 'nfl'])
async def test_scan_graph_runs_real_sql_and_excludes_target_game(sport, tmp_path):
    url = os.environ['SPORTSBET_TEST_DATABASE_URL'].replace('postgresql+psycopg://', 'postgresql://')
    pool = await asyncpg.create_pool(url, min_size=1, max_size=2)
    identity = uuid.uuid4().hex[:16]
    player_id = int(uuid.uuid4().int % 1000000000) if sport == 'nba' else identity
    player = 'Test ' + identity
    now = datetime.now(timezone.utc)
    start = now + timedelta(hours=2)
    target = start.astimezone(ZoneInfo('America/New_York')).date()
    season = target.year if target.month >= (10 if sport == 'nba' else 9) else target.year-1
    market = 'player_points' if sport == 'nba' else 'player_pass_yds'
    count = 40 if sport == 'nba' else 34
    home,away=('Boston Celtics','Los Angeles Lakers') if sport=='nba' else ('Home','Away')
    event = dict(id=identity, home_team=home, away_team=away, commence_time=start.isoformat(),
        bookmakers=[dict(key='book', last_update=now.isoformat(), markets=[dict(key=market, outcomes=[
            dict(name='Over', description=player, point=20.5, price=100)])])])
    ledger = Ledger(tmp_path / 'audit.sqlite')
    table = 'nba_player_gamelogs' if sport == 'nba' else 'player_stats'
    try:
        async with pool.acquire() as conn:
            for i in range(count+1):
                game_date = target-timedelta(days=count-i)
                stat = 30 if i < 24 or i == count else 20
                if sport == 'nba':
                    await conn.execute('''INSERT INTO nba_player_gamelogs(player_id,player_name,game_id,
                        game_date,season,team_abbreviation,opponent_team,is_home,points,source_provider,
                        source_sha256,source_record_sha256,source_observed_at)
                        VALUES($1,$2,$3,$4,$5,'BOS','LAL',TRUE,$6,'nba',$7,$7,$8)''',
                        player_id,player,f'{identity}{i:02}',game_date,season-1,stat,'a'*64,now)
                else:
                    row_season, week = season-2+i//17, i%17+1
                    await conn.execute('INSERT INTO games(game_id,season,week,home_team,away_team,game_date) VALUES($1,$2,$3,$4,$5,$6)',
                        f'{identity}{i:02}',row_season,week,'TST','OPP',game_date)
                    await conn.execute('''INSERT INTO player_stats(player_id,player_name,season,week,team,
                        passing_yards,source_provider,source_sha256,source_record_sha256,source_observed_at)
                        VALUES($1,$2,$3,$4,$5,$6,'nflverse',$7,$7,$8)''',
                        player_id,player,row_season,week,'TST',stat,'b'*64,now)
        result = await evaluate_event(pool,event,sport,ledger,identity)
        predictions = ledger.predictions()
        assert len(predictions) == 1
        assert result['coverage']['source_committed_quotes'] == result['coverage']['quotes'] == 1
        # Jeffreys posterior predictive mean for 24 Overs and no pushes.
        assert predictions[0]['model_probability'] == pytest.approx(24.5 / (count + 1), abs=1e-6)
        assert predictions[0]['push_probability'] == 0  # Integer stats cannot push at 20.5.
        async with pool.acquire() as conn:
            archived = await conn.fetchrow(
                'SELECT sport,game_id,player_name,side,line,price,snapped_at,game_start_time, '
                'source_provider,source_sha256,source_record_sha256 '
                'FROM player_prop_snapshots WHERE game_id=$1', identity)
        assert tuple(archived)[:6] == (sport,identity,player,'Over',20.5,100)
        assert archived['snapped_at'] == now
        assert archived['game_start_time'] == start
        expected_quote, = quotes_from_event(event,sport)
        assert archived['source_provider'] == 'the_odds_api'
        assert archived['source_sha256'] == expected_quote.source_sha256
        assert archived['source_record_sha256'] == expected_quote.source_record_sha256
        # Both estimates remain auditable while their distinct gates suppress a recommendation.
        assert len(result['signals']) == 1
        forecast = result['signals'][0]
        assert forecast['gated'] and forecast['kelly_fraction'] == 0
        assert forecast['true_prob'] == predictions[0]['model_probability']
        assert forecast['sample_size'] == count and len(forecast['trade_plan']) == 3
        assert forecast['availability']['status'] == 'unavailable'
        assert predictions[0]['model_sample_size'] == count
        lower, upper = predictions[0]['model_confidence_interval']
        assert lower < upper
        if sport == 'nba':
            assert lower <= .5 <= upper
            assert predictions[0]['gate_reason'] == 'edge_not_confident'
        else:
            assert lower > .5
            assert predictions[0]['gate_reason'] == 'availability_unavailable'
        event['bookmakers'][0]['markets'][0]['outcomes'][0]['point'] = 20
        await evaluate_event(pool,event,sport,ledger,identity+'integer')
        integer = next(p for p in ledger.predictions() if p['line'] == 20)
        assert integer['push_probability'] == pytest.approx((count-24)/count, abs=1e-6)
    finally:
        async with pool.acquire() as conn:
            await conn.execute('DELETE FROM player_prop_snapshots WHERE game_id=$1',identity)
            await conn.execute(f'DELETE FROM {table} WHERE player_id=$1',player_id)
            if sport == 'nfl':
                await conn.execute('DELETE FROM games WHERE game_id LIKE $1',identity+'%')
        await pool.close()


def test_cfb_final_settlement_preserves_varchar_event_and_numeric_stat_commitment():
    """Exercise the deployed VARCHAR schema, not SQLite's permissive affinity."""
    url=os.environ['SPORTSBET_TEST_DATABASE_URL'];ledger=Ledger(database_url=url)
    identity=uuid.uuid4().hex[:16];event=str(uuid.uuid4().int%900000000+100000000)
    player=int(uuid.uuid4().int%900000000)+1
    now=datetime.now(timezone.utc);day=(now-timedelta(days=1)).date()
    payload=dict(game_id=identity,player='CFB Settlement Fixture',player_id=str(player),sport='cfb',
        game_date=day.isoformat(),home_team='Home',away_team='Away',prop_type='rec_yds',direction='over',
        line=39.5,sportsbook='book',american_odds=100,model_probability=.6,
        captured_at=(now-timedelta(days=1,hours=3)).isoformat(),
        game_start_time=(now-timedelta(days=1,hours=2)).isoformat(),model_version=identity)
    stat=dict(game_id=int(event),athlete_id=player,player_name=payload['player'],team_id=7,
        passing_yards=None,rushing_yards=None,receiving_yards=45,receptions=4,
        season=2026,week=4,game_date=day,is_home=True,team_name='Home',team_abbreviation='TAMU',
        opponent_id=9,opponent_name='Away',opponent_abbreviation='BAMA')
    digest=stat_row_sha256('cfb',stat)
    stored=stat|dict(game_id=event,source_provider='sportsdataverse_espn',source_sha256='a'*64,
        source_player_sha256='b'*64,source_schedule_sha256='c'*64,
        source_record_sha256=digest,source_observed_at=now)
    engine=sa.create_engine(url)
    try:
        with engine.begin() as conn:
            conn.execute(sa.text('INSERT INTO cfb_player_gamelogs ('+','.join(stored)+') VALUES ('+
                ','.join(':'+key for key in stored)+')'),stored)
        key=ledger.record(identity,payload)
        schedule=dict(status='complete',captured_at=now.isoformat(),games=[dict(
            provider_event_id=event,date=day.isoformat(),home_name='Home',away_name='Away',
            home_abbr='TAMU',away_abbr='BAMA',completed=True,game_time=payload['game_start_time'])])
        assert settle_final_props(ledger,'cfb',schedule)['settled']==1
        row=next(item for item in ledger.predictions() if item['prediction_id']==key)
        assert row['outcome'] is True and row['actual_value']==45
        assert row['outcome_evidence']['stat_record_sha256']==digest
        assert ledger.report(model_version=identity)['settled_count']==1
    finally:
        with engine.begin() as conn:
            conn.execute(sa.text('DELETE FROM cfb_player_gamelogs WHERE athlete_id=:player AND game_id=:event'),
                dict(player=player,event=event))
            conn.execute(sa.text('DELETE FROM analytics.predictions WHERE scan_id=:id'),{'id':identity})
            conn.execute(sa.text('DELETE FROM analytics.quotes WHERE identity=:id'),{'id':ledger.quote_identity(payload)})
        engine.dispose()


@pytest.mark.parametrize('sport',['nba','nfl'])
async def test_shadow_history_loader_matches_real_postgres_schema(sport):
    from sportsbet.quant.history_shadow import load_histories
    url=os.environ['SPORTSBET_TEST_DATABASE_URL'];identity=uuid.uuid4().hex[:12]
    player=str(uuid.uuid4().int%900000000+1) if sport=='nba' else 'p-'+identity
    team='Q'+identity[:2];now=datetime.now(timezone.utc);cutoff=now.date()
    engine=sa.create_engine(url);game_ids=[];expected=[]
    try:
        with engine.begin() as conn:
            for i in range(42):
                game='sh-'+identity+f'-{i:02}';game_ids.append(game)
                day=cutoff-timedelta(days=(42-i)*7)
                season=2025 if i<21 else 2026;week=i%21+1
                if sport=='nba':
                    stat=dict(player_id=int(player),game_id=game,game_date=day,
                        team_abbreviation=team,points=10+i%9,rebounds=3,assists=2)
                    conn.execute(sa.text('''INSERT INTO nba_player_gamelogs
                        (player_id,player_name,game_id,game_date,season,team_abbreviation,
                         points,rebounds,assists,minutes,source_provider,source_sha256,source_record_sha256,source_observed_at)
                        VALUES (:player_id,'Shadow Fixture',:game_id,:game_date,:season,:team_abbreviation,
                         :points,:rebounds,:assists,25,'nba',:source,:record,:observed)'''),
                        stat|dict(season=season,source='a'*64,record=stat_row_sha256('nba',stat),observed=now))
                    expected.append(stat['points'])
                else:
                    stat=dict(player_id=player,season=season,week=week,team=team,
                        passing_yards=0,rushing_yards=0,receiving_yards=30+i,receptions=5)
                    conn.execute(sa.text('''INSERT INTO player_stats
                        (player_id,player_name,season,week,team,passing_yards,rushing_yards,receiving_yards,receptions,
                         targets,source_provider,source_sha256,source_record_sha256,source_observed_at)
                        VALUES (:player_id,'Shadow Fixture',:season,:week,:team,0,0,:receiving_yards,5,
                         7,'nflverse',:source,:record,:observed)'''),
                        stat|dict(source='a'*64,record=stat_row_sha256('nfl',stat),observed=now))
                    conn.execute(sa.text('''INSERT INTO games(game_id,season,week,home_team,away_team,game_date)
                        VALUES (:game,:season,:week,:team,'OTH',:day)'''),
                        dict(game=game,season=season,week=week,team=team,day=day))
                    expected.append(stat['receiving_yards'])
        pool=await asyncpg.create_pool(url.replace('postgresql+psycopg://','postgresql://'),min_size=1,max_size=2)
        prop='points' if sport=='nba' else 'rec_yds';stat='points' if sport=='nba' else 'receiving_yards'
        try:
            histories=await load_histories(pool,sport,2026,cutoff,{(player,prop)})
            selected=histories[player,prop]
            assert len(selected)==40 and [r[stat] for r in selected]==expected[-40:]
            assert all(r['day']<cutoff and str(r['player'])==player for r in selected)
            assert all(stat_row_sha256(sport,r)==r['source_record_sha256'] for r in selected)
            earlier=await load_histories(pool,sport,2026,selected[-1]['day'],{(player,prop)})
            assert [r[stat] for r in earlier[player,prop]]==expected[-41:-1]
        finally:
            await pool.close()
    finally:
        with engine.begin() as conn:
            if sport=='nba':
                conn.execute(sa.text('DELETE FROM nba_player_gamelogs WHERE player_id=:id'),{'id':int(player)})
            else:
                conn.execute(sa.text('DELETE FROM player_stats WHERE player_id=:id'),{'id':player})
                for game in game_ids:
                    conn.execute(sa.text('DELETE FROM games WHERE game_id=:id'),{'id':game})
        engine.dispose()



def test_postgres_shadow_retry_is_immutable_and_batch_conflicts_roll_back():
    ledger=Ledger(database_url=os.environ['SPORTSBET_TEST_DATABASE_URL'])
    scan_id=uuid.uuid4().hex;now=datetime.now(timezone.utc)
    value=dict(game_id=scan_id,player='Retry Fixture',prop_type='points',direction='over',
        line=20.5,sportsbook='book',american_odds=100,model_probability=.6,model_version=scan_id,
        captured_at=now.isoformat(),game_start_time=(now+timedelta(hours=2)).isoformat(),
        history_shadow={'status':'predicted','probability':.7})
    fresh=value|{'player':'Fresh Fixture'}
    try:
        key=ledger.record(scan_id,value)
        retained=next(row for row in ledger.predictions() if row['prediction_id']==key)
        assert retained['history_shadow']['reason']=='invalid_or_late_recording'
        assert ledger.record(scan_id,value)==key
        changed=value|{'history_shadow':{'status':'predicted','probability':.8}}
        with pytest.raises(ValueError,match='immutable'):
            ledger.record_many(scan_id,[fresh,changed])
        with ledger.connect() as db:
            assert db.execute('SELECT count(*) FROM predictions WHERE scan_id=?',(scan_id,)).fetchone()[0]==1
            assert db.execute('SELECT count(*) FROM quotes WHERE identity=?',
                (ledger.quote_identity(fresh),)).fetchone()[0]==0
        assert next(row for row in ledger.predictions() if row['prediction_id']==key)==retained
    finally:
        with ledger.connect() as db:
            db.execute('DELETE FROM predictions WHERE scan_id=?',(scan_id,))
            for item in (value,fresh):
                db.execute('DELETE FROM quotes WHERE identity=?',(ledger.quote_identity(item),))



@pytest.mark.parametrize('row_count',[2,2048])
def test_nba_provenance_recovery_uses_postgres_and_preserves_model_values(tmp_path,monkeypatch,row_count):
    import json
    from sportsbet.db.models import NBAPlayerGameLog
    from sportsbet.ingestion.nba_provenance import official_rows,recover_response,value_digest
    from tests.test_nba_provenance import response
    monkeypatch.chdir(tmp_path)
    body=response()
    template=body['resultSets'][0]['rowSet']
    body['resultSets'][0]['rowSet']=[[101+i%64,template[i%2][1],
        f'00225{i//64+1:05d}',*template[i%2][3:]] for i in range(row_count)]
    text=json.dumps(body);observed=datetime.now(timezone.utc)
    rows=official_rows(text,2025,observed);table=NBAPlayerGameLog.__table__
    schema='nba_recovery_'+uuid.uuid4().hex
    engine=sa.create_engine(os.environ['SPORTSBET_TEST_DATABASE_URL'],
        connect_args={'options':f'-c search_path={schema},public'})
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(f'CREATE SCHEMA {schema}')
            conn.exec_driver_sql(f'CREATE TABLE {schema}.nba_player_gamelogs '
                '(LIKE public.nba_player_gamelogs INCLUDING DEFAULTS INCLUDING INDEXES)')
            # Reproduce legacy rows predating the NOT VALID migration. Never weaken
            # the real table or insert invalid rows through an active constraint.
            conn.execute(table.insert(),[dict(row,source_provider='nba',
                source_observed_at=observed-timedelta(days=1)) for row in rows])
            definition=conn.exec_driver_sql("SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid='public.nba_player_gamelogs'::regclass "
                "AND conname='ck_nba_gamelog_source_evidence'").scalar_one()
            if not definition.endswith(' NOT VALID'):definition+=' NOT VALID'
            conn.exec_driver_sql(f'ALTER TABLE {schema}.nba_player_gamelogs ADD CONSTRAINT '
                'ck_nba_gamelog_source_evidence '+definition)
        if row_count>2:
            with engine.begin() as conn:
                conn.exec_driver_sql(f'ANALYZE {schema}.nba_player_gamelogs')
        plans=[]
        def inspect_recovery_plan(conn,cursor,statement,parameters,context,executemany):
            if row_count>2 and not plans and statement.startswith('UPDATE nba_player_gamelogs'):
                assert conn.exec_driver_sql("SELECT current_setting('idle_in_transaction_session_timeout')::interval = interval '60 seconds'").scalar_one()
                assert conn.exec_driver_sql("SELECT current_setting('application_name')").scalar_one()=='sportsbet_nba_recovery'
                plan=conn.exec_driver_sql('EXPLAIN (FORMAT JSON) '+statement,
                    parameters[0] if executemany else parameters).scalar_one()
                plans.append(plan)
        sa.event.listen(engine,'before_cursor_execute',inspect_recovery_plan)
        before=recover_response(engine,text,2025,observed)
        assert before['counts']['recoverable']==row_count and before['updated_rows']==0
        applied=recover_response(engine,text,2025,observed,apply=True)
        assert applied['updated_rows']==row_count
        if row_count>2:
            def index_conditions(node):
                return [node.get('Index Cond','')]+[value for child in node.get('Plans',[])
                    for value in index_conditions(child)]
            assert any('player_id =' in value and 'game_id' in value
                for value in index_conditions(plans[0][0]['Plan'])),plans
        with engine.begin() as conn:
            retained=[dict(row) for row in conn.execute(sa.select(table)).mappings()]
            conn.exec_driver_sql(f'ALTER TABLE {schema}.nba_player_gamelogs '
                'VALIDATE CONSTRAINT ck_nba_gamelog_source_evidence')
        assert value_digest(retained)==value_digest(rows)
        assert all(row['source_record_sha256']==stat_row_sha256('nba',row) for row in retained)
        assert recover_response(engine,text,2025,observed,apply=True)['updated_rows']==0
    finally:
        with engine.begin() as conn:
            conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS {schema} CASCADE')
        engine.dispose()



def test_evidence_audit_snapshot_is_read_only_and_stable_across_concurrent_writes():
    import psycopg
    from sportsbet.quant.audit_storage import ReadOnlyLedger
    url=os.environ['SPORTSBET_TEST_DATABASE_URL']
    ledger=ReadOnlyLedger(database_url=url)
    writer=Ledger(database_url=url)
    # An isolated arbitrary key avoids today's real credit budget even in a test DB.
    key='audit-fixture-'+uuid.uuid4().hex
    try:
        with writer.connect() as db:
            db.execute('INSERT INTO api_usage(risk_day,credits) VALUES (?,?)',(key,1))
        with ledger.snapshot():
            with ledger.connect() as db:
                assert db.execute('SHOW transaction_read_only').fetchone()[0]=='on'
                assert db.execute('SHOW transaction_isolation').fetchone()[0]=='repeatable read'
                assert db.execute('SELECT credits FROM api_usage WHERE risk_day=?',(key,)).fetchone()[0]==1
            with writer.connect() as db:
                db.execute('UPDATE api_usage SET credits=? WHERE risk_day=?',(2,key))
            with ledger.connect() as db:
                assert db.execute('SELECT credits FROM api_usage WHERE risk_day=?',(key,)).fetchone()[0]==1
        with ledger.connect() as db:
            assert db.execute('SELECT credits FROM api_usage WHERE risk_day=?',(key,)).fetchone()[0]==2
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            with ledger.connect() as db:
                db.execute('UPDATE api_usage SET credits=? WHERE risk_day=?',(3,key))
        with ledger.connect() as db:
            assert db.execute('SELECT credits FROM api_usage WHERE risk_day=?',(key,)).fetchone()[0]==2
    finally:
        with writer.connect() as db:
            db.execute('DELETE FROM api_usage WHERE risk_day=?',(key,))

@pytest.mark.parametrize('changed',['none','outcome','conflicting_stat','forged_receipt'])
def test_explicit_final_recovery_is_atomic_and_preserves_original_predictions(changed,monkeypatch):
    import json
    import psycopg
    from decimal import Decimal
    from tests.test_nfl_final_evidence import bundle,prediction,NOW
    from sportsbet.ingestion.nfl_final_evidence import inspect_bundle,plan_recovery
    from sportsbet.quant.nfl_final_recovery import apply_plan,pending_rows
    from sportsbet.ingestion.nfl_final_evidence import digest
    from sportsbet.ingestion.provenance import row_sha256
    from sportsbet.ledger import verified_settlement_evidence,VERIFIED_SETTLEMENT_SOURCE
    url=os.environ['SPORTSBET_TEST_DATABASE_URL'];ledger=Ledger(database_url=url)
    scan_id=uuid.uuid4().hex;keys=[]
    try:
        for direction in ('over','under'):
            p=prediction(direction=direction,game_id=scan_id,model_version=scan_id)
            p.pop('prediction_id');p.pop('outcome');keys.append(ledger.record(scan_id,p))
        evidence=inspect_bundle(bundle(),now=NOW)
        with ledger.connect() as db:
            rows=[r for r in pending_rows(db,evidence) if r['prediction_id'] in keys]
        plan=plan_recovery(rows,evidence);assert len(plan['updates'])==2
        before={u['prediction_id']:u['payload'] for u in plan['updates']}
        if changed=='outcome':ledger.settle({keys[0]:False},source='manual')
        # Source-payload mutation is rejected by the database receipt trigger;
        # the recovery path still checks outcome and final-stat conflicts.
        if changed=='conflicting_stat':
            monkeypatch.setattr('sportsbet.quant.nfl_final_recovery._actual',lambda *args:(Decimal(9),{}))
        if changed=='forged_receipt':
            update=plan['updates'][0];proof=update['evidence']
            explicit=proof['explicit_final_source'];participation=explicit['participation']
            participation['row']['offense_snaps']=0
            participation['source_record_sha256']=row_sha256(participation['row'])
            proof['stat_source_sha256']=digest(json.dumps(explicit,sort_keys=True,separators=(',',':')))
            update['source_ref']=f"espn_schedule+espn:{proof['provider_event_id']}:sha256:{digest(json.dumps(proof,sort_keys=True,separators=(',',':')))}"
            assert verified_settlement_evidence(update['payload'],update['outcome'],
                VERIFIED_SETTLEMENT_SOURCE,update['source_ref'],update['observed_at'],
                update['actual'],proof)
        with psycopg.connect(url.replace('postgresql+psycopg://','postgresql://')) as conn:
            conn.execute('SET LOCAL search_path TO analytics, public')
            if changed=='none':assert apply_plan(conn,plan)==2
            else:
                with pytest.raises(ValueError):apply_plan(conn,plan)
        with ledger.connect() as db:
            retained=db.execute('SELECT id,payload,outcome FROM predictions WHERE id=ANY(?)',(keys,)).fetchall()
        if changed=='none':
            assert {json.loads(r[2]) for r in retained}=={False,True}
            for key,payload,outcome in retained:
                assert json.loads(payload)=={k:v for k,v in before[key].items() if k not in ('prediction_id','outcome')}
            report=ledger.report(model_version=scan_id)
            assert report['settled_count']==2 and report['unverified_settlements']==0
            with ledger.connect() as db:
                assert not [r for r in pending_rows(db,evidence) if r['prediction_id'] in keys]
        else:
            assert sum(r[2] is None for r in retained)==(1 if changed=='outcome' else 2)
    finally:
        with ledger.connect() as db:
            db.execute('DELETE FROM predictions WHERE scan_id=?',(scan_id,))
            for direction in ('over','under'):
                p=prediction(direction=direction,game_id=scan_id)
                db.execute('DELETE FROM quotes WHERE identity=?',(ledger.quote_identity(p),))


@pytest.mark.asyncio
async def test_role_history_loader_matches_disposable_postgres_schema():
    from sportsbet.quant.nfl_role_shadow import load_inputs
    url=os.environ['SPORTSBET_TEST_DATABASE_URL'].replace('postgresql+psycopg://','postgresql://')
    pool=await asyncpg.create_pool(url,min_size=1,max_size=1)
    try:
        result=await load_inputs(pool,'nfl',2026,__import__('datetime').date(2026,9,24),{'00-0032392'})
        assert result['00-0032392']['players'][0]['pfr_player_id']=='HoopAu00'
        assert result['00-0032392']['cutoff']=='2026-09-24'
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_shadow_source_adapter_handles_real_postgres_timestamptz():
    from sportsbet.quant.shadow_inputs import normalize_source_timestamps
    url=os.environ['SPORTSBET_TEST_DATABASE_URL'].replace('postgresql+psycopg://','postgresql://')
    conn=await asyncpg.connect(url)
    try:
        stamp=datetime(2026,9,24,2,7,tzinfo=timezone.utc)
        row=await conn.fetchrow('SELECT $1::timestamptz AS source_observed_at',stamp)
        assert isinstance(row['source_observed_at'],datetime)
        assert normalize_source_timestamps({'test':[row]})['test'][0]['source_observed_at']==stamp.isoformat()
    finally:
        await conn.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('relationship',['teammate','opponent'])
async def test_participation_cohorts_do_not_infer_absence_from_team_coverage(relationship):
    from sportsbet.prop.injury_context import _nfl_split
    from tests.test_nfl_participation_evidence import CANDIDATE, context_item
    from sportsbet.ingestion.provenance import row_sha256,stat_row_sha256
    conn=await asyncpg.connect(os.environ['SPORTSBET_TEST_DATABASE_URL'].replace('postgresql+psycopg://','postgresql://'))
    tx=conn.transaction();await tx.start()
    try:
        for table in ('nfl_snap_counts','player_stats','games'):
            await conn.execute('CREATE TEMP TABLE '+table+' (LIKE public.'+table+' INCLUDING DEFAULTS)')
        now=datetime(2026,9,29,tzinfo=timezone.utc)
        candidate=CANDIDATE|dict(relationship=relationship,unit='offense' if relationship=='teammate' else 'defense')
        for week in range(1,9):
            item=context_item(week,week*10,20 if week!=2 else 0,relationship);g=item['game'];stat=item['stat'];snap=item['snaps'][0]
            stat['source_record_sha256']=stat_row_sha256('nfl',stat)
            for table,row in (('games',g),('player_stats',stat)):
                await conn.execute('INSERT INTO '+table+' ('+','.join(row)+') VALUES ('+','.join('$'+str(i) for i in range(1,len(row)+1))+')',
                    *(date.fromisoformat(v) if k=='game_date' else datetime.fromisoformat(v) if k=='source_observed_at' else v for k,v in row.items()))
            if week==3:continue
            if week in (4,5,6,7):
                # Invalid positive rows cannot establish tenure. Keep the exact
                # target games but record only missing or zero participation.
                snap.update(offense_snaps=0,defense_snaps=0)
                snap['source_record_sha256']=row_sha256({k:v for k,v in snap.items() if not k.startswith('source_')})
            await conn.execute('INSERT INTO nfl_snap_counts ('+','.join(snap)+') VALUES ('+','.join('$'+str(i) for i in range(1,len(snap)+1))+')',
                *(datetime.fromisoformat(v) if k=='source_observed_at' else v for k,v in snap.items()))
        split=await _nfl_split(conn,'target',2024,date(2026,9,9),'pass_yds',15.5,'over',candidate,now)
        assert split['active']==dict(games=1,mean=10.0,hit_rate=0.0)
        assert split['absent']==dict(games=0,mean=None,hit_rate=None)
        assert split['unknown_games']==6 and split['evidence_version']=='recorded-participation-v3'
        await conn.execute('UPDATE player_stats SET passing_yards=NULL WHERE week=1')
        unknown=await _nfl_split(conn,'target',2024,date(2026,9,9),'pass_yds',15.5,'over',candidate,now)
        assert unknown['active']['games']==0 and unknown['unknown_games']==6
    finally:
        await tx.rollback();await conn.close()



@pytest.mark.serial
def test_explicit_cfb_recovery_locks_forecast_and_preserves_source_payload():
    import json
    import psycopg
    from tests.test_cfb_final_evidence import bundle,prediction,NOW
    from sportsbet.ingestion.cfb_final_evidence import inspect_bundle,plan_recovery
    from sportsbet.quant.nfl_final_recovery import apply_plan
    from sportsbet.ledger import verified_settlement_evidence,VERIFIED_SETTLEMENT_SOURCE
    url=os.environ['SPORTSBET_TEST_DATABASE_URL'];ledger=Ledger(database_url=url)
    p=prediction(game_id=uuid.uuid4().hex);p.pop('prediction_id');p.pop('outcome')
    key=ledger.record('explicit-cfb-recovery',p)
    evidence=inspect_bundle(bundle(),now=NOW)
    dsn=url.replace('postgresql+psycopg://','postgresql://',1)
    try:
        with psycopg.connect(dsn) as conn:
            conn.execute('SET LOCAL search_path TO analytics, public')
            before=conn.execute('SELECT payload FROM predictions WHERE id=%s',(key,)).fetchone()[0]
            p=json.loads(before)
            plan=plan_recovery([p|dict(prediction_id=key,outcome=None)],evidence)
            assert apply_plan(conn,plan,sport='cfb')==1
            payload,outcome,source,ref,observed,actual,proof=conn.execute(
                'SELECT payload,outcome,outcome_source,outcome_ref,outcome_observed_at,actual_value,outcome_evidence FROM predictions WHERE id=%s',(key,)).fetchone()
            assert payload==before and actual==0 and json.loads(outcome) is True
            assert source==VERIFIED_SETTLEMENT_SOURCE
            assert verified_settlement_evidence(p,True,source,ref,observed,actual,proof)
        with psycopg.connect(dsn) as conn:
            conn.execute('SET LOCAL search_path TO analytics, public')
            with pytest.raises(ValueError,match='re-preview'):
                apply_plan(conn,plan,sport='cfb')
            assert conn.execute('SELECT payload FROM predictions WHERE id=%s',(key,)).fetchone()[0]==before
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute('DELETE FROM analytics.predictions WHERE id=%s',(key,))


@pytest.mark.serial
def test_explicit_cfb_passing_rushing_recovery_writes_two_source_proofs_atomically():
    import json
    import psycopg
    from tests.test_cfb_final_evidence import _bundle_with_passing,prediction,NOW
    from sportsbet.ingestion.cfb_nonreceiving_evidence import inspect_bundle,plan_recovery
    from sportsbet.quant.nfl_final_recovery import apply_plan
    from sportsbet.ledger import verified_settlement_evidence,VERIFIED_SETTLEMENT_SOURCE

    url=os.environ['SPORTSBET_TEST_DATABASE_URL'];ledger=Ledger(database_url=url)
    scan='explicit-cfb-nonreceiving-'+uuid.uuid4().hex
    keys=[]
    for market,line,direction in (('pass_yds',254.5,'over'),('rush_yds',70.5,'under')):
        payload=prediction(game_id=scan,prop_type=market,line=line,direction=direction)
        payload.pop('prediction_id');payload.pop('outcome')
        keys.append(ledger.record(scan,payload))
    evidence=inspect_bundle(_bundle_with_passing(),now=NOW)
    dsn=url.replace('postgresql+psycopg://','postgresql://',1)
    try:
        with psycopg.connect(dsn) as conn:
            conn.execute('SET LOCAL search_path TO analytics, public')
            original=conn.execute('SELECT id,payload FROM predictions WHERE id=ANY(%s)',
                (keys,)).fetchall()
            plan=plan_recovery([json.loads(payload)|dict(prediction_id=key,outcome=None)
                for key,payload in original],evidence)
            assert len(plan['updates'])==2
            assert apply_plan(conn,plan,sport='cfb')==2
            stored=conn.execute('SELECT id,payload,outcome,outcome_source,outcome_ref, '
                'outcome_observed_at,actual_value,outcome_evidence FROM predictions '
                'WHERE id=ANY(%s)',(keys,)).fetchall()
            assert len(stored)==2
            before=dict(original)
            for key,payload,outcome,source,ref,observed,actual,proof in stored:
                assert payload==before[key] and json.loads(outcome) is True
                assert source==VERIFIED_SETTLEMENT_SOURCE
                assert verified_settlement_evidence(json.loads(payload),True,source,ref,
                    observed,actual,proof)
        with psycopg.connect(dsn) as conn:
            conn.execute('SET LOCAL search_path TO analytics, public')
            with pytest.raises(ValueError,match='re-preview'):
                apply_plan(conn,plan,sport='cfb')
    finally:
        with psycopg.connect(dsn) as conn:
            conn.execute('DELETE FROM analytics.predictions WHERE id=ANY(%s)',(keys,))


@pytest.mark.asyncio
async def test_model_paper_batch_preserves_protocol_identity_and_database_receipts(monkeypatch):
    from sportsbet.quant import model_selection_paper as paper
    from sportsbet.quant import cross_book_paper as storage
    url=os.environ['SPORTSBET_TEST_DATABASE_URL']
    ledger=Ledger(database_url=url);identity=uuid.uuid4().hex
    pool=await asyncpg.create_pool(url.replace('postgresql+psycopg://','postgresql://'),min_size=1,max_size=1)
    async with pool.acquire() as conn:
        now=await conn.fetchval('SELECT clock_timestamp()')
    payload=dict(game_id=identity,player='Paper Fixture',player_id='7',sport='nba',
        game_date=(now+timedelta(days=1)).date().isoformat(),home_team='Home',away_team='Away',
        prop_type='points',direction='over',line=20.5,sportsbook='book',american_odds=100,
        model_probability=.6,captured_at=now.isoformat(),
        game_start_time=(now+timedelta(days=1)).isoformat(),model_version=identity)
    key=ledger.record(identity,payload)
    body={'fixture':identity};encoded=storage.encode(body)
    prepared=[dict(protocol=protocol,sport='nba',game_id=identity,player_id='7',prediction_id=key,
        decision_at=now-timedelta(seconds=5),valid_until=now+timedelta(minutes=1),payload=encoded,
        payload_sha256=storage.digest(body)) for protocol in paper.PROTOCOL['policies'].values()]
    monkeypatch.setattr(paper,'prepare',lambda *_:prepared)
    try:
        await paper.record(pool,[],'nba')
        await paper.record(pool,[],'nba')  # immutable uniqueness makes retries idempotent
        async with pool.acquire() as conn:
            stored=await conn.fetch('SELECT protocol,recorded_at,decision_at,valid_until,payload_sha256 '
                'FROM analytics.paper_selections WHERE game_id=$1',identity)
        assert len(stored)==2
        assert {r['protocol'] for r in stored}==set(paper.PROTOCOL['policies'].values())
        assert all(r['decision_at']<=r['recorded_at']<r['valid_until'] for r in stored)
        assert all(r['recorded_at']>=now and r['payload_sha256']==storage.digest(body) for r in stored)
    finally:
        async with pool.acquire() as conn:
            await conn.execute('DELETE FROM analytics.paper_selections WHERE game_id=$1',identity)
            await conn.execute('DELETE FROM analytics.predictions WHERE scan_id=$1',identity)
            await conn.execute('DELETE FROM analytics.quotes WHERE identity=$1',ledger.quote_identity(payload))
        await pool.close()


@pytest.mark.asyncio
async def test_stat_only_event_capture_obeys_database_clock_and_event_boundary(monkeypatch):
    from sportsbet.quant import nfl_stat_only_paper as paper

    url=os.environ['SPORTSBET_TEST_DATABASE_URL'].replace(
        'postgresql+psycopg://','postgresql://',1)
    pool=await asyncpg.create_pool(url,min_size=1,max_size=1)
    scan_id=uuid.uuid4().hex
    games=[scan_id+suffix for suffix in ('a','b','c')]
    prediction_ids=[uuid.uuid4().hex for _ in games]
    try:
        async with pool.acquire() as conn:
            now=await conn.fetchval('SELECT clock_timestamp()')
            payloads=[]
            for game,captured,quoted in zip(games,
                    (now-timedelta(seconds=1),now-timedelta(seconds=401),
                     now+timedelta(seconds=15)),
                    (now-timedelta(seconds=2),now-timedelta(seconds=402),
                     now+timedelta(seconds=14))):
                payloads.append(dict(sport='nfl',game_id=game,player_id='7',
                    prop_type='receptions',captured_at=captured.isoformat(),
                    quote_time=quoted.isoformat(),
                    game_start_time=(now+timedelta(hours=1)).isoformat()))
            for prediction_id,payload in zip(prediction_ids,payloads):
                await conn.execute('INSERT INTO analytics.predictions(id,scan_id,payload) '
                    'VALUES($1,$2,$3)',prediction_id,scan_id,paper.encode(payload))
        # Exercise the SQL and server clock independently of the frozen model.
        monkeypatch.setattr(paper.shadow,'FROZEN_AT',
            (now-timedelta(minutes=1)).isoformat())
        monkeypatch.setattr(paper.shadow,'shadow_record',
            lambda _: {'status':'predicted'})
        first=await paper.capture(pool,scan_id,event_id=games[0])
        assert first['counts']=={'attempts':1,'predicted':1,'recorded':1}
        again=await paper.capture(pool,scan_id,event_id=games[0])
        assert again['counts']=={'attempts':1,'predicted':1,'late_or_existing':1}
        expired=await paper.capture(pool,scan_id,event_id=games[1])
        assert expired['counts']=={'attempts':1,'outside_pregame_window':1}
        future=await paper.capture(pool,scan_id,event_id=games[2])
        assert future['counts']=={'attempts':1,'predicted':1,'late_or_existing':1}
        async with pool.acquire() as conn:
            receipts=await conn.fetch('SELECT game_id,prediction_id,decision_at,valid_until, '
                'recorded_at,payload,payload_sha256 FROM analytics.paper_selections '
                'WHERE game_id=ANY($1::text[])',games)
        assert len(receipts)==1
        receipt=receipts[0]
        assert receipt['game_id']==games[0] and receipt['prediction_id']==prediction_ids[0]
        assert receipt['decision_at']<=receipt['recorded_at']<receipt['valid_until']
        assert receipt['payload_sha256']==paper.digest(receipt['payload'])
    finally:
        async with pool.acquire() as conn:
            await conn.execute('DELETE FROM analytics.paper_selections '
                'WHERE game_id=ANY($1::text[])',games)
            await conn.execute('DELETE FROM analytics.predictions WHERE scan_id=$1',scan_id)
        await pool.close()
