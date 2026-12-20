"""Bounded worker diagnostics without exception messages, SQL, or credentials."""
from contextlib import contextmanager
from datetime import date
import json
import re
import sys


PROFILE_DIAGNOSTIC_SPORTS = frozenset({'nfl', 'nba'})
PROFILE_UNAVAILABLE_REASONS = frozenset({
    'availability_not_observed', 'player_id_missing', 'image_missing', 'expected_team_mismatch',
})


FAILURE_STAGES = {
    'public_schema_preflight': frozenset({'config', 'current_heads'}),
    'waitlist_provision': frozenset({'arguments', 'context', 'credential_prepare', 'provider_setup',
        'provider_attest', 'provider_team', 'provider_project', 'provider_identity',
        'environment_metadata', 'connect', 'schema_read', 'role_read', 'existing_entry',
        'existing_permissions', 'role_guard', 'password_verifier', 'role_create', 'role_comment',
        'grants', 'new_permissions', 'commit', 'login', 'prepublish_metadata', 'secret_create',
        'postpublish_metadata', 'postpublish_permissions', 'close', 'output'}),
    'hosted_preflight': frozenset({'mode', 'config', 'heads', 'dsn', 'connect',
                                   'schema_read', 'dashboard_read', 'close', 'schema_check', 'output'}),
    'market_watch': frozenset({'publication'}),
    'slate_publication': frozenset({'arguments', 'initialize', 'cache_read', 'collection',
                                  'projection', 'publication', 'publish', 'status',
                                  'receipt_write', 'output'}),
    'daily': frozenset({'initialize', 'histories', 'markets', 'schedules',
                       'settlements', 'props', 'report', 'report_write'}),
    'daily_settlement': frozenset({'ledger', 'settlement', 'publication'}),
    'nba_history_recovery': frozenset({'arguments', 'scope', 'engine', 'source_setup',
        'source_assets', 'crosswalks', 'history_read', 'membership', 'summaries',
        'batch', 'archive', 'transaction_open', 'transaction_settings', 'history_lock',
        'membership_recheck', 'history_write', 'closure_check', 'commit', 'result',
        'source_close', 'output', 'engine_close'}),
    'history_refresh': frozenset({'nba_primary', 'nba_fallback', 'nfl_games',
                                  'nfl_player_stats', 'nfl_snap_counts', 'nfl_ngs',
                                  'cfb_gamelogs', 'refresh_start_publish',
                                  'refresh_result_publish'}),
    'nfl_player_stats': frozenset({'source', 'transaction', 'write',
                                   'schedule_context', 'commit'}),
    'nba_history_validation': frozenset({'crosswalk_season', 'crosswalk_identity',
        'crosswalk_empty', 'crosswalk_target', 'game_finality', 'game_season',
        'game_identity', 'game_time', 'crosswalk_date', 'crosswalk_team',
        'crosswalk_team_conflict', 'boxscore_teams', 'team_abbreviation', 'stat_keys',
        'player_unmapped', 'player_identity', 'counting_stat', 'three_point_stat',
        'playing_time', 'playing_time_bounds', 'boxscore_participants',
        'participant_removal', 'source_https', 'history_gap', 'season_type',
        'event_identity', 'boxscore_window', 'recent_final_history'}),
    'cfb_settlement': frozenset({'history', 'ledger', 'pending_offsets', 'schedules',
                                'settlement', 'predictions', 'publications', 'report_publish'}),
    'published_snapshot_receipt': frozenset({'receipt', 'dsn', 'connect', 'snapshot_read',
                                           'verify', 'close', 'output'}),
}


def error_fields(error: Exception) -> dict:
    name = type(error).__name__
    result = {'error_type': name if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,63}', name) else 'Exception'}
    seen = set()
    current = error
    for _ in range(4):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        code = getattr(current, 'sqlstate', None)
        if isinstance(code, str) and re.fullmatch(r'[0-9A-Z]{5}', code):
            result['sqlstate'] = code
            break
        current = getattr(current, 'orig', None) or getattr(current, '__cause__', None)
    return result


def failure_record(error: Exception, *, operation: str, stage: str,
                   crosswalk_kind: str | None = None,
                   crosswalk_eligibility: tuple[int, int, int, int] | None = None,
                   crosswalk_asset_sha256: str | None = None,
                   history_gap: dict | None = None) -> dict:
    """Allowlisted operational metadata only; never inspect exception text/notes."""
    if (type(operation) is not str or operation not in FAILURE_STAGES
            or type(stage) is not str or stage not in FAILURE_STAGES[operation]):
        raise ValueError('Invalid failure diagnostic scope')
    if crosswalk_kind is not None and (
            operation != 'nba_history_validation' or stage != 'crosswalk_empty'
            or type(crosswalk_kind) is not str
            or crosswalk_kind not in ('schedule', 'player', 'team')):
        raise ValueError('Invalid crosswalk diagnostic kind')
    result = {'schema_version': 1, 'diagnostic_kind': 'operation_failure',
              'operation': operation, 'stage': stage, **error_fields(error)}
    if crosswalk_kind is not None:
        result['crosswalk_kind'] = crosswalk_kind
    if crosswalk_eligibility is not None or crosswalk_asset_sha256 is not None:
        if (operation != 'nba_history_validation' or stage != 'crosswalk_empty' or crosswalk_kind != 'team'
                or type(crosswalk_eligibility) is not tuple or len(crosswalk_eligibility) != 4
                or any(type(value) is not int or not 0 <= value <= 2**53-1 for value in crosswalk_eligibility)
                or type(crosswalk_asset_sha256) is not str
                or re.fullmatch(r'[a-f0-9]{64}', crosswalk_asset_sha256) is None):
            raise ValueError('Invalid team crosswalk diagnostic')
        parsed, method, confidence, required = crosswalk_eligibility
        if not parsed >= method >= confidence >= required == 0:
            raise ValueError('Invalid team crosswalk diagnostic')
        result['crosswalk_eligibility'] = dict(parsed=parsed, exact_method=method,
                                              exact_confidence=confidence, required_fields=required)
        result['crosswalk_asset_sha256'] = crosswalk_asset_sha256
    if history_gap is not None:
        keys={'season','window_start','missing_games','admitted_games','unadmitted_games',
              'invalid_date_rows','oldest_missing_date','newest_missing_date','schedule_asset_sha256'}
        counts=('missing_games','admitted_games','unadmitted_games','invalid_date_rows')
        if (operation != 'nba_history_validation' or stage != 'history_gap'
                or type(history_gap) is not dict
                or set(history_gap) not in (keys, keys | {'missing_game_ids_sha256'})
                or ('missing_game_ids_sha256' in history_gap and (
                    type(history_gap['missing_game_ids_sha256']) is not str
                    or re.fullmatch(r'[a-f0-9]{64}',history_gap['missing_game_ids_sha256']) is None))
                or any(type(history_gap[key]) is not int or not 0 <= history_gap[key] <= 2**53-1 for key in counts)
                or history_gap['missing_games'] == 0
                or history_gap['admitted_games']+history_gap['unadmitted_games'] != history_gap['missing_games']
                or type(history_gap['season']) is not int or not 1 <= history_gap['season'] <= 9998
                or not _canonical_day(history_gap['window_start'])
                or type(history_gap['schedule_asset_sha256']) is not str
                or re.fullmatch(r'[a-f0-9]{64}',history_gap['schedule_asset_sha256']) is None):
            raise ValueError('Invalid NBA history gap diagnostic')
        oldest,newest=history_gap['oldest_missing_date'],history_gap['newest_missing_date']
        if oldest is None and newest is None:
            if history_gap['invalid_date_rows'] == 0:
                raise ValueError('Invalid NBA history gap diagnostic')
        elif (not _canonical_day(oldest) or not _canonical_day(newest)
                or not oldest <= newest < history_gap['window_start']):
            raise ValueError('Invalid NBA history gap diagnostic')
        result['history_gap'] = dict(history_gap)
    return result


def _canonical_day(value) -> bool:
    if type(value) is not str or len(value) != 10:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def emit_failure(error: Exception, *, operation: str, stage: str,
                 crosswalk_kind: str | None = None,
                 crosswalk_eligibility: tuple[int, int, int, int] | None = None,
                 crosswalk_asset_sha256: str | None = None,
                 history_gap: dict | None = None) -> None:
    """Best effort: a diagnostic failure must not replace the original failure."""
    try:
        print(json.dumps(failure_record(error, operation=operation, stage=stage,
                                       crosswalk_kind=crosswalk_kind,
                                       crosswalk_eligibility=crosswalk_eligibility,
                                       crosswalk_asset_sha256=crosswalk_asset_sha256,
                                       history_gap=history_gap),
                         separators=(',', ':'), allow_nan=False), file=sys.stderr)
    except Exception:
        pass


def profile_unavailable_record(reason: str, *, sport: str) -> dict:
    """Fixed presentation refusal only; no identity or provider evidence."""
    if (type(reason) is not str or reason not in PROFILE_UNAVAILABLE_REASONS
            or type(sport) is not str or sport not in PROFILE_DIAGNOSTIC_SPORTS):
        raise ValueError('Invalid profile unavailable diagnostic')
    return {'schema_version': 1, 'diagnostic_kind': 'profile_unavailable',
            'operation': 'player_profiles', 'sport': sport, 'reason': reason}


def emit_profile_unavailable(reason: str, *, sport: str) -> None:
    """Best effort: presentation diagnostics never change the profile result."""
    try:
        print(json.dumps(profile_unavailable_record(reason, sport=sport), separators=(',', ':'),
                         allow_nan=False), file=sys.stderr)
    except Exception:
        pass


@contextmanager
def failure_stage(operation: str, stage: str):
    """Re-raise the same exception after emitting bounded stage metadata."""
    try:
        yield
    except Exception as error:
        emit_failure(error, operation=operation, stage=stage)
        raise
