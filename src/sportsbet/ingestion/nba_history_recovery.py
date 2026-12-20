"""Explicit, pinned recovery of missing NBA finals; never an automatic fallback.

This command does not collect quotes, publish refresh success, or modify a model.
Source packages remain in .local/nba-history-recovery, outside public staging.
Saved sources are reparsed, and newly admitted rows are observed at recovery time.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import csv
from datetime import date, datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import re
import stat
import time
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import text

from sportsbet.diagnostics import emit_failure, failure_stage
from sportsbet.ingestion import nba_espn
from sportsbet.ingestion.archive import write_archive


MAX_GAMES = 500
MAX_SOURCE_BYTES = 8 * 1024 * 1024
# 500 summaries at ~0.45 MiB each, plus ~14% JSON escaping in the saved package.
MAX_TOTAL_BYTES = 320 * 1024 * 1024
MAX_ELAPSED_SECONDS = 1200
ARCHIVE_DIRECTORY = Path('.local/nba-history-recovery')
_HASH = re.compile(r'[a-f0-9]{64}')
_GAME_FIELDS = ('espn_game_id', 'nba_game_id', 'game_date', 'home_espn_team_id',
                'away_espn_team_id', 'nba_home_team_id', 'nba_away_team_id')
_KNOWN_SQL = '''SELECT game_id FROM nba_player_gamelogs WHERE season=:season
    GROUP BY game_id HAVING count(*)>=10 AND count(DISTINCT team_abbreviation)=2'''


def game_ids_sha256(identities) -> str:
    """Use the same unique-membership commitment as the fallback diagnostic."""
    return hashlib.sha256(json.dumps(sorted(set(identities)), ensure_ascii=True,
                                    separators=(',', ':')).encode('utf-8')).hexdigest()


def _validate_scope(season, before, schedule_sha256, missing_game_ids_sha256, max_games):
    today = datetime.now(timezone.utc).astimezone(ZoneInfo('America/New_York')).date()
    if (type(season) is not int or not 2000 <= season <= 2100
            or type(before) is not date
            or not date(season, 7, 1) < before <= min(date(season + 1, 7, 1), today)
            or type(max_games) is not int or not 1 <= max_games <= MAX_GAMES
            or any(type(value) is not str or _HASH.fullmatch(value) is None
                   for value in (schedule_sha256, missing_game_ids_sha256))):
        raise ValueError('Invalid pinned NBA recovery scope')


def _source_urls(season):
    return {kind: f'{nba_espn.CROSSWALKS}/nba_{kind}_crosswalk_{season + 1}.csv'
            for kind in ('schedule', 'player', 'team')}


def _validate_saved_mode(saved_sources, saved_sources_sha256, offline):
    if (type(offline) is not bool
            or (saved_sources is None) != (saved_sources_sha256 is None)
            or offline and saved_sources is None
            or saved_sources_sha256 is not None and (
                type(saved_sources_sha256) is not str or _HASH.fullmatch(saved_sources_sha256) is None)):
        raise ValueError('Saved NBA sources require an explicit package commitment')


def _package_bytes(path):
    if path.is_symlink() or path.is_junction():
        raise ValueError('Invalid saved NBA source package')
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_TOTAL_BYTES:
        raise ValueError('Invalid saved NBA source package')
    with path.open('rb') as handle:
        payload = handle.read(MAX_TOTAL_BYTES + 1)
    if len(payload) > MAX_TOTAL_BYTES:
        raise ValueError('Saved NBA source package exceeds limit')
    return payload


class _Sources:
    """A sequential, byte/request/time-bounded source cache with no retries."""

    def __init__(self, season, max_games, saved_sources, saved_sources_sha256, offline):
        self.urls = _source_urls(season)
        self.started = time.monotonic()
        self.max_requests = (max_games + 3) * 4  # At most three redirects per source.
        self.requests = 0
        self.total_bytes = 0
        # A supplied package is a complete replay input, never a trigger for
        # implicit network collection or another copy of its raw source bytes.
        self.offline = offline or saved_sources is not None
        self.saved = {}
        self.used = {}
        self.client = None
        if saved_sources is not None:
            path = Path(saved_sources)
            payload = _package_bytes(path)
            if hashlib.sha256(payload).hexdigest() != saved_sources_sha256:
                raise ValueError('Saved NBA source package commitment changed')
            package = json.loads(payload)
            if not isinstance(package, dict) or not isinstance(package.get('sources'), list):
                raise ValueError('Invalid saved NBA source package')
            for source in package['sources']:
                self._validate_source(source)
                if source['url'] in self.saved:
                    raise ValueError('Duplicate saved NBA source')
                self.saved[source['url']] = source

    def _allowed_url(self, url):
        return (url in self.urls.values() or type(url) is str and re.fullmatch(
            re.escape(nba_espn.ESPN) + r'/summary\?event=[1-9][0-9]{0,19}', url) is not None)

    def _validate_source(self, source):
        if (type(source) is not dict or set(source) != {'url', 'retrieved_at', 'sha256', 'body'}
                or not self._allowed_url(source.get('url'))
                or type(source.get('body')) is not str
                or type(source.get('retrieved_at')) is not str
                or type(source.get('sha256')) is not str
                or _HASH.fullmatch(source['sha256']) is None):
            raise ValueError('Invalid saved NBA source')
        body = source['body'].encode('utf-8')
        observed = datetime.fromisoformat(source['retrieved_at'])
        if (len(body) > MAX_SOURCE_BYTES or hashlib.sha256(body).hexdigest() != source['sha256']
                or observed.utcoffset() is None or observed > datetime.now(timezone.utc)):
            raise ValueError('Invalid saved NBA source commitment')

    def _remaining(self):
        remaining = MAX_ELAPSED_SECONDS - (time.monotonic() - self.started)
        if remaining <= 0:
            raise ValueError('NBA recovery source time limit reached')
        return remaining

    @staticmethod
    def _redirect_allowed(url, crosswalk):
        parsed = urlsplit(url)
        hosts = ({'github.com', 'release-assets.githubusercontent.com', 'objects.githubusercontent.com'}
                 if crosswalk else {'site.api.espn.com'})
        return (parsed.scheme == 'https' and parsed.hostname in hosts
                and parsed.port in (None, 443) and parsed.username is None
                and parsed.password is None and not parsed.fragment)

    def _fetch(self, url):
        if self.offline:
            raise ValueError('Required NBA source is absent from the saved package')
        if self.client is None:
            self.client = httpx.Client(follow_redirects=False, trust_env=False)
        current = url
        crosswalk = url in self.urls.values()
        for redirect in range(4):
            self._remaining()
            if self.requests >= self.max_requests or not self._redirect_allowed(current, crosswalk):
                raise ValueError('NBA recovery source request limit or destination rejected')
            if self.requests:
                time.sleep(min(1, self._remaining()))
            self.requests += 1
            with self.client.stream('GET', current, timeout=min(20, self._remaining())) as response:
                if response.is_redirect:
                    if redirect == 3 or 'location' not in response.headers:
                        raise ValueError('NBA recovery source redirect limit reached')
                    current = urljoin(current, response.headers['location'])
                    continue
                response.raise_for_status()
                body = bytearray()
                for chunk in response.iter_bytes():
                    self._remaining()
                    body.extend(chunk)
                    if len(body) > MAX_SOURCE_BYTES or self.total_bytes + len(body) > MAX_TOTAL_BYTES:
                        raise ValueError('NBA recovery source byte limit reached')
                return dict(url=url, retrieved_at=datetime.now(timezone.utc).isoformat(),
                            sha256=hashlib.sha256(body).hexdigest(), body=body.decode('utf-8'))
        raise ValueError('NBA recovery source redirect limit reached')

    def get(self, url):
        self._remaining()
        if not self._allowed_url(url):
            raise ValueError('NBA recovery source destination rejected')
        if url not in self.used:
            source = self.saved.get(url)
            if source is None:
                source = self._fetch(url)
            self.total_bytes += len(source['body'].encode('utf-8'))
            if self.total_bytes > MAX_TOTAL_BYTES:
                raise ValueError('NBA recovery source byte limit reached')
            self.used[url] = source
        return self.used[url]

    def close(self):
        if self.client is not None:
            self.client.close()


def _known_games(conn, season):
    return set(conn.execute(text(_KNOWN_SQL), {'season': season}).scalars())


def _missing_games(schedule, games, known, season, before):
    """Do not turn an unadmitted, malformed, or conflicting schedule row into a target."""
    prefix = '002' + str(season)[-2:]
    admitted = {game['nba_game_id']: game for game in games.values()}
    missing = {}
    for row in schedule:
        identity = row.get('nba_game_id')
        if not isinstance(identity, str) or not identity.startswith(prefix):
            continue
        day = row.get('game_date')
        if (re.fullmatch(re.escape(prefix) + r'[0-9]{5}', identity) is None
                or type(day) is not str or len(day) != 10):
            raise ValueError('Invalid NBA recovery schedule identity or date')
        parsed = date.fromisoformat(day)
        if parsed.isoformat() != day or not date(season, 7, 1) <= parsed <= date(season + 1, 6, 30):
            raise ValueError('Invalid NBA recovery schedule date')
        if parsed >= before or identity in known:
            continue
        candidate = admitted.get(identity)
        if (candidate is None or any(row.get(key) != candidate.get(key) for key in _GAME_FIELDS)
                or re.fullmatch(r'[1-9][0-9]{0,19}', candidate['espn_game_id']) is None):
            raise ValueError('Missing NBA game has no verified recovery identity')
        missing[identity] = candidate
    return missing


class _TransactionEngine:
    """Let the existing protected writer participate in the caller's transaction."""

    def __init__(self, conn):
        self.conn = conn

    @contextmanager
    def begin(self):
        yield self.conn


def recover_history(engine, *, season: int, before: date, schedule_sha256: str,
                    missing_game_ids_sha256: str, max_games: int,
                    saved_sources: Path | None = None, saved_sources_sha256: str | None = None,
                    offline: bool = False,
                    apply: bool = False, archive_directory: Path = ARCHIVE_DIRECTORY) -> dict:
    """Plan a pinned gap, or explicitly collect and atomically apply all its finals.

    ``before`` is exclusive. Pins identify the exact source asset and missing
    membership, not merely a count. A saved-source hash validates its bytes, not
    provider origin; newly inserted rows always receive recovery-time observation.
    """
    with failure_stage('nba_history_recovery', 'scope'):
        _validate_scope(season, before, schedule_sha256, missing_game_ids_sha256, max_games)
        if type(apply) is not bool:
            raise ValueError('Invalid NBA recovery mode')
        _validate_saved_mode(saved_sources, saved_sources_sha256, offline)
        if apply and engine.dialect.name != 'postgresql':
            raise ValueError('NBA recovery apply requires PostgreSQL transaction guards')
    with failure_stage('nba_history_recovery', 'source_setup'):
        sources = _Sources(season, max_games, saved_sources, saved_sources_sha256, offline)
    stage = 'source_assets'
    try:
        assets = {kind: sources.get(url) for kind, url in sources.urls.items()}
        stage = 'crosswalks'
        if assets['schedule']['sha256'] != schedule_sha256:
            raise ValueError('NBA recovery schedule commitment changed')
        tables = {kind: list(csv.DictReader(io.StringIO(source['body'])))
                  for kind, source in assets.items()}
        games = nba_espn.index_rows(tables['schedule'], 'espn_game_id', _GAME_FIELDS[1:],
                                   'both', season + 1, crosswalk_kind='schedule')
        players = nba_espn.index_rows(tables['player'], 'espn_athlete_id',
                                     ('nba_player_id', 'nba_player_name'), 'exact_name', season + 1,
                                     crosswalk_kind='player')
        teams = nba_espn.index_rows(tables['team'], 'espn_team_id',
                                   ('nba_team_id', 'nba_team_abbreviation'), 'exact_name', season + 1,
                                   crosswalk_kind='team', crosswalk_asset_sha256=assets['team']['sha256'])
        stage = 'history_read'
        with engine.connect() as conn:
            known = _known_games(conn, season)
            identities = conn.execute(text("SELECT DISTINCT player_id,player_name FROM nba_player_gamelogs "
                                           "WHERE source_provider='nba' AND player_name IS NOT NULL")).all()
        stage = 'membership'
        missing = _missing_games(tables['schedule'], games, known, season, before)
        if len(missing) > max_games or game_ids_sha256(missing) != missing_game_ids_sha256:
            raise ValueError('NBA recovery missing membership or game cap changed')
        report = dict(status='planned', applied=False, full_refresh=False, season=season,
                      before=before.isoformat(), games=len(missing), rows=0,
                      schedule_asset_sha256=schedule_sha256,
                      missing_game_ids_sha256=missing_game_ids_sha256,
                      source_requests=sources.requests, source_count=len(sources.used),
                      captured_at=datetime.now(timezone.utc).isoformat())
        if not apply:
            return report | {'archive': None}
        stage = 'summaries'
        names = nba_espn.official_names(identities)
        rows = []
        for identity, game in sorted(missing.items()):
            source = sources.get(f"{nba_espn.ESPN}/summary?event={game['espn_game_id']}")
            # Replaying a source does not backdate its first admission to history.
            observed = datetime.now(timezone.utc)
            parsed = nba_espn.parse_game(json.loads(source['body']), season, game, players, teams,
                                         source['sha256'], observed, names)
            if not parsed or {row['game_id'] for row in parsed} != {identity}:
                raise ValueError('Incomplete NBA recovery summary membership')
            rows.extend(parsed)
        stage = 'batch'
        if {row['game_id'] for row in rows} != set(missing):
            raise ValueError('Incomplete NBA recovery batch membership')
        report = report | dict(status='validated', rows=len(rows),
                               source_requests=sources.requests, source_count=len(sources.used),
                               captured_at=datetime.now(timezone.utc).isoformat())
        stage = 'archive'
        if saved_sources is not None:
            archive = Path(saved_sources)
            package_sha256 = saved_sources_sha256
        else:
            archive = write_archive(dict(schema_version=1, report=report,
                                         missing_game_ids=sorted(missing), sources=list(sources.used.values())),
                                    directory=archive_directory)
            package_sha256 = hashlib.sha256(_package_bytes(archive)).hexdigest()
        stage = 'transaction_open'
        with engine.begin() as conn:
            stage = 'transaction_settings'
            conn.exec_driver_sql('SET LOCAL statement_timeout=60000')
            conn.exec_driver_sql('SET LOCAL lock_timeout=5000')
            conn.exec_driver_sql('SET LOCAL idle_in_transaction_session_timeout=60000')
            stage = 'history_lock'
            conn.exec_driver_sql('LOCK TABLE nba_player_gamelogs IN SHARE ROW EXCLUSIVE MODE')
            stage = 'membership_recheck'
            current = _missing_games(tables['schedule'], games, _known_games(conn, season), season, before)
            if set(current) != set(missing):
                raise ValueError('NBA history changed during recovery; replan required')
            stage = 'history_write'
            nba_espn.store_rows(_TransactionEngine(conn), rows)
            stage = 'closure_check'
            if _missing_games(tables['schedule'], games, _known_games(conn, season), season, before):
                raise ValueError('NBA recovery left incomplete history; transaction must roll back')
            stage = 'commit'
        stage = 'result'
        report = report | dict(status='applied', applied=True)
        return report | {'archive': str(archive), 'source_package_sha256': package_sha256}
    except Exception as exc:
        emit_failure(exc, operation='nba_history_recovery', stage=stage)
        raise
    finally:
        with failure_stage('nba_history_recovery', 'source_close'):
            sources.close()


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        # Argparse otherwise echoes the invalid input, including arbitrary text.
        raise ValueError('Invalid NBA recovery arguments')


def main():
    parser = _Parser(description=__doc__)
    parser.add_argument('--season', type=int, required=True)
    parser.add_argument('--before', type=date.fromisoformat, required=True,
                        help='Exclusive past-date boundary for the pinned historical gap')
    parser.add_argument('--schedule-sha256', required=True)
    parser.add_argument('--missing-game-ids-sha256', required=True)
    parser.add_argument('--max-games', type=int, required=True)
    parser.add_argument('--saved-sources', type=Path)
    parser.add_argument('--saved-sources-sha256', help='Required external commitment to the exact local package bytes')
    parser.add_argument('--offline', action='store_true', help='Require every source in the local package')
    parser.add_argument('--apply', action='store_true', help='Commit the fully validated plan atomically')
    engine = None
    stage = 'arguments'
    try:
        args = parser.parse_args()
        stage = 'scope'
        _validate_scope(args.season, args.before, args.schedule_sha256,
                        args.missing_game_ids_sha256, args.max_games)
        _validate_saved_mode(args.saved_sources, args.saved_sources_sha256, args.offline)
        stage = 'engine'
        from sportsbet.db.connection import get_sync_engine
        engine = get_sync_engine()
        stage = None  # The recovery operation emits its own exact phase before re-raising.
        report = recover_history(engine, **vars(args))
        stage = 'output'
        print(json.dumps(report, sort_keys=True))
    except Exception as exc:
        if stage is not None:
            emit_failure(exc, operation='nba_history_recovery', stage=stage)
        raise SystemExit(f'NBA history recovery failed ({type(exc).__name__})') from None
    finally:
        if engine is not None:
            try:
                engine.dispose()
            except Exception as exc:
                emit_failure(exc, operation='nba_history_recovery', stage='engine_close')
                raise SystemExit(f'NBA history recovery cleanup failed ({type(exc).__name__})') from None


if __name__ == '__main__':
    main()
