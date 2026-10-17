"""Minimal MQTT 3.1.1 publisher (standard library only).

Enough for Home Assistant: connect with a username and password, publish
retained or QoS 1 messages, disconnect. The password arrives from the caller's
environment and is never logged or placed on a command line.
"""
from __future__ import annotations

import socket
import struct


class MQTTError(Exception):
    pass


def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte, n = n % 128, n // 128
        out.append(byte | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _string(value: str | bytes) -> bytes:
    data = value.encode() if isinstance(value, str) else value
    return struct.pack("!H", len(data)) + data


def packet(kind: int, body: bytes) -> bytes:
    return bytes([kind]) + _varint(len(body)) + body


def connect_packet(client_id: str, username: str | None, password: str | None, keepalive: int = 30) -> bytes:
    flags = 0x02  # clean session
    payload = _string(client_id)
    if username:
        flags |= 0x80
        payload += _string(username)
        if password:
            flags |= 0x40
            payload += _string(password)
    return packet(0x10, _string("MQTT") + bytes([4, flags]) + struct.pack("!H", keepalive) + payload)


def publish_packet(topic: str, payload: bytes, retain: bool = False, qos: int = 0, packet_id: int = 0) -> bytes:
    header = 0x30 | (qos << 1) | (1 if retain else 0)
    body = _string(topic) + (struct.pack("!H", packet_id) if qos else b"") + payload
    return packet(header, body)


class Client:
    def __init__(self, host: str, port: int = 1883, timeout: float = 10):
        self.host, self.port, self.timeout = host, port, timeout
        self.sock: socket.socket | None = None
        self.next_id = 1

    def _read(self, n: int) -> bytes:
        data = b""
        while len(data) < n:
            chunk = self.sock.recv(n - len(data))
            if not chunk:
                raise MQTTError("connection closed by broker")
            data += chunk
        return data

    def _packet(self) -> tuple[int, bytes]:
        kind = self._read(1)[0]
        length, shift = 0, 0
        while True:
            byte = self._read(1)[0]
            length += (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                break
        return kind, self._read(length)

    def connect(self, client_id: str, username: str | None = None, password: str | None = None) -> None:
        self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        self.sock.sendall(connect_packet(client_id, username, password))
        kind, body = self._packet()
        if kind >> 4 != 2 or len(body) != 2:
            raise MQTTError("unexpected reply to CONNECT")
        if body[1]:
            reasons = {4: "bad user name or password", 5: "not authorized"}
            raise MQTTError(f"broker refused connection: {reasons.get(body[1], body[1])}")

    def publish(self, topic: str, payload: str | bytes, retain: bool = False, qos: int = 0) -> None:
        data = payload.encode() if isinstance(payload, str) else payload
        packet_id = 0
        if qos:
            packet_id, self.next_id = self.next_id, self.next_id % 65535 + 1
        self.sock.sendall(publish_packet(topic, data, retain, qos, packet_id))
        if qos:
            kind, body = self._packet()
            if kind >> 4 != 4 or struct.unpack("!H", body[:2])[0] != packet_id:
                raise MQTTError("missing PUBACK")

    def close(self) -> None:
        if self.sock:
            try:
                self.sock.sendall(b"\xe0\x00")  # DISCONNECT
            except OSError:
                pass
            self.sock.close()
            self.sock = None
