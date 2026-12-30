#!/usr/bin/env python3
"""临时文件投递服务：把 /sdcard/Download/DSH-Go 下的文件用浏览器可下载的 MIME 提供，
用于在手机上安装本地构建的 APK（浏览器下载后点通知即可安装）。"""
import http.server
import os
import socketserver
import sys

ROOT = "/sdcard/Download/DSH-Go"
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 8899
EXTRA = {".apk": "application/vnd.android.package-archive"}

class Handler(http.server.SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=ROOT, **kw)
    def guess_type(self, path):
        ext = os.path.splitext(path)[1].lower()
        if ext in EXTRA:
            return EXTRA[ext]
        return super().guess_type(path)
    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

class Srv(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

Srv(("127.0.0.1", PORT), Handler).serve_forever()
