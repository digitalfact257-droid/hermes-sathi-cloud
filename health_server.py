#!/usr/bin/env python3
"""Lightweight HTTP health server binding to Render $PORT (default 10000)."""
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({
            "status": "ok",
            "service": "SathiBot Hermes Cloud Agent",
            "telegram_configured": bool(os.environ.get("TELEGRAM_BOT_TOKEN")),
            "llm_configured": bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("OPENROUTER_API_KEY")),
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "10000"))
    HTTPServer(("0.0.0.0", port), Handler).serve_forever()
