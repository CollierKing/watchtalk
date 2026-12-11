"""`watchtalk-ring`: ring the registered Watch through the local server (SPEC section 6.13).

Posts to `POST /calls` on the server named by `WATCHTALK_HOST` and `WATCHTALK_PORT`
in `.env`, with the first `WATCHTALK_TOKENS` entry. `--reason` says why the
agent calls: it opens the call with it, or leaves it as a voicemail when the
ring goes unanswered (section 6.14). Prints the call id and the delivery
count; never prints the token.
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

from dotenv import load_dotenv

from watchtalk_server.config import SERVER_ROOT

# MARK: - Main


def main(argv: list[str] | None = None):
    parser = argparse.ArgumentParser(prog="watchtalk-ring", description="Ring the registered Watch.")
    parser.add_argument("--reason", help="why the agent calls (1 to 500 characters); enables a voicemail")
    args = parser.parse_args(argv)
    load_dotenv(SERVER_ROOT / ".env", override=False)
    tokens = [t.strip() for t in os.environ.get("WATCHTALK_TOKENS", "").split(",") if t.strip()]
    if not tokens:
        print("watchtalk-ring: WATCHTALK_TOKENS is empty", file=sys.stderr)
        raise SystemExit(2)
    host = os.environ.get("WATCHTALK_HOST", "127.0.0.1")
    port = os.environ.get("WATCHTALK_PORT", "8765")
    headers = {"Authorization": f"Bearer {tokens[0]}"}
    data = None
    if args.reason is not None:
        data = json.dumps({"reason": args.reason}).encode()
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(f"http://{host}:{port}/calls", data=data, method="POST", headers=headers)
    try:
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- http:// scheme is fixed; host and port are the server's own settings
        with urllib.request.urlopen(request, timeout=20) as response:
            body = json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as e:
        body = _json(e.read())
        print(f"watchtalk-ring: HTTP {e.code} {body.get('error') or body.get('failures') or ''}".rstrip(), file=sys.stderr)
        raise SystemExit(1) from None
    except urllib.error.URLError as e:
        print(f"watchtalk-ring: server not reachable ({e.reason})", file=sys.stderr)
        raise SystemExit(1) from None
    print(f"Ringing: call {body['call_id']}, delivered to {body['delivered']} device(s)")
    if body.get("failures"):
        print(f"Failures: {', '.join(body['failures'])}")


def _json(data: bytes) -> dict:
    try:
        value = json.loads(data)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}
