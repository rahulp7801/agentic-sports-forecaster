"""Run the public worker's strict Alembic head check with bounded diagnostics."""
from pathlib import Path
import sys

from alembic import command
from alembic.config import Config

from sportsbet.diagnostics import failure_stage


REPO_ROOT = Path(__file__).resolve().parents[1]


def verify_schema() -> None:
    """Keep Alembic's exact current-head validation and application connection path."""
    with failure_stage('public_schema_preflight', 'config'):
        config = Config(str(REPO_ROOT / 'alembic.ini'))
    with failure_stage('public_schema_preflight', 'current_heads'):
        command.current(config, check_heads=True)


def main() -> int:
    try:
        verify_schema()
    except Exception:
        try:
            print('Public hosted schema preflight failed', file=sys.stderr)
        except Exception:
            pass
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
