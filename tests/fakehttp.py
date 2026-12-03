"""A socket as far as an HTTP request handler uses it, and the parsed response: tests drive the real handler classes
without opening a socket."""
import io
import json


class FakeConnection:
    """A socket as far as the request handler uses it: the raw request to read, the bytes sent collected."""

    def __init__(self, raw: bytes):
        self.raw = io.BytesIO(raw)
        self.sent = bytearray()

    def makefile(self, mode, *args, **kwargs):
        if "r" in mode:
            return self.raw
        raise AssertionError("the handler writes with sendall")

    def sendall(self, data):
        self.sent += data

    def settimeout(self, value):
        self.timeout = value

    def setsockopt(self, *args):
        pass

    def close(self):
        pass


class Response:
    def __init__(self, raw: bytes, handler):
        head, _, self.body = raw.partition(b"\r\n\r\n")
        lines = head.decode("iso-8859-1").split("\r\n")
        self.status = int(lines[0].split()[1])
        self.headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            self.headers[name.strip().lower()] = value.strip()
        self.handler = handler

    def json(self):
        return json.loads(self.body)
