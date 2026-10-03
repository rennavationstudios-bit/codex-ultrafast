"""Run offline tests with a socket guard inherited by every test subprocess."""
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
SKILL = ROOT / 'skills/ultrafast'
env = dict(os.environ)
for name in list(env):
    if any(term in name.upper() for term in ('KEY', 'TOKEN', 'SECRET', 'PASSWORD')):
        env.pop(name, None)
env['PYTHONPATH'] = str(SKILL / 'tests/network_block')
raise SystemExit(subprocess.call([sys.executable, '-m', 'unittest', 'discover', '-s', str(SKILL / 'tests'), '-v'], env=env, cwd=ROOT))
