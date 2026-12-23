"""HTTP handler test client using in-memory streams."""
import json
from http.client import HTTPResponse
from io import BytesIO
from unittest.mock import Mock

from support import api


def exchange(method, path, body=b"", *, key=None, token=None):
    """Send one HTTP request over byte streams through BaseHTTPRequestHandler."""
    headers = [f"{method} {path} HTTP/1.0", f"Content-Length: {len(body)}"]
    if key is not None:
        headers.append(f"Idempotency-Key: {key}")
    if token is not None:
        headers.append(f"Authorization: Bearer {token}")
    wire = Mock()
    wire.makefile.return_value = BytesIO(("\r\n".join(headers) + "\r\n\r\n").encode() + body)
    response_bytes = BytesIO()
    wire.sendall.side_effect = response_bytes.write
    api.Handler(wire, ("127.0.0.1", 0), None)
    response_bytes.seek(0)
    wire.makefile.return_value = response_bytes
    with HTTPResponse(wire) as response:
        response.begin()
        return response.status, json.loads(response.read())
