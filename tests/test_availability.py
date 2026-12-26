from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx
import pytest

from sportsbet.prop.availability import (blocks_unadjusted_teammate_context,
                                         fetch_event_availability, injury_report, player_availability)


def context():
    return dict(status='observed',captured_at=datetime.now(timezone.utc).isoformat(),
                source_url='https://site.api.espn.com/apis/site/v2/sports/football/nfl/injuries',
                source_sha256='a'*64,teams=[dict(abbreviation='KC',roster_names=['Player','Teammate'],reports=[],
                    roster_statuses={'Player':'Active','Teammate':'Active'},roster_source_url='roster',roster_source_sha256='b'*64)])


def test_availability_never_infers_healthy_or_boosts_probability():
    now=datetime.now(timezone.utc)
    data=context()
    evidence,reason=player_availability(data,'Player',now)
    assert reason is None and evidence['subject_status']=='Not listed on injury report'
    assert evidence['probability_adjusted'] is False
    data['teams'][0]['reports']=[dict(player='Teammate',status='Out',position='WR',reported_at=now.isoformat())]
    evidence,reason=player_availability(data,'Player',now)
    assert reason=='teammate_availability_unmodeled' and evidence['teammates'][0]['status']=='Out'
    assert player_availability(data,'Teammate',now)[1]=='player_availability_risk'
    assert player_availability(data,'Unknown',now)[1]=='roster_unconfirmed'
    data['captured_at']=(now-timedelta(hours=2)).isoformat()
    assert player_availability(data,'Player',now)[1]=='availability_unavailable'
    assert player_availability(None,'Player',now)[1]=='availability_unavailable'
    data=context();data['teams'][0]['roster_statuses']['Player']='Inactive'
    assert player_availability(data,'Player',now)[1]=='player_availability_risk'
    data=context();data['status']='partial'
    data['teams'].append(dict(abbreviation='OTHER',roster_names=['Opponent'],injury_coverage='unavailable'))
    evidence, reason = player_availability(data,'Player',now)
    assert reason is None
    assert evidence['opponent_team']=='OTHER' and evidence['opponent_injury_coverage']=='unavailable'
    assert player_availability(data,'Opponent',now)[1]=='availability_unavailable'


def test_only_confirmed_acute_teammate_absences_block_the_baseline():
    assert blocks_unadjusted_teammate_context({'status':'Out'})
    assert blocks_unadjusted_teammate_context({'status':'Inactive','relationship':'teammate'})
    assert blocks_unadjusted_teammate_context({'status':'Doubtful','relationship':'teammate'})
    assert not blocks_unadjusted_teammate_context({'status':'Questionable','relationship':'teammate'})
    assert not blocks_unadjusted_teammate_context({'status':'Injured Reserve','relationship':'teammate'})
    assert not blocks_unadjusted_teammate_context({'status':'Out','relationship':'opponent'})


@pytest.mark.parametrize('status,expected_reason', [('Active',None),('Out','player_availability_risk')])
def test_old_subject_report_date_remains_distinct_from_fresh_capture(status,expected_reason):
    now=datetime(2026,6,14,15,tzinfo=timezone.utc)
    data=context();data['captured_at']=now.isoformat()
    report=injury_report('Player','WR',dict(status=status,date='2020-02-03T04:05Z'),now)
    data['teams'][0]['reports']=[report]
    evidence,reason=player_availability(data,'Player',now)
    assert evidence['subject_reported_at']==report['reported_at']=='2020-02-03T04:05:00+00:00'
    assert evidence['captured_at']==now.isoformat()!=evidence['subject_reported_at']
    assert evidence['status']=='observed' and evidence['roster_confirmed'] is True
    assert evidence['subject_status']==status and reason==expected_reason
    assert evidence['probability_adjusted'] is False and evidence['teammates']==[]
    data['teams'][0]['reports']=[report|dict(reported_at=now.isoformat())]
    recent,recent_reason=player_availability(data,'Player',now)
    assert recent_reason==reason
    assert {key:value for key,value in recent.items() if key!='subject_reported_at'}=={
        key:value for key,value in evidence.items() if key!='subject_reported_at'}


@pytest.mark.parametrize('report,expected_status,expected_reason', [
    (None,'Not listed on injury report',None),
    (dict(player='Player',status='Active',position='WR'),'Active',None),
    (dict(player='Player',status='Out',position='WR'),'Out','player_availability_risk'),
])
def test_missing_or_legacy_subject_report_date_is_unknown(report,expected_status,expected_reason):
    now=datetime(2026,6,14,15,tzinfo=timezone.utc)
    data=context();data['captured_at']=now.isoformat()
    data['teams'][0]['reports']=[] if report is None else [report]
    evidence,reason=player_availability(data,'Player',now)
    assert evidence['subject_reported_at'] is None
    assert evidence['captured_at']==now.isoformat()
    assert evidence['status']=='observed' and evidence['roster_confirmed'] is True
    assert evidence['subject_status']==expected_status and reason==expected_reason
    assert evidence['probability_adjusted'] is False and evidence['teammates']==[]


@pytest.mark.parametrize('sport,missing_team',[('nfl',False),('nba',False),('nba',True),('cfb',False),('cfb',True)])
@pytest.mark.parametrize('photo',[True,False,None,'invalid'])
async def test_exact_team_rosters_and_archived_response_hashes(sport,missing_team,photo,tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    now=datetime.now(timezone.utc).isoformat()
    teams=[dict(id=str(i),displayName=name,abbreviation=name) for i,name in enumerate(['Home','Away'],1)]
    requests=[]
    def handle(request):
        requests.append(str(request.url))
        body=dict(status='success',timestamp=now)
        if request.url.path.endswith('/teams'):
            body['sports']=[dict(leagues=[dict(teams=[dict(team=t) for t in teams])])]
        elif request.url.path.endswith('/injuries'):
            body['injuries']=[dict(id=t['id'],displayName=t['displayName'],injuries=[]) for t in (teams[:1] if missing_team else teams)]
        else:
            identity=request.url.path.split('/')[-2]
            body['team']=dict(id=identity)
            image_sport='college-football' if sport=='cfb' else sport
            athletes=[dict(id='123',headshot={'href':f'https://a.espncdn.com/i/headshots/{image_sport}/players/full/123.png'},displayName='Player' if identity=='1' else 'Opponent',status={'name':'Active'})]
            if photo is False:athletes[0].pop('headshot')
            elif photo is None:athletes[0]['headshot']=None
            elif photo=='invalid':athletes[0]['headshot']='not-an-object'
            athletes[0]['position']=None  # Optional presentation metadata may be absent.
            body['athletes']=[dict(items=athletes)] if sport in ('nfl','cfb') else athletes
        return httpx.Response(200,json=body)
    original=httpx.AsyncClient
    with patch('sportsbet.prop.availability.httpx.AsyncClient',lambda **kwargs:original(**kwargs,transport=httpx.MockTransport(handle))):
        result=await fetch_event_availability(dict(id='event',home_team='Home',away_team='Away'),sport)
        assert result['status']==('partial' if missing_team else 'observed') and len(result['source_sha256'])==64
        assert player_availability(result,'Player',datetime.now(timezone.utc))[0]['team']=='Home'
        image_sport='college-football' if sport=='cfb' else sport
        evidence=player_availability(result,'Player',datetime.now(timezone.utc),sport=sport)[0]
        assert evidence['player_id']=='123'
        assert evidence['opponent_team']=='Away'
        assert evidence['opponent_injury_coverage']==('unavailable' if missing_team else 'observed')
        if photo is True:assert evidence['player_image_url']==f'https://a.espncdn.com/i/headshots/{image_sport}/players/full/123.png'
        else:assert 'player_image_url' not in evidence
        assert player_availability(result,'Opponent',datetime.now(timezone.utc))[0]['status']==('unavailable' if missing_team else 'observed')
        assert len(list((tmp_path/'.local/availability').glob('*.json')))==1
        result=await fetch_event_availability(dict(id='event',home_team='Wrong',away_team='Away'),sport)
        assert result['status']=='unavailable'
    assert len(requests)==6
    directories=[url for url in requests if url.split('?')[0].endswith('/teams')]
    assert len(directories)==2
    assert all(('limit=1000' in url)==(sport=='cfb') for url in directories)
    rosters=[url for url in requests if url.split('?')[0].endswith('/roster')]
    assert len(rosters)==2
    assert all(url.endswith('?limit=1000')==(sport=='cfb') for url in rosters)


async def test_provider_denial_is_unknown_not_empty_healthy_report():
    original=httpx.AsyncClient
    with patch('sportsbet.prop.availability.httpx.AsyncClient',lambda **kwargs:original(**kwargs,transport=httpx.MockTransport(lambda r:httpx.Response(403)))):
        result=await fetch_event_availability(dict(id='event',home_team='Home',away_team='Away'),'nfl')
    assert result['status']=='unavailable'


@pytest.mark.parametrize('sport', ['nfl', 'nba'])
@pytest.mark.parametrize('league_mode', ['omitted', 'denied', 'observed'])
async def test_roster_injuries_cover_omitted_reports_without_inventing_healthy_lineup(
    sport, league_mode, tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    now = datetime.now(timezone.utc).isoformat()
    teams = [dict(id=str(i), displayName=name, abbreviation=name)
             for i, name in enumerate(['Home', 'Away'], 1)]
    def handle(request):
        body = dict(status='success', timestamp=now)
        if request.url.path.endswith('/teams'):
            body['sports'] = [dict(leagues=[dict(teams=[dict(team=t) for t in teams])])]
        elif request.url.path.endswith('/injuries'):
            if league_mode=='denied':
                return httpx.Response(403)
            body['injuries'] = [dict(id=t['id'], displayName=t['displayName'], injuries=[])
                               for t in teams] if league_mode=='observed' else []
        else:
            identity = request.url.path.split('/')[-2]
            body['team'] = dict(id=identity)
            athletes = [dict(displayName='Player' if identity=='1' else 'Opponent',
                position={'abbreviation':'QB' if sport=='nfl' else 'PG'},
                status={'name':'Active'}, injuries=[])]
            if identity=='1':
                athletes.append(dict(displayName='Teammate', position={'abbreviation':'RB'},
                    status={'name':'Active'}, injuries=[dict(status='Questionable', date=now)]))
            body['athletes'] = [dict(items=athletes)] if sport=='nfl' else athletes
        return httpx.Response(200, json=body)
    original = httpx.AsyncClient
    with patch('sportsbet.prop.availability.httpx.AsyncClient',
        lambda **kwargs: original(**kwargs, transport=httpx.MockTransport(handle))):
        result = await fetch_event_availability(dict(id='event', home_team='Home', away_team='Away'), sport)
    assert result['status']=='observed'
    evidence, reason = player_availability(result, 'Player', datetime.now(timezone.utc))
    assert reason is None  # Questionable is disclosed context, not a confirmed absence.
    if league_mode!='observed':
        assert evidence['source_url']==evidence['roster_source_url']
        assert evidence['source_sha256']==evidence['roster_source_sha256']
    assert evidence['teammates'][0]['status']=='Questionable'
    assert evidence['probability_adjusted'] is False
    assert player_availability(result, 'Teammate', datetime.now(timezone.utc))[1]=='player_availability_risk'
    opponent, reason = player_availability(result, 'Opponent', datetime.now(timezone.utc))
    assert reason is None and opponent['subject_status']=='Not listed on injury report'
    assert len(list((tmp_path/'.local/availability').glob('*.json')))==1


@pytest.mark.parametrize('defect', ['missing_array','null_array','future_date','naive_date','duplicate','conflict','stale','wrong_team'])
async def test_roster_fallback_rejects_incomplete_or_conflicting_evidence(defect, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    now = datetime.now(timezone.utc)
    def handle(request):
        body = dict(status='success', timestamp=now.isoformat())
        if request.url.path.endswith('/teams'):
            body['sports'] = [dict(leagues=[dict(teams=[dict(team=dict(id=str(i), displayName=name,
                abbreviation=name)) for i,name in enumerate(['Home','Away'],1)])])]
        elif request.url.path.endswith('/injuries'):
            body['injuries'] = [] if defect!='conflict' else [dict(id='1', displayName='Home', injuries=[
                dict(status='Active', date=now.isoformat(), athlete=dict(displayName='Player',
                    team={'id':'1'}, position={'abbreviation':'QB'}))])]
        else:
            identity = request.url.path.split('/')[-2]
            body['team'] = dict(id='9' if defect=='wrong_team' else identity)
            report = dict(status='Out', date=(now+timedelta(minutes=1)).isoformat() if defect=='future_date'
                else now.replace(tzinfo=None).isoformat() if defect=='naive_date' else now.isoformat())
            athlete = dict(displayName='Player' if identity=='1' else 'Opponent', position={'abbreviation':'QB'},
                status={'name':'Active'}, injuries=[report,report] if defect=='duplicate' else [report])
            if defect=='missing_array':
                del athlete['injuries']
            if defect=='null_array':
                athlete['injuries']=None
            if defect=='stale':
                body['timestamp']=(now-timedelta(hours=2)).isoformat()
            body['athletes']=[dict(items=[athlete])]
        return httpx.Response(200,json=body)
    original=httpx.AsyncClient
    with patch('sportsbet.prop.availability.httpx.AsyncClient',
        lambda **kwargs:original(**kwargs,transport=httpx.MockTransport(handle))):
        result=await fetch_event_availability(dict(id='event',home_team='Home',away_team='Away'),'nfl')
    assert result['status'] in ('partial','unavailable')
    assert player_availability(result,'Player',now)[1]=='availability_unavailable'


def cfb_identity_context():
    data=context()
    roster='https://site.api.espn.com/apis/site/v2/sports/football/college-football/teams/324/roster'
    data['source_url']='https://site.api.espn.com/apis/site/v2/sports/football/college-football/injuries'
    data['teams']=[dict(abbreviation='CCU',roster_names=['Dominic Lee-Knicely'],
        roster_ids={'5203477':'Dominic Lee-Knicely'},roster_statuses={'Dominic Lee-Knicely':'Active'},
        reports=[],injury_coverage='observed',roster_source_url=roster,roster_source_sha256='b'*64,
        injury_source_url=roster,injury_source_sha256='b'*64)]
    return data


def test_cfb_shared_espn_id_binds_roster_alias_without_probability_adjustment():
    data=cfb_identity_context();now=datetime.now(timezone.utc)
    evidence,reason=player_availability(data,'Dominic Knicely',now,player_id='5203477',sport='cfb')
    assert reason is None and evidence['status']=='observed'
    assert evidence['player_id']=='5203477' and evidence['roster_player_name']=='Dominic Lee-Knicely'
    assert evidence['identity_source_url']==evidence['roster_source_url']
    assert evidence['identity_source_sha256']==evidence['roster_source_sha256']
    assert evidence['probability_adjusted'] is False
    data['teams'][0]['reports']=[dict(player='Dominic Lee-Knicely',status='Out',position='RB',reported_at=now.isoformat())]
    assert player_availability(data,'Dominic Knicely',now,player_id='5203477',sport='cfb')[1]=='player_availability_risk'
    assert player_availability(cfb_identity_context(),'Dominic Knicely',now,player_id='5203477')[0]['status']=='unavailable'


@pytest.mark.parametrize('mutation',['missing_id','duplicate_id','wrong_sport_source','untrusted_source','bad_hash','missing_name','incomplete_injury','stale'])
def test_cfb_roster_id_binding_rejects_incomplete_or_conflicting_evidence(mutation):
    data=cfb_identity_context();team=data['teams'][0];now=datetime.now(timezone.utc)
    if mutation=='missing_id':team['roster_ids']={}
    elif mutation=='duplicate_id':data['teams'].append(dict(team))
    elif mutation=='wrong_sport_source':team['roster_source_url']=team['roster_source_url'].replace('college-football','nfl')
    elif mutation=='untrusted_source':team['roster_source_url']+='?unverified=1'
    elif mutation=='bad_hash':team['roster_source_sha256']='bad'
    elif mutation=='missing_name':team['roster_names']=[]
    elif mutation=='incomplete_injury':team['injury_coverage']='unavailable'
    else:data['captured_at']=(now-timedelta(hours=2)).isoformat()
    # Even the exact current display name cannot rescue missing/conflicting ID evidence.
    evidence,reason=player_availability(data,'Dominic Lee-Knicely',now,player_id='5203477',sport='cfb')
    assert evidence['status']=='unavailable' and reason in ('roster_unconfirmed','availability_unavailable')


@pytest.mark.parametrize('identity',['', '05203477', 'abc', 5203477])
def test_cfb_history_ids_are_explicit_canonical_strings(identity):
    assert player_availability(cfb_identity_context(),'Dominic Lee-Knicely',datetime.now(timezone.utc),
        player_id=identity,sport='cfb')[1]=='availability_unavailable'


@pytest.mark.parametrize('stale',[False,True])
async def test_cfb_full_roster_includes_subject_and_injury_after_default_cutoff(tmp_path,monkeypatch,stale):
    monkeypatch.chdir(tmp_path)
    now=datetime.now(timezone.utc)
    requests=[]
    def handle(request):
        requests.append(str(request.url))
        body=dict(status='success',timestamp=now.isoformat())
        if request.url.path.endswith('/teams'):
            body['sports']=[dict(leagues=[dict(teams=[dict(team=dict(id=str(i),displayName=n,abbreviation=n))
                for i,n in enumerate(['Home','Away'],1)])])]
        elif request.url.path.endswith('/injuries'):
            body['injuries']=[]
        else:
            team=request.url.path.split('/')[-2]
            if stale:body['timestamp']=(now-timedelta(hours=2)).isoformat()
            body['team']={'id':team}
            athletes=[dict(id=str(int(team)*1000+i),displayName=f'Player {team}-{i}',
                status={'name':'Active'},position={'abbreviation':'WR'},injuries=[]) for i in range(102)]
            athletes[-1]['injuries']=[dict(status='Out',date=now.isoformat())]
            # Emulate the observed provider truncation unless the limit is explicit.
            body['athletes']=[dict(items=athletes[:int(request.url.params.get('limit','100'))])]
        return httpx.Response(200,json=body)
    original=httpx.AsyncClient
    with patch('sportsbet.prop.availability.httpx.AsyncClient',
        lambda **kwargs:original(**kwargs,transport=httpx.MockTransport(handle))):
        result=await fetch_event_availability(dict(id='full-roster',home_team='Home',away_team='Away'),'cfb')
    if stale:
        assert result['status']=='unavailable'
        return
    assert result['status']=='observed'
    assert len(result['teams'][0]['roster_ids'])==102
    evidence,reason=player_availability(result,'Player 1-100',now,player_id='1100',sport='cfb')
    assert evidence['roster_confirmed'] and evidence['player_id']=='1100'
    assert reason=='teammate_availability_unmodeled'
    assert evidence['roster_source_url'].endswith('/roster?limit=1000')
    assert evidence['source_url']==evidence['roster_source_url']
    assert evidence['source_sha256']==evidence['roster_source_sha256']
    assert evidence['teammates'][0]['player']=='Player 1-101'
    assert player_availability(result,'Player 1-101',now,player_id='1101',sport='cfb')[1]=='player_availability_risk'
    assert len(requests)==4  # Same directory, injury, and two roster requests.
    import hashlib,json
    archive=json.loads(next((tmp_path/'.local/availability').glob('*.json')).read_text(encoding='utf-8'))
    source=next(s for s in archive['sources'] if s['url']==evidence['roster_source_url'])
    assert hashlib.sha256(source['response_text'].encode()).hexdigest()==evidence['roster_source_sha256']


@pytest.mark.parametrize('query',['?limit=100','?limit=1000&extra=1','?limit=1000&limit=100','?limit=1000#fragment'])
def test_cfb_extended_roster_allows_only_committed_limit(query):
    data=cfb_identity_context();data['teams'][0]['roster_source_url']+=query
    assert player_availability(data,'Dominic Knicely',datetime.now(timezone.utc),player_id='5203477',sport='cfb')[0]['status']=='unavailable'

@pytest.mark.parametrize('sport',['nfl','nba','cfb'])
@pytest.mark.parametrize('fault',[None,'ambiguous','invalid_id','invalid_source','invalid_digest','unmatched'])
def test_roster_id_does_not_depend_on_photos_and_requires_exact_committed_binding(sport,fault):
    from sportsbet.prop.availability import BASES,_roster_athlete_id
    team=dict(roster_ids={'123':'Player'},roster_source_url=BASES[sport]+'/teams/12/roster',roster_source_sha256='a'*64)
    if fault=='ambiguous':team['roster_ids']['456']='Player'
    if fault=='invalid_id':team['roster_ids']={'0':'Player'}
    if fault=='invalid_source':team['roster_source_url']='https://attacker.invalid/roster'
    if fault=='invalid_digest':team['roster_source_sha256']='invalid'
    if fault=='unmatched':team['roster_ids']={'123':'Another Player'}
    assert _roster_athlete_id(team,'Player',sport)==('123' if fault is None else None)
    if fault is None and sport=='cfb':
        team['roster_source_url']+='?limit=1000'
        assert _roster_athlete_id(team,'Player',sport)=='123'


def test_verified_roster_identity_rejects_a_different_portrait_athlete():
    from sportsbet.prop.availability import BASES
    data=context();team=data['teams'][0]
    team.update(roster_ids={'123':'Player'},roster_source_url=BASES['nfl']+'/teams/12/roster',
        portraits={'Player':dict(player_id='999',player_image_url='https://a.espncdn.com/i/headshots/nfl/players/full/999.png')})
    evidence,reason=player_availability(data,'Player',datetime.now(timezone.utc))
    assert reason is None and evidence['player_id']=='123' and 'player_image_url' not in evidence
