"""
Webhook helper commands (they read the token, URL and secret from .env, so you
never paste the token into a terminal):

    python -m telegram_integration.webhook info     # current mode, URL, pending updates, last error
    python -m telegram_integration.webhook set      # register TELEGRAM_WEBHOOK_URL now
    python -m telegram_integration.webhook delete   # remove the webhook (back to polling)

    docker compose exec bot python -m telegram_integration.webhook info
"""
from __future__ import annotations

import json
import logging
import sys

from .client import get_client
from .modes import config_problems, describe, ensure_webhook


def main(argv: list[str]) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    command = argv[0] if argv else "info"
    client = get_client()
    if command == "info":
        print(json.dumps(describe(client), indent=2, default=str))
        return 0
    if command == "set":
        problems = [p for p in config_problems() if "MODE" not in p]
        if problems:
            print("Can't register the webhook:\n- " + "\n- ".join(problems))
            return 1
        ok = ensure_webhook(client, force=True)
        print(json.dumps(describe(client), indent=2, default=str))
        return 0 if ok else 1
    if command == "delete":
        client.delete_webhook()
        print("Webhook removed. Telegram will hold updates for getUpdates (polling).")
        return 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
