"""SIMULATED mail service for the demo: logs what it was asked to send.

Addresses ending in .invalid are refused (400). Nothing leaves this machine.
"""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SENT: list[dict] = []


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.reply(200, SENT)

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if message["to"].endswith(".invalid"):
            return self.reply(400, {"error": "undeliverable address"})
        SENT.append({**message, "key": self.headers.get("Idempotency-Key")})
        self.reply(200, {"ok": True})


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8025), Handler).serve_forever()
