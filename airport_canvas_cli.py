"""Run the source-tree ACP CLI without installing Airport Canvas as a package."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / 'src' / 'airport_canvas'))
from acp_cli import main

if __name__ == '__main__':
    raise SystemExit(main())
