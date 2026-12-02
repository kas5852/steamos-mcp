"""Allow running via `python -m steamos_mcp`."""

import sys

from steamos_mcp.host.server import main

if __name__ == "__main__":
    sys.exit(main())
