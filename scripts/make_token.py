"""Print a demo token, for trying the server with curl or another MCP client.

    python scripts/make_token.py alice mcp chat-service   # MCP token, write tools visible
    python scripts/make_token.py alice mcp claude-code    # MCP token, read tools only
    python scripts/make_token.py alice web web-app        # the user's web login (can approve)
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hotel_mcp.auth import USERS, issue_token  # noqa: E402
from hotel_mcp.config import Settings  # noqa: E402


def main() -> None:
    if len(sys.argv) != 4 or sys.argv[1] not in USERS or sys.argv[2] not in {"mcp", "web"}:
        print(__doc__)
        sys.exit(1)
    user, audience, client_id = sys.argv[1:]
    print(issue_token(Settings.from_env(), user, audience, client_id))


if __name__ == "__main__":
    main()
