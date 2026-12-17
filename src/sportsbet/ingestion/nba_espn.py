"""Bounded ESPN fallback with verified NBA identifiers and protected official rows."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
from nba_api.stats.static.teams import get_teams
from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from sportsbet.db.models import NBAPlayerGameLog
from sportsbet.diagnostics import emit_failure
from sportsbet.ingestion.archive import write_archive
from sportsbet.ingestion.provenance import stat_row_sha256
from sportsbet.ingestion.nba_participation import prepare_participation, store_participation

CROSSWALKS = 'https://github.com/sportsdataverse/sportsdataverse-data/releases/download/nba_crosswalk'
ESPN = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba'


def _validation_error(stage: str, message: str, *,
                      crosswalk_kind: str | None = None,
                      crosswalk_eligibility: tuple[int, int, int, int] | None = None,
                      crosswalk_asset_sha256: str | None = None,
                      history_gap: dict | None = None) -> ValueError:
    """Identify an existing rejection without logging source text or identities."""
    error=ValueError(message)
    emit_failure(error,operation='nba_history_validation',stage=stage,
                 crosswalk_kind=crosswalk_kind,crosswalk_eligibility=crosswalk_eligibility,
                 crosswalk_asset_sha256=crosswalk_asset_sha256,history_gap=history_gap)
    return error


def index_rows(rows: list[dict], key: str, required: tuple[str, ...], method: str, year: int,
               *, crosswalk_kind: str | None = None, crosswalk_asset_sha256: str | None = None) -> dict:
    result={}
    exact_method=exact_confidence=required_fields=0
    allow_team_dates=(crosswalk_kind=='team' and method=='exact_name' and key=='espn_team_id'
                      and required==('nba_team_id','nba_team_abbreviation'))
    for row in rows:
        if row.get('season')!=str(year):
            raise _validation_error('crosswalk_season','Crosswalk season mismatch')
        confidence=row.get('match_confidence')
        row_method=row.get('match_method')
        team_dates=allow_team_dates and row_method=='game_dates'
        if row_method!=method and not team_dates:
            continue  # Never promote fuzzy/unmatched identifier suggestions.
        exact_method+=1
        if not isinstance(confidence,str) or re.fullmatch(r'1(?:\.0+)?',confidence) is None:
            continue  # Never promote fuzzy/unmatched identifier suggestions.
        exact_confidence+=1
        if not all(row.get(field) for field in (key,*required)):
            continue
        required_fields+=1
        identity=row[key]
        if team_dates:
            # Shared game dates alone do not prove team identity. Require the
            # independent NBA directory; final box scores still bind both IDs.
            nba_id=row['nba_team_id']
            official=_NBA_TEAM_IDENTITIES.get(nba_id) if isinstance(nba_id,str) else None
            mascot=row.get('espn_mascot')
            if (not isinstance(identity,str) or re.fullmatch(r'[1-9][0-9]*',identity) is None
                    or official is None or row['nba_team_abbreviation']!=official[0]
                    or not isinstance(mascot,str) or normalize_name(mascot)!=official[1]):
                raise _validation_error('crosswalk_team_conflict','Conflicting team crosswalk')
        if identity in result and any(result[identity][field]!=row[field] for field in required):
            raise _validation_error('crosswalk_identity','Ambiguous crosswalk identity')
        result[identity]=row
    if not result:
        eligibility=(len(rows),exact_method,exact_confidence,required_fields) if (
            crosswalk_kind=='team' and crosswalk_asset_sha256 is not None) else None
        raise _validation_error('crosswalk_empty','No verified crosswalk identities',
                                crosswalk_kind=crosswalk_kind,crosswalk_eligibility=eligibility,
                                crosswalk_asset_sha256=crosswalk_asset_sha256 if eligibility is not None else None)
    target_ids=[row[required[0]] for row in result.values()]
    if len(set(target_ids))!=len(target_ids):
        raise _validation_error('crosswalk_target','Crosswalk target has multiple source identities')
    return result


def normalize_name(name: str) -> str:
    return ''.join(c for c in unicodedata.normalize('NFD',name) if not unicodedata.combining(c)).casefold().strip()


_NBA_TEAM_IDENTITIES={str(team['id']):(team['abbreviation'],normalize_name(team['nickname']))
                      for team in get_teams()}


def official_names(rows) -> dict:
    names={}
    for identity,name in rows:
        names.setdefault(normalize_name(name),{})[int(identity)]=name
    return names


def _unflagged_non_participant(keys: list, entry: dict) -> bool:
    """ESPN sometimes lists a coach's-decision DNP without didNotPlay: minutes
    '--' and every other stat zero. A '--' row with any recorded stat stays invalid."""
    stats=entry.get('stats')
    if not isinstance(stats,list) or len(stats)!=len(keys):
        return False
    values=dict(zip(keys,stats))
    return values.get('minutes')=='--' and all(
        value in ('0','0-0') for key,value in values.items() if key!='minutes')


def parse_game(data: dict, season: int, game: dict, players: dict, teams: dict,
               source_hash: str, received: datetime, names: dict | None = None) -> list[dict]:
    header=data['header']
    competition,=header['competitions']
    if competition['status']['type']['completed'] is not True:
        raise _validation_error('game_finality','Expected a final box score')
    if header['season']['year']!=season+1 or header['season']['type']!=2:
        raise _validation_error('game_season','Expected the requested regular season')
    if str(header['id'])!=game['espn_game_id'] or not re.fullmatch(f'002{str(season)[-2:]}[0-9]{{5}}',game['nba_game_id']):
        raise _validation_error('game_identity','Box score does not match the NBA game identity')
    start=datetime.fromisoformat(competition['date'].replace('Z','+00:00'))
    if start.utcoffset() is None or start>received:
        raise _validation_error('game_time','Invalid final game timestamp')
    day=start.astimezone(ZoneInfo('America/New_York')).date()
    if str(day)!=game['game_date']:
        raise _validation_error('crosswalk_date','Crosswalk date mismatch')
    home,=[str(t['id']) for t in competition['competitors'] if t['homeAway']=='home']
    away,=[str(t['id']) for t in competition['competitors'] if t['homeAway']=='away']
    if (home,away)!=(game['home_espn_team_id'],game['away_espn_team_id']):
        raise _validation_error('crosswalk_team','Crosswalk team mismatch')
    if teams[home]['nba_team_id']!=game['nba_home_team_id'] or teams[away]['nba_team_id']!=game['nba_away_team_id']:
        raise _validation_error('crosswalk_team_conflict','Conflicting team crosswalk')
    if len(data['boxscore']['players'])!=2 or {str(t['team']['id']) for t in data['boxscore']['players']}!={home,away}:
        raise _validation_error('boxscore_teams','Incomplete box-score teams')
    if any(not re.fullmatch('[A-Z]{2,3}',teams[t]['nba_team_abbreviation']) for t in (home,away)):
        raise _validation_error('team_abbreviation','Invalid NBA team abbreviation')
    rows=[];seen=set()
    for team in data['boxscore']['players']:
        team_id=str(team['team']['id'])
        group,=team['statistics']
        if len(set(group['keys']))!=len(group['keys']):
            raise _validation_error('stat_keys','Duplicate box-score stat keys')
        count=0
        for entry in group['athletes']:
            if entry.get('didNotPlay') is True or _unflagged_non_participant(group['keys'],entry):
                continue
            mapping=players.get(str(entry['athlete']['id']))
            if not mapping and names is not None:
                matches=names.get(normalize_name(entry['athlete']['displayName']),{})
                if len(matches)==1:
                    identity,name=next(iter(matches.items()))
                    mapping={'nba_player_id':str(identity),'nba_player_name':name}
            if not mapping or not mapping['nba_player_id'].isdigit():
                raise _validation_error('player_unmapped','Participating player has no verified NBA identity')
            player_id=int(mapping['nba_player_id'])
            if not 0<player_id<=2147483647 or player_id in seen:
                raise _validation_error('player_identity','Invalid or duplicate NBA player identity')
            seen.add(player_id)
            values=dict(zip(group['keys'],entry['stats'],strict=True))
            stats={}
            for key in ('points','rebounds','assists','steals','blocks'):
                raw=values[key]
                if not isinstance(raw,str) or not re.fullmatch(r'[0-9]+',raw) or int(raw)>32767:
                    raise _validation_error('counting_stat','Missing or invalid counting stat')
                stats[key]=int(raw)
            threes=re.fullmatch(r'([0-9]+)-([0-9]+)',values['threePointFieldGoalsMade-threePointFieldGoalsAttempted'])
            if not threes or not int(threes[1])<=int(threes[2])<=32767:
                raise _validation_error('three_point_stat','Invalid three-point stat')
            stats['threes_made']=int(threes[1])
            minutes=values['minutes']
            if not re.fullmatch(r'[0-9]+(?::[0-5][0-9])?',minutes):
                raise _validation_error('playing_time','Missing or invalid playing time')
            pieces=minutes.split(':')
            stats['minutes']=int(pieces[0])+(int(pieces[1])/60 if len(pieces)==2 else 0)
            if stats['minutes']>999.9:
                raise _validation_error('playing_time_bounds','Playing time exceeds storage bounds')
            row=dict(player_id=player_id,player_name=mapping['nba_player_name'],
                game_id=game['nba_game_id'],game_date=day,season=season,
                team_abbreviation=teams[team_id]['nba_team_abbreviation'],is_home=team_id==home,
                opponent_team=teams[away if team_id==home else home]['nba_team_abbreviation'],
                **stats,source_provider='espn',source_sha256=source_hash,source_observed_at=received)
            row['source_record_sha256']=stat_row_sha256('nba',row)
            rows.append(row)
            count+=1
        if count<5:
            raise _validation_error('boxscore_participants','Incomplete participating-player box score')
    return rows


def store_rows(engine, rows: list[dict]) -> None:
    if not rows:
        return
    table=NBAPlayerGameLog.__table__
    participation=prepare_participation(rows)
    statement=insert(table)
    statement=statement.on_conflict_do_update(index_elements=['player_id','game_id'],
        set_={key:statement.excluded[key] for key in rows[0] if key not in ('player_id','game_id')},
        where=table.c.source_provider=='espn')
    # A failed batch never publishes partially refreshed history. NBA rows take priority.
    with engine.begin() as conn:
        incoming={(r['player_id'],r['game_id']) for r in rows}
        previous=set(conn.execute(select(table.c.player_id,table.c.game_id).where(
            table.c.source_provider=='espn',table.c.game_id.in_({r['game_id'] for r in rows}))).all())
        if not previous<=incoming:
            raise _validation_error('participant_removal','Provider removed a previously recorded participant; official reconciliation required')
        conn.execute(statement,rows)
        store_participation(conn,participation)


def refresh_recent(season: int, today: date, engine) -> dict:
    first=today-timedelta(days=6)
    sources=[];rows=[];processed=set()
    with httpx.Client(timeout=20,follow_redirects=True) as client:
        def fetch(url: str) -> tuple[str, str]:
            response=client.get(url)
            response.raise_for_status()
            if response.url.scheme!='https':
                raise _validation_error('source_https','Source requires HTTPS')
            digest=hashlib.sha256(response.content).hexdigest()
            sources.append(dict(url=url,retrieved_at=datetime.now(timezone.utc).isoformat(),sha256=digest,body=response.text))
            time.sleep(1)
            return response.text,digest

        year=season+1
        tables={};digests={}
        for kind in ('schedule','player','team'):
            body,digests[kind]=fetch(f'{CROSSWALKS}/nba_{kind}_crosswalk_{year}.csv')
            tables[kind]=list(csv.DictReader(io.StringIO(body)))
        games=index_rows(tables['schedule'],'espn_game_id',('nba_game_id','game_date','home_espn_team_id',
            'away_espn_team_id','nba_home_team_id','nba_away_team_id'),'both',year,crosswalk_kind='schedule')
        players=index_rows(tables['player'],'espn_athlete_id',('nba_player_id','nba_player_name'),
                           'exact_name',year,crosswalk_kind='player')
        teams=index_rows(tables['team'],'espn_team_id',('nba_team_id','nba_team_abbreviation'),
                         'exact_name',year,crosswalk_kind='team',crosswalk_asset_sha256=digests['team'])
        with engine.connect() as conn:
            known=set(conn.execute(text('SELECT game_id FROM nba_player_gamelogs WHERE season=:season GROUP BY game_id HAVING count(*)>=10 AND count(DISTINCT team_abbreviation)=2'),{'season':season}).scalars())
            identities=conn.execute(text("SELECT DISTINCT player_id,player_name FROM nba_player_gamelogs WHERE source_provider='nba' AND player_name IS NOT NULL")).all()
        names=official_names(identities)
        prefix='002'+str(season)[-2:]
        missing=[g for g in tables['schedule'] if g.get('nba_game_id','').startswith(prefix)
            and g['game_date']<str(first) and g['nba_game_id'] not in known]
        if missing:
            missing_ids={game['nba_game_id'] for game in missing}
            admitted_ids={game['nba_game_id'] for game in games.values()}
            valid_dates=[]
            invalid_dates=0
            for game in missing:
                value=game.get('game_date')
                try:
                    if type(value) is not str or len(value)!=10 or date.fromisoformat(value).isoformat()!=value:
                        raise ValueError('Noncanonical date')
                except (TypeError,ValueError):
                    invalid_dates+=1
                else:
                    valid_dates.append(value)
            gap=dict(
                season=season,
                window_start=str(first),
                missing_games=len(missing_ids),
                admitted_games=len(missing_ids & admitted_ids),
                unadmitted_games=len(missing_ids-admitted_ids),
                invalid_date_rows=invalid_dates,
                oldest_missing_date=min(valid_dates) if valid_dates else None,
                newest_missing_date=max(valid_dates) if valid_dates else None,
                schedule_asset_sha256=digests['schedule'],
                missing_game_ids_sha256=hashlib.sha256(json.dumps(
                    sorted(missing_ids),ensure_ascii=True,separators=(',', ':')
                ).encode('utf-8')).hexdigest(),
            )
            raise _validation_error('history_gap','History gap predates the seven-day fallback window; backfill required',
                                    history_gap=gap)
        for offset in range(7):
            day=first+timedelta(days=offset)
            board=json.loads(fetch(f'{ESPN}/scoreboard?dates={day:%Y%m%d}&limit=1000')[0])
            for event in board['events']:
                identity=str(event['id'])
                if identity in processed or event['status']['type']['completed'] is not True:
                    continue
                season_type=event['season']['type']
                if season_type not in (1,2,3,4,5):
                    raise _validation_error('season_type','Unknown ESPN season type')
                if season_type!=2:
                    continue
                if identity not in games or not identity.isdigit():
                    raise _validation_error('event_identity','Completed game has no verified NBA identity')
                if not games[identity]['nba_game_id'].startswith(prefix):
                    continue  # Exclude preseason, playoffs and the non-season Cup final.
                body,digest=fetch(f'{ESPN}/summary?event={identity}')
                parsed=parse_game(json.loads(body),season,games[identity],players,teams,digest,datetime.now(timezone.utc),names)
                if any(not first<=row['game_date']<=today for row in parsed):
                    raise _validation_error('boxscore_window','Box score is outside the requested window')
                rows.extend(parsed);processed.add(identity)
        pending=[g for g in games.values() if g['nba_game_id'].startswith(prefix)
            and str(first)<=g['game_date']<str(today) and g['nba_game_id'] not in known and g['espn_game_id'] not in processed]
        if pending:
            raise _validation_error('recent_final_history','Recent scheduled games have no verified final history')
    report=dict(provider='espn',season=season,checked_from=str(first),checked_through=str(today),
        games=len(processed),rows=len(rows),prior_game_count=len(known),captured_at=datetime.now(timezone.utc).isoformat(),
        scope='Seven-day final regular-season updates; verified crosswalk or unique official name identities. Existing NBA rows take priority.')
    archive=write_archive(dict(report=report,sources=sources,
        official_player_identities=[list(row) for row in identities],
        rows=[{key:value.isoformat() if isinstance(value,(date,datetime)) else value for key,value in row.items()} for row in rows]),
        directory=Path('.local/nba-refresh'))
    store_rows(engine,rows)
    return report | {'archive':str(archive)}
