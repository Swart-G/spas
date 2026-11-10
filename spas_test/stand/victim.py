"""The actual disposable HTTP application. No control/fault endpoints here."""

import hmac
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from stand.scenarios import LAB_CONFIG_PATH, SAFE_CONFIG


def response_for(path, config, authorization, admin_token):
    if set(config) != set(SAFE_CONFIG) or any(type(v) is not bool for v in config.values()):
        raise ValueError("Invalid lab application configuration")
    if path == "/health":
        return 200, {"status": "ok", "service": "demo-service", "pid": os.getpid()}
    if path == "/debug/config" and config["debug_enabled"]:
        # Deliberately synthetic. Never return process environment or real credentials.
        return 200, {"environment": "disposable-lab", "test_secret": "LAB-ONLY-NOT-A-CREDENTIAL"}
    if path == "/admin/status":
        authorized = bool(admin_token) and hmac.compare_digest(
            authorization.encode(), ("Bearer " + admin_token).encode()
        )
        if config["admin_auth_required"] and not authorized:
            return 401, {"error": "Unauthorized"}
        return 200, {"scope": "lab-admin", "maintenance": False}
    return 404, {"error": "Not found"}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            config = json.loads(Path(LAB_CONFIG_PATH).read_text())
            status, data = response_for(
                self.path,
                config,
                self.headers.get("Authorization", ""),
                os.environ["LAB_ADMIN_TOKEN"],
            )
        except (OSError, ValueError, KeyError, TypeError):
            status, data = 503, {"error": "Lab configuration unavailable"}
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    print("demo-service HTTP application starting", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
