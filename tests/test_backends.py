import io
import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

import api.index as vercel_api
import backend.server as local_server


class _DummySocket:
    def makefile(self, *args, **kwargs):
        return io.BytesIO()


def _dispatch(handler_cls, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None):
    raw_headers = dict(headers or {})
    if body is not None and "Content-Length" not in raw_headers:
        raw_headers["Content-Length"] = str(len(body))

    header_lines = "".join(f"{k}: {v}\r\n" for k, v in raw_headers.items())
    req_bytes = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\n{header_lines}\r\n".encode("utf-8")
    if body:
        req_bytes += body

    rfile = io.BytesIO(req_bytes)
    wfile = io.BytesIO()

    inst = handler_cls.__new__(handler_cls)
    inst.rfile = rfile
    inst.wfile = wfile
    inst.client_address = ("127.0.0.1", 50000)
    inst.server = type("Srv", (), {"server_name": "localhost", "server_port": 8080})()
    inst.request = _DummySocket()
    inst.close_connection = True
    inst.request_version = "HTTP/1.1"
    inst.command = method
    inst.path = path

    # Parse request line & headers using BaseHTTPRequestHandler helpers
    inst.raw_requestline = inst.rfile.readline()
    inst.parse_request()
    getattr(inst, f"do_{method}")()

    raw_resp = wfile.getvalue().decode("utf-8")
    head, _, resp_body = raw_resp.partition("\r\n\r\n")
    status_line = head.splitlines()[0]
    status_code = int(status_line.split()[1])
    return status_code, json.loads(resp_body) if resp_body else {}


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        monkeypatch.setenv("ACCESSPATH_API_TOKEN", "test-client-token")
        monkeypatch.setenv("ACCESSPATH_ADMIN_TOKEN", "test-admin-token")
        monkeypatch.setenv("ACCESSPATH_DATA_DIR", str(tmp))

        # Reset vercel_api paths and cache
        vercel_api.DATA_DIR = str(tmp)
        vercel_api.DATA_FILE = str(tmp / "places.json")
        vercel_api.USERS_FILE = str(tmp / "users.json")
        vercel_api.NOTIFICATIONS_FILE = str(tmp / "notifications.json")
        vercel_api.HAZARDS_FILE = str(tmp / "hazards.json")
        vercel_api._CACHE = {"places": [], "users": [], "notifications": [], "hazards": []}
        vercel_api._RATE_LIMIT_BUCKETS.clear()

        # Reset local_server paths
        local_server.DATA_DIR = str(tmp)
        local_server.DATA_FILE = str(tmp / "local_places.json")
        local_server.USERS_FILE = str(tmp / "local_users.json")
        local_server.NOTIFICATIONS_FILE = str(tmp / "local_notifications.json")
        local_server.HAZARDS_FILE = str(tmp / "local_hazards.json")
        local_server._RATE_LIMIT_BUCKETS.clear()
        yield


@pytest.mark.parametrize("handler_cls", [local_server.SyncHandler, vercel_api.handler])
def test_health_and_query_params(handler_cls):
    code, body = _dispatch(handler_cls, "GET", "/api/health")
    assert code == 200
    assert body["status"] == "healthy"

    code, body = _dispatch(handler_cls, "GET", "/api/places?filter=ramp")
    assert code == 200
    assert body["status"] == "success"

    code, body = _dispatch(handler_cls, "GET", "/api/hazards?recent=1")
    assert code == 200
    assert body["status"] == "success"


@pytest.mark.parametrize("handler_cls", [local_server.SyncHandler, vercel_api.handler])
def test_auth_and_rbac_enforced(handler_cls):
    # Unauthenticated GET /api/users must be rejected
    code, _ = _dispatch(handler_cls, "GET", "/api/users")
    assert code == 403

    # Client token cannot access GET /api/users or /api/admin/lift
    client_hdr = {"Authorization": "Bearer test-client-token"}
    code, _ = _dispatch(handler_cls, "GET", "/api/users", headers=client_hdr)
    assert code == 403

    code, _ = _dispatch(
        handler_cls,
        "POST",
        "/api/admin/lift",
        body=json.dumps({"placeId": "herak", "isLiftOperational": False}).encode(),
        headers=client_hdr,
    )
    assert code == 403

    # Unauthenticated write must be rejected
    code, _ = _dispatch(
        handler_cls,
        "POST",
        "/api/places",
        body=json.dumps({"id": "p1", "n": "Test"}).encode(),
    )
    assert code == 401


@pytest.mark.parametrize("handler_cls", [local_server.SyncHandler, vercel_api.handler])
def test_validation_and_role_escalation_prevention(handler_cls):
    client_hdr = {"Authorization": "Bearer test-client-token"}
    admin_hdr = {"Authorization": "Bearer test-admin-token"}

    # Malformed JSON -> 400
    code, _ = _dispatch(handler_cls, "POST", "/api/places", body=b"{bad json", headers=client_hdr)
    assert code == 400

    # Oversized Content-Length -> 413
    code, _ = _dispatch(
        handler_cls,
        "POST",
        "/api/places",
        body=b"{}",
        headers={**client_hdr, "Content-Length": str(2 * 1024 * 1024)},
    )
    assert code == 413

    # Missing 'id' in places/sync -> 400 (no KeyError)
    code, _ = _dispatch(
        handler_cls,
        "POST",
        "/api/places/sync",
        body=json.dumps({"places": [{"n": "No ID"}]}).encode(),
        headers=client_hdr,
    )
    assert code == 400

    # Empty user in /api/notifications/read -> 400
    code, _ = _dispatch(
        handler_cls,
        "POST",
        "/api/notifications/read",
        body=json.dumps({"user": ""}).encode(),
        headers=client_hdr,
    )
    assert code == 400

    # Client cannot self-escalate role to admin via /api/users
    code, body = _dispatch(
        handler_cls,
        "POST",
        "/api/users",
        body=json.dumps({"id": "u1", "n": "Student", "ro": "admin", "password": "secret"}).encode(),
        headers=client_hdr,
    )
    assert code == 200
    assert body["user"]["ro"] == "student"
    assert "password" not in body["user"]

    # Create place then update lift status as admin
    code, _ = _dispatch(
        handler_cls,
        "POST",
        "/api/places",
        body=json.dumps({"id": "herak", "n": "Herakles Hostel", "lo": True}).encode(),
        headers=client_hdr,
    )
    assert code == 201

    code, body = _dispatch(
        handler_cls,
        "POST",
        "/api/admin/lift",
        body=json.dumps({"placeId": "herak", "isLiftOperational": False}).encode(),
        headers=admin_hdr,
    )
    assert code == 200
    assert body["isOperational"] is False


@pytest.mark.parametrize("handler_cls", [local_server.SyncHandler, vercel_api.handler])
def test_apk_endpoint_returns_404_when_absent(handler_cls):
    code, _ = _dispatch(handler_cls, "GET", "/download/apk")
    assert code == 404
