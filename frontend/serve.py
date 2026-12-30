#!/usr/bin/env python3
"""静态服务：给单文件前端加 no-store，避免改完代码浏览器还拿旧版。

用法：python serve.py [端口]   （默认 8123，只绑 127.0.0.1）
"""
import http.server
import socketserver
import sys
from functools import partial


class NoCacheHandler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


def main():
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8123
    handler = partial(NoCacheHandler, directory=".")
    socketserver.TCPServer.allow_reuse_address = True
    with socketserver.TCPServer(("127.0.0.1", port), handler) as httpd:
        print(f"serving frontend on http://127.0.0.1:{port}/index.html  (no-store)")
        httpd.serve_forever()


if __name__ == "__main__":
    main()
