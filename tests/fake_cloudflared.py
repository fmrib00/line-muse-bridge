"""Stand-in for cloudflared: serves the metrics endpoints the connector polls."""
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

args = sys.argv[1:]
metrics = args[args.index("--metrics") + 1]
named = "run" in args
if named and os.environ.get("TUNNEL_TOKEN") != "good-token":
    print("ERR invalid tunnel token", flush=True)
    sys.exit(1)
host, port = metrics.rsplit(":", 1)


class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/quicktunnel":
            body = {"hostname": "" if named else "fake-words-here.trycloudflare.com"}
        elif self.path == "/ready":
            body = {"status": 200, "readyConnections": 1}
        else:
            self.send_response(404)
            self.end_headers()
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


print("INF Starting tunnel", flush=True)
HTTPServer((host, int(port)), H).serve_forever()
