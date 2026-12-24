"""Compatibility launcher for installations still using the former PLC directory."""
import subprocess
import sys
from pathlib import Path


if __name__ == "__main__":
    entry = Path(__file__).resolve().parents[1] / "AIO_system" / "app.py"
    sys.exit(subprocess.call([sys.executable, str(entry), *sys.argv[1:]], cwd=entry.parent))
