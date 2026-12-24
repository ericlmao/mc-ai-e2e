"""Newline-delimited JSON over unix sockets: the MCP bridge (bridge.sock) and the supervisor's
control channel (control.sock). Kept free of heavy imports: `mc-ai-e2e mc` pays for every one."""
import json
import socket


class ChannelError(Exception):
    pass


def availability(runs):
    """Report whether a run under `runs` could serve its local Unix sockets: bind, listen and connect
    on a path as long as a run's own. No fallback to TCP or changed exposure; check before
    allocating a run or starting Paper."""
    import os
    import tempfile
    try:
        os.makedirs(runs, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='.ipc-ok-', dir=runs) as d, \
             socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server, \
             socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
            path = os.path.join(d, 'control.sock')
            server.bind(path)
            server.listen(1)
            peer.settimeout(5)
            peer.connect(path)
        return True, 'local Unix-domain socket available'
    except (OSError, AttributeError) as e:
        return False, f'local Unix-domain socket unavailable: {e}'


def encode(message):
    """One request or response line."""
    return (json.dumps(message, separators=(',', ':')) + '\n').encode()


def decode_lines(buffer):
    """Split complete lines off a byte buffer: (decoded messages, remaining bytes)."""
    *lines, rest = buffer.split(b'\n')
    return [json.loads(line) for line in lines if line.strip()], rest


def exchange(path, message, timeout=None):
    """Send one request; yield each response line until the socket closes or a line has
    "event" absent or equal to "result" (the final one)."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(str(path))
    except OSError as e:
        sock.close()
        raise ChannelError(f'cannot connect to {path}: {e}') from e
    with sock:
        sock.sendall(encode(message))
        buffer = b''
        while True:
            try:
                chunk = sock.recv(1 << 16)
            except OSError as e:
                raise ChannelError(f'{path}: {e}') from e
            if not chunk:
                raise ChannelError(f'{path} closed before the final response')
            messages, buffer = decode_lines(buffer + chunk)
            for m in messages:
                yield m
                if m.get('event', 'result') == 'result':
                    return


def request(path, message, timeout=None):
    """Send one request and return its final response line."""
    last = None
    for last in exchange(path, message, timeout):
        pass
    return last


def serve_lines(conn, handler):
    """Read one request line from conn and write every message handler(request, send) sends."""
    buffer = b''
    while b'\n' not in buffer:
        chunk = conn.recv(1 << 16)
        if not chunk:
            return
        buffer += chunk
    line = buffer.split(b'\n', 1)[0]

    def send(message):
        try:
            conn.sendall(encode(message))
        except OSError:
            pass
    try:
        req = json.loads(line)
    except ValueError as e:
        send({'event': 'result', 'ok': False, 'error': f'bad request: {e}'})
        return
    handler(req, send)
