"""Single-user, loopback-only dashboard transport with ephemeral bearer access.

The token is never in a URL, cookie, subprocess argument, or persisted by the
application. This is not TLS or protection against a compromised local account.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import re
import secrets
import sys


def page_policy(page):
    if b"\r" in page:
        raise ValueError("Dashboard HTML requires LF line endings")
    def hashes(tag):
        blocks=re.findall(rb"<"+tag+rb">(.*?)</"+tag+rb">",page,re.DOTALL)
        if len(blocks)!=1:raise ValueError("Expected one static inline dashboard "+tag.decode())
        return "'sha256-"+base64.b64encode(hashlib.sha256(blocks[0]).digest()).decode()+"'"
    return ("default-src 'none'; script-src "+hashes(b"script")+"; style-src "+hashes(b"style")+
            "; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'; object-src 'none'")


def make_server(page,read_status,port):
    """Bind only loopback. Return server and in-memory 256-bit startup token."""
    token=secrets.token_urlsafe(32)
    expected=("Bearer "+token).encode("ascii")
    csp=page_policy(page)

    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            self.request.settimeout(5)
            super().setup()

        def log_message(self,*args):
            # Never record request URLs, headers, credentials or error bodies.
            pass

        def reply(self,status,body,mime="text/plain; charset=utf-8"):
            self.send_response(status)
            self.send_header("Content-Type",mime)
            self.send_header("Content-Length",str(len(body)))
            self.send_header("Cache-Control","no-store")
            self.send_header("Pragma","no-cache")
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("X-Frame-Options","DENY")
            self.send_header("Referrer-Policy","no-referrer")
            self.send_header("Cross-Origin-Resource-Policy","same-origin")
            self.send_header("Content-Security-Policy",csp)
            self.end_headers()
            if self.command!="HEAD":self.wfile.write(body)

        def valid_origin(self):
            actual=self.server.server_port
            hosts=(f"127.0.0.1:{actual}",f"localhost:{actual}")
            host=self.headers.get_all("Host",[])
            origin=self.headers.get_all("Origin",[])
            site=self.headers.get_all("Sec-Fetch-Site",[])
            return (len(host)==1 and host[0] in hosts
                    and (not origin or origin==["http://"+host[0]])
                    and (not site or site in (["same-origin"],["none"])))

        def do_GET(self):
            if not self.valid_origin():return self.reply(403,b"Local origin required")
            if self.path=="/":
                return self.reply(200,page,"text/html; charset=utf-8")
            if self.path!="/api/status":return self.reply(404,b"Not found")
            supplied=self.headers.get_all("Authorization",[])
            if (len(supplied)!=1 or not supplied[0].isascii()
                    or not hmac.compare_digest(supplied[0].encode("ascii"),expected)):
                return self.reply(401,b"Dashboard access token required")
            try:
                data=json.dumps(read_status(),ensure_ascii=True).encode()
            except Exception:
                # No exception details, source paths, or raw data in the response.
                return self.reply(503,b"Local state unavailable")
            return self.reply(200,data,"application/json; charset=utf-8")

        def method_not_allowed(self):
            return self.reply(405,b"Read-only dashboard")
        do_POST=do_PUT=do_PATCH=do_DELETE=do_OPTIONS=do_HEAD=method_not_allowed

    # Serial serving prevents one untrusted local client from creating unbounded
    # handler threads. Socket timeouts keep stalled connections bounded.
    return HTTPServer(("127.0.0.1",port),Handler),token


def serve_dashboard(page,read_status,port,title):
    if not sys.stdout.isatty():
        raise ValueError("Start the dashboard in an interactive terminal; access tokens must not enter logs")
    server,token=make_server(page,read_status,port)
    with server:
        print(f"{title}: http://127.0.0.1:{server.server_port}",flush=True)
        print("Dashboard access token (private; valid only for this process):",flush=True)
        print(token,flush=True)
        server.serve_forever()
