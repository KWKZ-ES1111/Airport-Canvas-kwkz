"""Launch the local Airport Canvas MCP stdio server."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / 'src' / 'airport_canvas'))

if __name__ == '__main__':
    from acp_mcp import main
    raise SystemExit(main())
