"""Identify the repository checkout and frontend assets used by the running service."""

from functools import lru_cache
from hashlib import sha256
import subprocess

from .config import BACKEND_DIR


@lru_cache(maxsize=1)
def backend_revision():
    try:
        return subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=BACKEND_DIR.parent, capture_output=True,
                              text=True, timeout=3, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def runtime_build():
    index = BACKEND_DIR.parent / 'frontend/dist/index.html'
    try:
        frontend = sha256(index.read_bytes()).hexdigest()
    except OSError:
        frontend = None
    return {'backend_git_head': backend_revision(), 'frontend_index_sha256': frontend}
