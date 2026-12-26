"""Every job module is loaded once, whatever order the file system lists them in."""

import os
import subprocess
import sys

import pytest

SCRIPT = """
import glob, sys
real = glob.glob
glob.glob = lambda pattern: sorted(real(pattern), reverse=sys.argv[1] == "reversed")
import app.jobs
from app.jobs.node_checker import node_refresh as checked
from app.jobs.node_refresh import node_refresh as requested
sys.exit(0 if checked is requested else 3)
"""


@pytest.mark.parametrize("order", ["sorted", "reversed"])
def test_a_job_imported_by_another_job_is_not_loaded_again(order):
    env = {**os.environ, "PYTHONPATH": os.getcwd(), "TESTING": "1"}
    result = subprocess.run(
        [sys.executable, "-c", SCRIPT, order], env=env, capture_output=True, text=True, timeout=60, check=False
    )
    assert result.returncode == 0, result.stderr[-2000:]
