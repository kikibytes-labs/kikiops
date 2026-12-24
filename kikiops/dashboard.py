"""Local, read-only dashboard. No remote access or mutation endpoints."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from .store import Queue

def serve(state,port):
    page=(Path(__file__).parent/"dashboard.html").read_bytes()
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):
            pass
        def do_GET(self):
            if self.headers.get("Host") not in (f"127.0.0.1:{port}",f"localhost:{port}"):
                self.send_error(403)
                return
            if self.path=="/":
                data=page; kind="text/html; charset=utf-8"
            elif self.path=="/api/status":
                q=Queue(state)
                try: data=json.dumps(q.snapshot()).encode()
                finally: q.close()
                kind="application/json; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type",kind)
            self.send_header("Content-Length",str(len(data)))
            self.send_header("Cache-Control","no-store")
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("X-Frame-Options","DENY")
            self.send_header("Content-Security-Policy","default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)
    server=ThreadingHTTPServer(("127.0.0.1",port),Handler)
    print(f"KikiOps Control Center: http://127.0.0.1:{port}",flush=True)
    try: server.serve_forever()
    finally: server.server_close()
