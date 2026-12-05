"""
AIN53 Media Streaming Server (High-Performance HTTP/1.1 206 Partial Content Streamer)
Provides ultra-low latency, zero-buffering streaming and byte-range seeking for
4K, 8K, 10-bit H.264/H.265, MOV, MP4, and MKV media in PyWebView / WebView2.
"""

import http.server
import socketserver
import socket
import threading
import urllib.parse
import os
import sys
import mimetypes
import subprocess

MAX_OPEN_RANGE_BYTES = 16 * 1024 * 1024  # 16 MB cap for open-ended Range: bytes=start-
STREAM_CHUNK_SIZE = 1024 * 1024          # 1 MB read/write buffer

_MIME_MAP = {
    '.mp4': 'video/mp4',
    '.mov': 'video/quicktime',
    '.m4v': 'video/mp4',
    '.mkv': 'video/x-matroska',
    '.webm': 'video/webm',
    '.avi': 'video/x-msvideo',
    '.wmv': 'video/x-ms-wmv',
    '.mts': 'video/mp2t',
    '.m2ts': 'video/mp2t',
    '.3gp': 'video/3gpp',
    '.flv': 'video/x-flv',
    '.mp3': 'audio/mpeg',
    '.wav': 'audio/wav',
    '.aac': 'audio/aac',
    '.m4a': 'audio/mp4',
}


class ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64


class MediaStreamHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def setup(self):
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 * 1024 * 1024)
        except OSError:
            pass
        super().setup()

    def _resolve_request(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != '/stream':
            self.send_error(404, 'Not Found')
            return None

        qs = urllib.parse.parse_qs(parsed.query)
        path = qs.get('path', [None])[0]
        if not path or not os.path.isfile(path):
            self.send_error(404, 'File Not Found')
            return None

        try:
            file_size = os.path.getsize(path)
        except OSError:
            self.send_error(500, 'Could not read file size')
            return None

        ext = os.path.splitext(path)[1].lower()
        content_type = _MIME_MAP.get(ext) or mimetypes.guess_type(path)[0] or 'application/octet-stream'

        range_header = self.headers.get('Range')
        start = 0
        end = file_size - 1
        is_range = False

        if range_header and range_header.startswith('bytes='):
            is_range = True
            range_val = range_header[6:].strip()
            parts = range_val.split('-', 1)
            has_end = len(parts) > 1 and parts[1].strip() != ''
            try:
                if parts[0].strip():
                    start = int(parts[0].strip())
                    if has_end:
                        end = int(parts[1].strip())
                    else:
                        end = min(start + MAX_OPEN_RANGE_BYTES - 1, file_size - 1)
                elif has_end:
                    # Suffix-byte-range-spec: bytes=-N (last N bytes)
                    suffix_len = int(parts[1].strip())
                    start = max(0, file_size - suffix_len)
                    end = file_size - 1
            except ValueError:
                start = 0
                end = min(MAX_OPEN_RANGE_BYTES - 1, file_size - 1)

        if file_size == 0:
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Accept-Ranges', 'bytes')
            self.send_header('Content-Length', '0')
            self.send_header('Access-Control-Allow-Origin', '*')
            self.send_header('Connection', 'keep-alive')
            self.end_headers()
            return (path, 0, 0)

        if start >= file_size:
            self.send_response(416)
            self.send_header('Content-Range', f'bytes */{file_size}')
            self.send_header('Content-Length', '0')
            self.send_header('Connection', 'keep-alive')
            self.end_headers()
            return None

        end = min(end, file_size - 1)
        start = max(0, min(start, end))
        length = end - start + 1

        self.send_response(206 if is_range else 200)
        self.send_header('Content-Type', content_type)
        self.send_header('Accept-Ranges', 'bytes')
        if is_range:
            self.send_header('Content-Range', f'bytes {start}-{end}/{file_size}')
        self.send_header('Content-Length', str(length))
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'keep-alive')
        self.end_headers()
        return (path, start, length)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, HEAD, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Range')
        self.send_header('Content-Length', '0')
        self.send_header('Connection', 'keep-alive')
        self.end_headers()

    def do_HEAD(self):
        self._resolve_request()

    def do_GET(self):
        resolved = self._resolve_request()
        if not resolved:
            return
        path, start, length = resolved
        if length <= 0:
            return

        try:
            buf = bytearray(min(STREAM_CHUNK_SIZE, length))
            mv = memoryview(buf)
            with open(path, 'rb', buffering=0) as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    to_read = min(remaining, len(buf))
                    n = f.readinto(mv[:to_read])
                    if not n:
                        break
                    self.wfile.write(mv[:n])
                    remaining -= n
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            self.close_connection = True

    def log_message(self, format, *args):
        # Silence HTTP console logging
        pass


class MediaStreamerManager:
    _instance = None
    _lock = threading.Lock()

    def __init__(self):
        self.server = None
        self.port = None
        self.thread = None
        self._start_server()

    def _start_server(self):
        try:
            self.server = ThreadingHTTPServer(('127.0.0.1', 0), MediaStreamHandler)
            self.port = self.server.server_address[1]
            self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
            self.thread.start()
        except Exception as e:
            print(f"[MediaStreamer] Error starting local streaming server: {e}")
            self.port = None

    def get_stream_url(self, file_path):
        if not self.port or not file_path or not os.path.exists(file_path):
            return None
        quoted = urllib.parse.quote(os.path.normpath(file_path))
        return f"http://127.0.0.1:{self.port}/stream?path={quoted}"

    @classmethod
    def get_instance(cls):
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance


def open_in_system_player(file_path):
    if not file_path or not os.path.exists(file_path):
        return {"error": "File does not exist"}
    target = os.path.normpath(file_path)
    try:
        if sys.platform == 'win32':
            os.startfile(target)
        elif sys.platform == 'darwin':
            subprocess.Popen(['open', target])
        else:
            subprocess.Popen(['xdg-open', target])
        return {"success": True}
    except Exception as e:
        return {"error": str(e)}
