"""Single-user, loopback-only dashboard transport with ephemeral bearer access.

The token is never in a URL, cookie, subprocess argument, or persisted by the
application. This is not TLS or protection against a compromised local account.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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


def make_server(page,read_status,port,*,host=None):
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
            if self.command!="HEAD":
                try:self.wfile.write(body)
                except (BrokenPipeError,ConnectionResetError):pass  # A newer refresh replaced this one.

        def valid_origin(self):
            actual=self.server.server_port
            hosts=(f"127.0.0.1:{actual}",f"localhost:{actual}")
            host=self.headers.get_all("Host",[])
            origin=self.headers.get_all("Origin",[])
            site=self.headers.get_all("Sec-Fetch-Site",[])
            return (len(host)==1 and host[0] in hosts
                    and (not origin or origin==["http://"+host[0]])
                    and (not site or site in (["same-origin"],["none"])))

        def authorized(self,bearer=expected):
            supplied=self.headers.get_all("Authorization",[])
            return (len(supplied)==1 and supplied[0].isascii()
                    and hmac.compare_digest(supplied[0].encode("ascii"),bearer))

        def read_body(self,limit):
            sizes=self.headers.get_all("Content-Length",[])
            if (self.headers.get_all("Transfer-Encoding") or len(sizes)!=1
                    or not re.fullmatch("[0-9]{1,5}",sizes[0]) or not 0<=int(sizes[0])<=limit):
                raise ValueError("Invalid body size")
            body=self.rfile.read(int(sizes[0]))
            if len(body)!=int(sizes[0]):raise ValueError("Incomplete body")
            return body

        def do_GET(self):
            if not self.valid_origin():return self.reply(403,b"Local origin required")
            if self.path=="/":
                return self.reply(200,page,"text/html; charset=utf-8")
            view=re.fullmatch(r"/api/status/([a-z_]+)/([0-9]{1,7})/([0-9]{1,18})(?:/([1-9][0-9]{0,17}))?",self.path)
            from .store import STATES
            patch=host and re.fullmatch(r"/api/patch/([1-9][0-9]{0,17})",self.path)
            if not patch and self.path!="/api/status" and (not view or view[1] not in (*STATES,"all","attention","submitted")):
                return self.reply(404,b"Not found")
            if not self.authorized():return self.reply(401,b"Dashboard access token required")
            try:
                if patch:
                    result=host.call("patch",selected=int(patch[1]))
                    if not result:return self.reply(404,b"Patch unavailable")
                else:result=read_status(view[1],int(view[2]),int(view[3]),int(view[4] or 0)) if view else read_status()
                data=json.dumps(result,ensure_ascii=True,allow_nan=False).encode()
            except Exception:
                return self.reply(503,b"Local state unavailable")
            return self.reply(200,data,"application/json; charset=utf-8")

        def do_POST(self):
            decision=re.fullmatch(r"/api/findings/([1-9][0-9]{0,17})/(approve|deny|drop|continue|retry)",self.path)
            if host is None or not decision and self.path not in ("/api/start","/api/stop","/api/recover","/api/search"):
                return self.method_not_allowed()
            if not self.valid_origin() or not self.headers.get_all("Origin"):
                return self.reply(403,b"Local origin required")
            if not self.authorized():return self.reply(401,b"Dashboard access token required")
            try:
                if decision or self.path=="/api/search":
                    if self.headers.get_all("Content-Type")!=["application/json"]:
                        return self.reply(400,b"JSON required")
                    request=json.loads(self.read_body(8192).decode("utf-8"))
                    if (not isinstance(request,dict) or set(request)!={"revision",*(("feedback",) if decision else ("role","area"))}
                            or any(not isinstance(v,str) or len(v)>1000 for v in request.values())
                            or not re.fullmatch("[0-9a-f]{64}",request["revision"])):
                        return self.reply(400,b"Invalid decision")
                    accepted=host.decide(int(decision[1]),decision[2],**request) if decision else host.search(**request)
                else:
                    if self.headers.get_all("Content-Length",[]) not in ([],["0"]) or self.headers.get_all("Transfer-Encoding"):
                        return self.reply(400,b"Expected an empty request")
                    accepted=host.command(self.path.removeprefix("/api/"))
            except (UnicodeError,json.JSONDecodeError,RecursionError):
                return self.reply(400,b"Invalid request")
            except Exception:
                return self.reply(503,b"Controller unavailable")
            if accepted=="withheld":return self.reply(422,b"Note resembles a credential")
            if isinstance(accepted,str):return self.reply(409,accepted.encode())
            return self.reply(202,b"Accepted") if accepted else self.reply(409,b"State changed")

        def method_not_allowed(self):
            return self.reply(405,b"Method not allowed")
        do_PUT=do_PATCH=do_DELETE=do_OPTIONS=do_HEAD=method_not_allowed

    return ThreadingHTTPServer(("127.0.0.1",port),Handler),token


def serve_dashboard(page,read_status,port,title,*,host=None,open_browser=False):
    if not sys.stdout.isatty():
        raise ValueError("Start the dashboard in an interactive terminal; access tokens must not enter logs")
    server,token=make_server(page,read_status,port,host=host)
    with server:
        url=f"http://127.0.0.1:{server.server_port}"
        print(f"{title}: {url}",flush=True)
        print("Dashboard access token (private; valid only for this process):",flush=True)
        print(token,flush=True)
        if open_browser:
            import webbrowser
            try:webbrowser.open(url)
            except (OSError,webbrowser.Error):print("Open the address above in a browser.",flush=True)
        server.serve_forever()
