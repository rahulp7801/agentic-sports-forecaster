"""Exercise the workflow's real Bash gate without DB or HTTP requests."""

import os
from pathlib import Path
import shutil
import subprocess
import textwrap

import pytest


ROOT = Path(__file__).parents[1]


@pytest.mark.parametrize(
    "sport,snapshot_exit,production_exit,contained_exit,expected_calls,expected_exit",
    [
        ("both", 0, 0, 0, ["snapshot", "production"], 0),
        ("both", 9, 0, 0, ["snapshot", "production"], 1),
        ("both", 0, 12, 0, ["snapshot", "production", "contained"], 0),
        ("both", 9, 12, 0, ["snapshot", "production", "contained"], 1),
        ("both", 0, 12, 14, ["snapshot", "production", "contained"], 1),
        ("both", 9, 12, 14, ["snapshot", "production", "contained"], 1),
        ("cfb", 9, 0, 0, ["production"], 0),
        ("cfb", 9, 12, 0, ["production", "contained"], 0),
        ("cfb", 9, 12, 14, ["production", "contained"], 1),
    ],
)
def test_public_access_gate_runs_independent_checks_and_fails_closed(
    sport, snapshot_exit, production_exit, contained_exit, expected_calls, expected_exit
):
    source = (ROOT / ".github/workflows/public-data.yml").read_text(encoding="utf-8")
    step = source.split(
        "      - name: Verify private access and published snapshot receipt\n", 1
    )[1].split("\n      - ", 1)[0]
    script = textwrap.dedent(step.split("        run: |\n", 1)[1])
    windows_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
    bash = str(windows_bash) if windows_bash.is_file() else shutil.which("bash")
    if bash is None:
        pytest.skip("Bash is unavailable")

    # Only command boundaries are stubbed. Execute the actual workflow body
    # with GitHub's fail-fast shell options to catch premature exits.
    harness = r'''
uv() {
  [ "$*" = "run --locked python .github/scripts/verify-published-snapshots.py" ] || exit 80
  [ "$PUBLIC_DATA_REPORT_PATH" = "saved-receipt.json" ] || exit 81
  printf 'snapshot\n'
  return "$SNAPSHOT_EXIT"
}
node() {
  case "$1" in
    frontend/scripts/verify-production.mjs)
      [ -z "$PUBLIC_DATA_REPORT_PATH" ] || exit 82
      printf 'production\n'
      return "$PRODUCTION_EXIT"
      ;;
    frontend/scripts/verify-contained-public.mjs)
      printf 'contained\n'
      return "$CONTAINED_EXIT"
      ;;
    *) exit 83 ;;
  esac
}
'''
    result = subprocess.run(
        [bash, "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", harness + script],
        env={
            **os.environ,
            "SPORT": sport,
            "PUBLIC_DATA_REPORT_PATH": "saved-receipt.json",
            "SNAPSHOT_EXIT": str(snapshot_exit),
            "PRODUCTION_EXIT": str(production_exit),
            "CONTAINED_EXIT": str(contained_exit),
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.stdout.splitlines() == expected_calls, result.stderr
    assert (result.returncode == 0) == (expected_exit == 0), result.stderr
