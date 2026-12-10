"""
uploaders/ws_client.py
Sprint 5 — OmniUploader

Минимальный WebSocket-клиент (RFC 6455) на чистом Python (socket + struct),
без зависимостей — websocket-client в venv отсутствует, PyPI недоступен.
Нужен только для Chrome DevTools Protocol (CDP): отправка JSON-команд и
приём ответов/событий.

Поддержка:
  - рукопожатие с ключом Sec-WebSocket-Key (RFC 6455);
  - отправка текстовых/бинарных кадров (клиентские кадры маскированы);
  - приём кадров (сервер не маскирует), включая продолжения (opcode 0);
  - ping/pong; close.

Использование:
    ws = WebSocketClient("127.0.0.1", 9222, "/devtools/page/YOUR_PAGE_ID")
    ws.connect()
    ws.send(json.dumps({...}))
    msg = ws.recv(timeout=10)   # dict, если JSON-текст
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import time
from typing import Optional

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class WebSocketError(Exception):
    pass


class WebSocketClient:
    def __init__(self, host: str, port: int, path: str = "/", timeout: float = 30.0):
        self.host = host
        self.port = port
        self.path = path
        self.timeout = timeout
        self._sock: Optional[socket.socket] = None
        self._buf = b""
        self._closed = False

    # ------------------------------------------------------------------
    def connect(self) -> None:
        self._sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self._sock.settimeout(self.timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "\r\n"
        )
        self._sock.sendall(req.encode())
        # читаем заголовки рукопожатия
        header = b""
        while b"\r\n\r\n" not in header:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise WebSocketError("connection closed during handshake")
            header += chunk
        if b"101" not in header.split(b"\r\n")[0]:
            raise WebSocketError(f"handshake failed: {header[:120]!r}")
        # остаток после заголовков — первый кадр
        self._buf = header.split(b"\r\n\r\n", 1)[1]

    # ------------------------------------------------------------------
    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(65536)
            if not chunk:
                raise WebSocketError("connection closed")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def _read_frame(self) -> tuple[int, bool, bytes]:
        b1, b2 = self._recv_exact(2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack(">H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", self._recv_exact(8))[0]
        mask_key = self._recv_exact(4) if masked else b""
        payload = self._recv_exact(length) if length else b""
        if masked and mask_key:
            payload = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        return opcode, fin, payload

    # ------------------------------------------------------------------
    def send(self, message: str) -> None:
        """Отправка текстового сообщения (маскировано по RFC 6455)."""
        data = message.encode("utf-8")
        header = bytearray([0x81])  # FIN + TEXT
        n = len(data)
        mask = os.urandom(4)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self._sock.sendall(bytes(header) + masked)

    def recv(self, timeout: Optional[float] = None) -> Optional[dict | str | bytes]:
        """Получает сообщение. dict — если payload распарсился как JSON."""
        deadline = time.time() + (timeout if timeout is not None else self.timeout)
        payload = b""
        while True:
            if time.time() > deadline:
                raise WebSocketError("recv timeout")
            opcode, fin, chunk = self._read_frame()
            if opcode == 0x8:  # close
                self._closed = True
                try:
                    self._sock.close()
                except Exception:
                    pass
                return None
            if opcode == 0x9:  # ping → pong
                try:
                    self._send_frame(0xA, chunk)
                except Exception:
                    pass
                continue
            if opcode == 0xA:  # pong
                continue
            payload += chunk
            if fin:
                break
        try:
            return json.loads(payload.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return payload

    def _send_frame(self, opcode: int, data: bytes) -> None:
        header = bytearray([0x80 | opcode])
        n = len(data)
        mask = os.urandom(4)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self._sock.sendall(bytes(header) + masked)

    def close(self) -> None:
        if self._sock and not self._closed:
            try:
                self._send_frame(0x8, b"")
            except Exception:
                pass
            try:
                self._sock.close()
            except Exception:
                pass
        self._closed = True

    def __enter__(self) -> "WebSocketClient":
        self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.close()
