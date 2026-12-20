from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import pytest
from sportsbet.cfb_public_settlement import Ledger as CfbLedger
from sportsbet.ledger import Ledger
from sportsbet.live_settlement_ledger import Ledger as LiveLedger
from sportsbet.graph.models import EVSignal, PropResult
from sportsbet.prop.arbitrage import make_prop_arbitrage_agent
from sportsbet.ingestion.prop_odds import PlayerPropSnapshotCreate
from sportsbet.quant.vig import american_to_raw_prob

def sig(player='A', direction='over', stake='0.02'):
    return EVSignal(ev_percentage=Decimal('.05'),expected_return=Decimal('.1'),true_probability=Decimal('.6'),
        implied_probability=Decimal('.5'),kelly_fraction=Decimal(stake),trade_plan=[],market_type='player_points',
        game_id='game',player_name=player,direction=direction)

def test_budget_survives_restart_and_deduplicates(tmp_path):
    path=tmp_path/'risk.sqlite'
    assert Ledger(path).reserve(sig(),20.5)[0]
    assert Ledger(path).reserve(sig(),20.5)[0]
    assert Ledger(path).reserve(sig('B'),20.5)[0]
    assert Ledger(path).reserve(sig('C'),20.5)==(False,'daily_exposure_limit')
    assert Ledger(path).reserve(sig(direction='under'),20.5)==(False,'correlated_exposure')

def test_concurrent_reservations_cannot_exceed_budget(tmp_path):
    ledger=Ledger(tmp_path/'risk.sqlite')
    with ThreadPoolExecutor(max_workers=6) as pool:
        result=list(pool.map(lambda i:ledger.reserve(sig(str(i)),20.5),range(12)))
    assert sum(ok for ok,_ in result)==2

def test_audit_records_rejected_and_pending_without_fabricated_results(tmp_path):
    ledger=Ledger(tmp_path/'audit.sqlite');now=datetime.now(timezone.utc)
    payload=dict(game_id='g',player='P',prop_type='points',direction='under',line=20.5,sportsbook='book',
        american_odds=100,model_probability=.6,accepted=False,stake_fraction=0,
        captured_at=now.isoformat(),game_start_time=(now+timedelta(hours=1)).isoformat())
    key=ledger.record('scan',payload)
    assert ledger.record('scan',payload)==key
    assert ledger.report()['pending_count']==1
    assert ledger.report()['roi'] is None
    ledger.settle({key:True})
    assert ledger.report()['brier_score'] is None
    assert ledger.report()['unverified_settlements']==1
    assert ledger.report(True)['sample_size']==0
    with pytest.raises(ValueError):ledger.settle({'unknown':False})


def test_event_prediction_batch_is_atomic(tmp_path):
    ledger=Ledger(tmp_path/'batch.sqlite');now=datetime.now(timezone.utc)
    base=dict(game_id='batch-game',player='A',prop_type='points',direction='over',line=20.5,
        sportsbook='book',american_odds=100,model_probability=.6,accepted=False,stake_fraction=0,
        captured_at=now.isoformat(),game_start_time=(now+timedelta(hours=1)).isoformat())
    keys=ledger.record_many('batch',[base,base|{'player':'B'}])
    assert len(keys)==len(set(keys))==2
    assert {row['player'] for row in ledger.predictions()}=={'A','B'}

    conflict=base|{'game_id':'rollback-game'}
    with pytest.raises(ValueError,match='different immutable evidence'):
        ledger.record_many('rollback',[conflict,conflict|{'model_probability':.7}])
    assert all(row['game_id']!='rollback-game' for row in ledger.predictions())


def test_report_bulk_loads_closing_quotes_instead_of_connecting_per_prediction(tmp_path,monkeypatch):
    ledger=Ledger(tmp_path/'report.sqlite');now=datetime.now(timezone.utc)
    base=dict(game_id='closing-game',prop_type='points',direction='over',line=20.5,
        sportsbook='book',american_odds=100,model_probability=.6,accepted=False,stake_fraction=0,
        captured_at=now.isoformat(),game_start_time=(now+timedelta(hours=2)).isoformat())
    ledger.record_many('entry',[base|{'player':f'Player {i}'} for i in range(12)])
    ledger.record_many('close',[(base|{'player':f'Player {i}',
        'captured_at':(now+timedelta(hours=1)).isoformat(),'american_odds':-150}) for i in range(12)])

    original=ledger.connect;connections=0
    def counted_connect():
        nonlocal connections
        connections+=1
        return original()
    monkeypatch.setattr(ledger,'connect',counted_connect)

    report=ledger.report()
    assert report['sample_size']==12 and report['pending_count']==12
    assert report['clv_mean'] is not None
    assert connections==2


def test_manual_settlement_cli_hashes_the_exact_input_file(tmp_path,monkeypatch,capsys):
    path=tmp_path/'audit.sqlite';ledger=Ledger(path);now=datetime.now(timezone.utc)
    key=ledger.record('scan',dict(game_id='g',player='P',prop_type='points',direction='over',
        line=20.5,sportsbook='book',american_odds=100,model_probability=.6,
        captured_at=now.isoformat(),game_start_time=(now+timedelta(hours=1)).isoformat()))
    raw=json.dumps({key:True},indent=2).encode();outcomes=tmp_path/'outcomes.json';outcomes.write_bytes(raw)
    monkeypatch.setattr('sys.argv',['ledger','--path',str(path),'--settlements',str(outcomes)])
    from sportsbet.ledger import main
    main();capsys.readouterr()
    row=Ledger(path).predictions()[0]
    assert row['outcome_source']=='manual'
    assert row['outcome_ref']=='sha256:'+hashlib.sha256(raw).hexdigest()


def test_claimed_automatic_outcomes_require_retained_evidence(tmp_path):
    ledger=Ledger(tmp_path/'audit.sqlite');now=datetime.now(timezone.utc)
    key=ledger.record('scan',dict(game_id='g',player='P',prop_type='points',direction='over',
        line=20.5,sportsbook='book',american_odds=100,model_probability=.6,
        captured_at=now.isoformat(),game_start_time=(now+timedelta(hours=1)).isoformat()))
    ledger.settle({key:True},source='espn_final_stats',source_ref='legacy')
    legacy=ledger.report()
    assert legacy['settled_count']==0 and legacy['pending_count']==1
    assert legacy['unverified_settlements']==1
    with pytest.raises(ValueError,match='evidence'):
        ledger.settle({key:True},source='observed_final_stats',source_ref='verified')

@pytest.mark.parametrize('side', ['over','under'])
async def test_sample_gate_and_synthetic_prices_apply_to_both_sides(side):
    q=PlayerPropSnapshotCreate(sport='nba',player_name='P',sportsbook='book',prop_type='player_points',
        side=side.title(),line=Decimal('20.5'),price=100,implied_probability=Decimal('.5'))
    state=dict(player_name='P',prop_type='points',prop_line=Decimal('20.5'),prop_side=side,
        nba_prop_result=PropResult(true_probability=Decimal('.6') if side=='over' else Decimal('.4'),sample_size=2),
        player_prop_snapshots=[q])
    assert (await make_prop_arbitrage_agent(sport='nba')(state))['gate_reason']=='insufficient_sample'
    state['nba_prop_result'].sample_size=50
    q.sportsbook='prizepicks'
    assert (await make_prop_arbitrage_agent(sport='nba')(state))['gate_reason']=='synthetic_price'

async def test_under_push_probability_and_return_are_not_overstated():
    q=PlayerPropSnapshotCreate(sport='nba',player_name='P',sportsbook='book',prop_type='player_points',
        side='Under',line=Decimal('20'),price=200,implied_probability=american_to_raw_prob(200))
    state=dict(player_name='P',prop_type='points',prop_line=Decimal('20'),prop_side='under',
        nba_prop_result=PropResult(true_probability=Decimal('.5'),push_probability=Decimal('.1'),sample_size=50,
            confidence_interval=(Decimal('.45'),Decimal('.55'))),
        player_prop_snapshots=[q])
    s=(await make_prop_arbitrage_agent(sport='nba')(state))['ev_signal']
    assert s.true_probability==Decimal('.4')
    assert s.expected_return==Decimal('.3')
    assert s.confidence_interval==(Decimal('.35'),Decimal('.45'))
    assert float(s.kelly_fraction)==pytest.approx(1/48)

async def test_scanner_routes_both_sides_through_shared_agent():
    import runpy
    from pathlib import Path
    from sportsbet.graph.graph import create_graph
    ns=runpy.run_path(str(Path(__file__).resolve().parents[1]/'scan_game_ev.py'))
    async def quant(state):
        return {'nba_prop_result':PropResult(true_probability=Decimal('.6'),sample_size=50,
            confidence_interval=(Decimal('.55'),Decimal('.65')))}
    graph=create_graph(nba_quant_node=quant,prop_arbitrage_node=make_prop_arbitrage_agent(sport='nba'))
    quotes=[PlayerPropSnapshotCreate(sport='nba',player_name='Test Player',sportsbook='book',
        prop_type='player_points',side=side,line=Decimal('20.5'),price=price,implied_probability=american_to_raw_prob(price))
        for side,price in [('Over',-110),('Under',200)]]
    rows=await ns['run_ev_for_player'](pool=None,graph=graph,all_snapshots=quotes,
        player_name='Test Player',player_id='1',home_team='LAL',away_team='BOS',thread_id='test')
    assert {r['direction'] for r in rows}=={'over','under'}
    for row in rows:
        assert isinstance(row['ev'],EVSignal)
        assert row['ev'].direction==row['direction']
        assert row['ev'].game_id
        assert row['quote'].side.lower()==row['direction']


def test_report_filters_prospective_entry_time_before_deduplication(tmp_path):
    ledger = Ledger(tmp_path / 'prospective.sqlite')
    now = datetime(2026, 9, 23, 12, tzinfo=timezone.utc)
    base = dict(game_id='g', player='P', prop_type='points', direction='over',
                line=20.5, sportsbook='book', american_odds=-110,
                model_probability=.6, accepted=False, stake_fraction=0,
                game_start_time=(now+timedelta(hours=2)).isoformat())
    ledger.record_many('scan', [base | {'player':'Old', 'captured_at':now.isoformat()},
                                base | {'player':'New',
                                        'captured_at':(now+timedelta(minutes=10)).isoformat()}])
    assert ledger.report()['sample_size'] == 2
    result = ledger.report(captured_after=(now+timedelta(minutes=5)).isoformat())
    assert result['sample_size'] == 1
    assert result['pending_count'] == 1
    assert result['captured_after'] == (now+timedelta(minutes=5)).isoformat()
    with pytest.raises(ValueError):
        ledger.report(captured_after='2026-09-23T12:05:00')


def test_settlement_batches_large_cohort_atomically(tmp_path):
    ledger=Ledger(tmp_path/'settlement-batches.sqlite')
    now=datetime.now(timezone.utc)
    base=dict(game_id='batch-game',player='Player',player_id='7',sport='nba',
        game_date=(now+timedelta(days=1)).date().isoformat(),home_team='Home',away_team='Away',
        prop_type='points',direction='over',sportsbook='book',american_odds=100,
        model_probability=.6,captured_at=now.isoformat(),
        game_start_time=(now+timedelta(days=1)).isoformat())
    keys=ledger.record_many('batch-scan',[base|{'line':i+.5} for i in range(260)])
    with pytest.raises(ValueError,match='Unknown prediction ID'):
        ledger.settle({**{key:True for key in keys},'missing-id':True})
    assert all(row['outcome'] is None for row in ledger.predictions())
    ledger.settle({key:True for key in keys})
    assert len(ledger.predictions())==260
    assert all(row['outcome'] is True for row in ledger.predictions())


@pytest.mark.parametrize('kind', [CfbLedger, LiveLedger])
def test_shared_records_reads_the_table_once_with_identical_results(tmp_path, monkeypatch, kind):
    ledger = kind(tmp_path / 'shared.sqlite')
    now = datetime.now(timezone.utc)
    base = dict(game_id='g', prop_type='points', direction='over', line=20.5, sportsbook='book',
                american_odds=100, model_probability=.6, accepted=False, stake_fraction=0,
                captured_at=now.isoformat(), game_start_time=(now+timedelta(hours=1)).isoformat())
    ledger.record_many('first', [base | {'player': player} for player in 'CAB'])
    expected = (ledger.report(), ledger.report(True), ledger.predictions())

    original = Ledger._prediction_records
    reads = []
    monkeypatch.setattr(Ledger, '_prediction_records',
                        lambda self, **kwargs: reads.append(kwargs) or original(self, **kwargs))
    with ledger.shared_records():
        assert reads == []  # Loading belongs to the first use, inside its diagnostic stage.
        assert (ledger.report(), ledger.report(True), ledger.predictions()) == expected
        assert len(reads) == 1
        ledger.record('second', base | {'player': 'D'})
        assert len(ledger.predictions()) == 3
    assert len(ledger.predictions()) == 4


def test_shared_records_are_dropped_after_a_failure(tmp_path):
    ledger = LiveLedger(tmp_path / 'failed.sqlite')
    with pytest.raises(RuntimeError, match='publication failed'):
        with ledger.shared_records():
            assert ledger.predictions() == []
            raise RuntimeError('publication failed')
    now = datetime.now(timezone.utc)
    ledger.record('scan', dict(game_id='g', player='P', prop_type='points', direction='over', line=20.5,
        sportsbook='book', american_odds=100, model_probability=.6, accepted=False, stake_fraction=0,
        captured_at=now.isoformat(), game_start_time=(now+timedelta(hours=1)).isoformat()))
    assert len(ledger.predictions()) == 1
