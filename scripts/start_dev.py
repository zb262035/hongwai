"""Start only the isolated copy with a fresh control token; never modify legacy env."""
from pathlib import Path
import os
import secrets
import subprocess
import sys

root = Path(__file__).resolve().parents[1]
if root.name.lower() != 'hongwai-next':
    raise SystemExit('Expected isolated C:/hongwai-next directory')
env = os.environ.copy()
env['HONGWAI_CONTROL_TOKEN'] = secrets.token_urlsafe(32)
print('Development root:', root)
print('Session control token (do not share):', env['HONGWAI_CONTROL_TOKEN'], flush=True)
print('Open http://127.0.0.1:35889/auth after startup.', flush=True)
raise SystemExit(subprocess.call([sys.executable, '-m', 'app.main'],cwd=root,env=env))
