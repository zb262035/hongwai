"""Start only the isolated copy with a fresh control token; never modify legacy env."""
from pathlib import Path
import os
import secrets
import subprocess
import sys

root = Path(__file__).resolve().parents[1]
if root.name.lower() != 'hongwai-next':
    raise SystemExit('Expected isolated C:/hongwai-next directory')
python = Path(os.environ.get('HONGWAI_PYTHON', 'C:/hongwai-next-tools/python-env/python.exe')).resolve()
legacy = Path('C:/hongwai')
if python == legacy or legacy in python.parents:
    raise SystemExit('Python interpreter must not point into protected legacy directory')
if not python.is_file():
    raise SystemExit('Isolated Python environment missing: ' + str(python))

env = os.environ.copy()
# HTTP verification starts without model warmup or automatic microphone capture.
env.setdefault('HONGWAI_PRELOAD_MODELS', '0')
env['HONGWAI_AUTO_LISTEN'] = '0'
if env['HONGWAI_PRELOAD_MODELS'] == '0':
    env['CUDA_VISIBLE_DEVICES'] = '-1'
env['HONGWAI_CONTROL_TOKEN'] = secrets.token_urlsafe(32)
print('Development root:', root)
print('Session control token (do not share):', env['HONGWAI_CONTROL_TOKEN'], flush=True)
print('Open http://127.0.0.1:35889/auth after startup.', flush=True)
raise SystemExit(subprocess.call([str(python), '-m', 'app.main'],cwd=root,env=env))
