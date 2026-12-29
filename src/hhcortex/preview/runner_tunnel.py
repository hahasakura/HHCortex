"""Runner preview WebSocket tunnel framing."""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass

from ..domain.models import BrowserState

RUNNER_TUNNEL_PATH = "/runners/preview/connect"
RUNNER_TUNNEL_PROTOCOL = "agentflow-preview-h2"
RUNNER_TUNNEL_REQUEST_PATH = "/preview"
RUNNER_TUNNEL_CONNECTION = "Agentflow-Preview-Connection"
RUNNER_TUNNEL_CONCURRENCY = 12
RUNNER_TUNNEL_BODY_ERROR = "Agentflow-Preview-Body-Error"

TUNNEL_FRAME_SIZE = 32 << 10
TUNNEL_METADATA_SIZE = 10 << 20


@dataclass
class RunnerTunnelReply:
    state: BrowserState
    error: str = ""

    def to_wire(self) -> dict:
        out = {"state": self.state.to_wire()}
        if self.error:
            out["error"] = self.error
        return out

    @classmethod
    def from_wire(cls, data) -> RunnerTunnelReply:
        if not isinstance(data, dict):
            return cls(state=BrowserState())
        return cls(state=BrowserState.from_wire(data.get("state")), error=str(data.get("error") or ""))


class _PrefixedReader:
    def __init__(self, prefix: bytes, reader) -> None:
        self._prefix = bytearray(prefix)
        self._reader = reader

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            data = bytes(self._prefix) + self._reader.read()
            self._prefix.clear()
            return data
        if self._prefix:
            take = bytes(self._prefix[:size])
            del self._prefix[: len(take)]
            return take
        return self._reader.read(size)

    def read1(self, size: int = -1) -> bytes:
        return self.read(size)


def read_runner_tunnel_reply(reader) -> tuple[RunnerTunnelReply, object]:
    decoder = json.JSONDecoder()
    buffer = bytearray()
    parsed = None
    consumed = 0
    while parsed is None:
        chunk = reader.read(4096)
        if not chunk:
            if not buffer:
                raise ValueError("EOF while decoding runner tunnel reply")
            break
        if isinstance(chunk, str):
            chunk = chunk.encode()
        buffer.extend(chunk)
        consumed += len(chunk)
        if consumed > TUNNEL_METADATA_SIZE:
            raise ValueError("runner preview response metadata too large")
        text = buffer.decode("utf-8", errors="replace")
        stripped = text.lstrip()
        if not stripped:
            continue
        try:
            obj, end = decoder.raw_decode(stripped)
        except ValueError:
            continue
        # Determine consumed byte offset in buffer. Since JSON payload is ASCII-safe
        # in practice, encode the decoded prefix to find its length.
        leading = len(text) - len(stripped)
        consumed_chars = leading + end
        consumed_bytes = len(text[:consumed_chars].encode("utf-8"))
        parsed = RunnerTunnelReply.from_wire(obj)
        buffer = buffer[consumed_bytes:]
        break
    if parsed is None:
        raise ValueError("failed to decode runner tunnel reply")
    if not buffer:
        chunk = reader.read(1)
        if isinstance(chunk, str):
            chunk = chunk.encode()
        buffer.extend(chunk)
    if not buffer:
        raise ValueError("EOF")
    if buffer[0] != 0x0A:
        raise ValueError("invalid runner preview response")
    body = _PrefixedReader(bytes(buffer[1:]), reader)
    return parsed, body


class RunnerTunnelConn:
    """HTTP/2 byte stream carried over a Runner WebSocket connection."""

    def __init__(self, ws) -> None:
        self.ws = ws
        set_read_limit = getattr(ws, "set_read_limit", None)
        if set_read_limit is not None:
            try:
                set_read_limit(TUNNEL_FRAME_SIZE)
            except TypeError:
                set_read_limit(max_size=TUNNEL_FRAME_SIZE)
        self._reader = None
        self._write_lock = threading.Lock()
        self._write_deadline = None
        self._done = threading.Event()
        self._closed = False
        self._close_lock = threading.Lock()

    def read(self, size: int = -1) -> bytes:
        if size == 0:
            return b""
        while True:
            if self._reader is None:
                kind, reader = self._next_reader()
                if kind != "binary":
                    raise ConnectionError("runner preview tunnel requires binary frames")
                self._reader = reader
            data = self._reader.read(size)
            if data:
                return data
            self._reader = None
            # In our simple abstraction a reader without read is a message payload.
            if isinstance(self._reader, (bytes, bytearray)):  # pragma: no cover
                pass
            return b""

    def _next_reader(self):
        ws = self.ws
        if hasattr(ws, "recv_frame"):
            frame = ws.recv_frame()
            kind = "binary" if getattr(frame, "opcode", 2) == 2 else "text"
            return kind, _BytesStream(frame.data)
        if hasattr(ws, "recv"):
            message = ws.recv()
            kind = "binary" if isinstance(message, (bytes, bytearray)) else "text"
            return kind, _BytesStream(bytes(message) if isinstance(message, (bytes, bytearray)) else b"")
        if hasattr(ws, "NextReader"):
            kind, r = ws.NextReader()
            return ("binary" if str(kind).lower().endswith("binary") else "text"), r
        raise ConnectionError("unsupported websocket connection")

    def write(self, data: bytes) -> int:
        with self._write_lock:
            written = 0
            view = memoryview(data)
            while len(view) > 0:
                chunk = bytes(view[:TUNNEL_FRAME_SIZE])
                if self._write_deadline is not None and hasattr(self.ws, "set_write_deadline"):
                    try:
                        self.ws.set_write_deadline(self._write_deadline)
                    except Exception:
                        pass
                self._send_binary(chunk)
                view = view[len(chunk) :]
                written += len(chunk)
            return written

    def _send_binary(self, chunk: bytes) -> None:
        if hasattr(self.ws, "send"):
            try:
                self.ws.send(chunk)
                return
            except TypeError:
                self.ws.send(chunk, opcode=2)
                return
        if hasattr(self.ws, "WriteMessage"):
            self.ws.WriteMessage(2, chunk)
            return
        if hasattr(self.ws, "write_message"):
            self.ws.write_message(chunk, binary=True)
            return
        raise ConnectionError("unsupported websocket connection")

    def set_deadline(self, deadline) -> None:
        self._write_deadline = deadline

    def set_write_deadline(self, deadline) -> None:
        self._write_deadline = deadline

    def done(self) -> threading.Event:
        return self._done

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
            self._done.set()
            close = getattr(self.ws, "close", None)
            if close is not None:
                close()


class _BytesStream:
    def __init__(self, data: bytes) -> None:
        self._data = bytearray(data)

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            data = bytes(self._data)
            self._data.clear()
            return data
        data = bytes(self._data[:size])
        del self._data[: len(data)]
        return data


ReadRunnerTunnelReply = read_runner_tunnel_reply
RunnerTunnelPath = RUNNER_TUNNEL_PATH
RunnerTunnelProtocol = RUNNER_TUNNEL_PROTOCOL
RunnerTunnelRequestPath = RUNNER_TUNNEL_REQUEST_PATH
RunnerTunnelConnection = RUNNER_TUNNEL_CONNECTION
RunnerTunnelConcurrency = RUNNER_TUNNEL_CONCURRENCY
RunnerTunnelBodyError = RUNNER_TUNNEL_BODY_ERROR

__all__ = [
    "TUNNEL_FRAME_SIZE",
    "TUNNEL_METADATA_SIZE",
    "ReadRunnerTunnelReply",
    "RunnerTunnelBodyError",
    "RunnerTunnelConcurrency",
    "RunnerTunnelConn",
    "RunnerTunnelConnection",
    "RunnerTunnelPath",
    "RunnerTunnelProtocol",
    "RunnerTunnelReply",
    "RunnerTunnelRequestPath",
    "read_runner_tunnel_reply",
]
