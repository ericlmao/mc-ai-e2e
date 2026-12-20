"""Minimal Source RCON client (the protocol Minecraft servers speak)."""
import socket
import struct

LOGIN, COMMAND = 3, 2


class RconError(Exception):
    pass


def encode(request_id, kind, body):
    payload = struct.pack('<ii', request_id, kind) + body.encode('utf-8') + b'\x00\x00'
    return struct.pack('<i', len(payload)) + payload


def decode(payload):
    """Decode one packet payload (without its length prefix) into (id, kind, body)."""
    if len(payload) < 10:
        raise RconError(f'short RCON packet ({len(payload)} bytes)')
    request_id, kind = struct.unpack('<ii', payload[:8])
    return request_id, kind, payload[8:-2].decode('utf-8', 'replace')


def _read_exact(sock, n):
    data = b''
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise RconError('connection closed by server')
        data += chunk
    return data


def read_packet(sock):
    (length,) = struct.unpack('<i', _read_exact(sock, 4))
    if not 10 <= length <= 1 << 20:
        raise RconError(f'bad RCON packet length {length}')
    return decode(_read_exact(sock, length))


def command(port, password, text, host='127.0.0.1', timeout=10):
    """Log in, run one command and return its reply text."""
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.sendall(encode(1, LOGIN, password))
        request_id, _, _ = read_packet(sock)
        if request_id == -1:
            raise RconError('RCON authentication failed')
        sock.sendall(encode(2, COMMAND, text))
        return read_packet(sock)[2]


class Connection:
    """One logged-in RCON connection reused for many commands (the server logs each new RCON
    client, so a periodic probe keeps one open). After a timeout or error it is closed; the
    next command reconnects."""

    def __init__(self, port, password, host='127.0.0.1', timeout=10):
        self.address, self.password, self.timeout, self.sock, self.next_id = (host, port), password, timeout, None, 1

    def command(self, text):
        try:
            if self.sock is None:
                self.sock = socket.create_connection(self.address, timeout=self.timeout)
                self.sock.sendall(encode(1, LOGIN, self.password))
                if read_packet(self.sock)[0] == -1:
                    raise RconError('RCON authentication failed')
            self.next_id = self.next_id % 1000000 + 1
            self.sock.sendall(encode(self.next_id + 1, COMMAND, text))
            return read_packet(self.sock)[2]
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
