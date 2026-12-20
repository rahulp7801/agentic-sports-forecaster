"""Hold one NBA minutes writer lock per transaction instead of one per row.

0048 took a separate transaction-scoped advisory lock for every player/game.
Those stay in PostgreSQL's shared lock table until commit, so a large batch
exhausted it (SQLSTATE 53200) and rolled back: production failed at row 8,178
of 9,048, and a full official season is about 26,000 rows.
"""
from alembic import op

revision='0049_nba_participation_lock'
down_revision='0048_nba_participation_versions'
branch_labels=depends_on=None

# One constant key serializes every writer, which is at least as strict as the
# per-row key and, unlike it, cannot deadlock on row order.
ONE_LOCK='0'
PER_ROW_LOCK="hashtext(NEW.player_id::text||':'||NEW.game_id)"


def _replace(key):
    """Only the lock key varies; CREATE OR REPLACE keeps owner, grants and trigger."""
    op.execute('''CREATE OR REPLACE FUNCTION public.capture_nba_participation_version() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog AS $$
        DECLARE previous public.nba_participation_versions%ROWTYPE;
        BEGIN
          PERFORM pg_advisory_xact_lock(20261009,'''+key+''');
          SELECT * INTO previous FROM public.nba_participation_versions
            WHERE player_id=NEW.player_id AND game_id=NEW.game_id
            ORDER BY recorded_at DESC,version_id DESC LIMIT 1;
          IF previous.version_id IS NOT NULL AND previous.source_record_sha256=NEW.source_record_sha256
             AND previous.source_provider=NEW.source_provider
             AND (previous.player_name,previous.game_date,previous.season,previous.team_abbreviation,previous.minutes)
                 IS NOT DISTINCT FROM (NEW.player_name,NEW.game_date,NEW.season,NEW.team_abbreviation,NEW.minutes) THEN
            RETURN NULL;
          END IF;
          IF previous.version_id IS NOT NULL AND NEW.source_observed_at<previous.source_observed_at THEN
            RAISE EXCEPTION 'Older NBA participation cannot replace a newer observation';
          END IF;
          NEW.recorded_at:=GREATEST(clock_timestamp(),NEW.source_observed_at,
                                  previous.recorded_at+interval '1 microsecond');
          RETURN NEW;
        END $$''')


def upgrade():
    _replace(ONE_LOCK)


def downgrade():
    _replace(PER_ROW_LOCK)
